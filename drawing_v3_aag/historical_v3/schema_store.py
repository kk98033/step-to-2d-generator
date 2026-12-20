"""Isolated SQLite + JSON storage for V3 Intelligent Historical Tolerance Corpus.

Stored under DRAWING_V3_AAG/runs/historical_v3/v3_historical_tolerances.db.
Strictly separate from legacy feature_case_base.json and user v3_personal.db.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


_REPO_ROOT = Path(__file__).resolve().parents[2]
_PROD_V3_HIST_DB = _REPO_ROOT / "web_app" / "backend" / "data" / "v3_historical_tolerances.db"
_LEGACY_EXP_HIST_DB = (
    _REPO_ROOT
    / "experimental_lab"
    / "tolerance_extraction_audit"
    / "DRAWING_V3_AAG"
    / "runs"
    / "historical_v3"
    / "v3_historical_tolerances.db"
)
DEFAULT_V3_HIST_DB = _PROD_V3_HIST_DB if _PROD_V3_HIST_DB.is_file() else _LEGACY_EXP_HIST_DB
DEFAULT_V3_HIST_DIR = DEFAULT_V3_HIST_DB.parent


class HistoricalToleranceStoreV3:
    """SQLite-backed store for V3 extracted historical drawings & tolerance cases."""

    def __init__(self, db_path: Optional[str | Path] = None):
        self.db_path = Path(db_path) if db_path else DEFAULT_V3_HIST_DB
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS drawings (
                    drawing_file TEXT PRIMARY KEY,
                    dxf_path TEXT,
                    step_path TEXT,
                    svg_path TEXT,
                    part_number TEXT,
                    title_raw TEXT,
                    drawing_domain TEXT DEFAULT 'UNKNOWN',
                    drawing_domain_reason TEXT DEFAULT '',
                    part_family TEXT,
                    part_family_confidence REAL DEFAULT 0.0,
                    material_raw TEXT,
                    material_process TEXT,
                    drawn_by TEXT,
                    has_cpk_notes INTEGER DEFAULT 0,
                    view_count INTEGER DEFAULT 0,
                    dim_count INTEGER DEFAULT 0,
                    notes_excerpt TEXT,
                    process_callouts_json TEXT DEFAULT '[]',
                    extracted_at TEXT
                );

                CREATE TABLE IF NOT EXISTS tolerance_cases (
                    case_id TEXT PRIMARY KEY,
                    drawing_file TEXT NOT NULL,
                    entity_handle TEXT,
                    dim_type TEXT,
                    dimension_category TEXT,
                    nominal_value REAL NOT NULL,
                    prefix TEXT,
                    pattern_count INTEGER DEFAULT 1,
                    raw_text TEXT,
                    is_reference INTEGER DEFAULT 0,
                    is_critical_cpk INTEGER DEFAULT 0,
                    cpk_marker TEXT,
                    tol_mode TEXT,
                    fit_class TEXT,
                    upper_dev REAL,
                    lower_dev REAL,
                    tol_span REAL,
                    tol_source TEXT,
                    is_explicit_tol INTEGER DEFAULT 1,
                    drawing_domain TEXT DEFAULT 'UNKNOWN',
                    part_family TEXT,
                    material_process TEXT,
                    feature_role TEXT,
                    feature_subtype TEXT,
                    view_type TEXT,
                    placement_side TEXT,
                    clock_angle_deg REAL,
                    evidence_tier TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    retrieval_eligible INTEGER NOT NULL DEFAULT 0,
                    evidence_json TEXT,
                    aag_match_json TEXT,
                    geometry_2d_json TEXT,
                    FOREIGN KEY (drawing_file) REFERENCES drawings(drawing_file) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS build_runs (
                    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    built_at TEXT NOT NULL,
                    total_drawings INTEGER,
                    total_cases INTEGER,
                    eligible_cases INTEGER,
                    verified_3d_cases INTEGER,
                    auto_2d_high_cases INTEGER,
                    auto_2d_medium_cases INTEGER,
                    summary_json TEXT
                );

                CREATE TABLE IF NOT EXISTS corpus_schemes (
                    scheme_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    is_default INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS import_batches (
                    batch_id TEXT PRIMARY KEY,
                    batch_name TEXT NOT NULL,
                    scheme_id TEXT NOT NULL DEFAULT 'COMPANY_MAIN',
                    source_folder TEXT DEFAULT '',
                    imported_by TEXT DEFAULT '',
                    imported_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'COMPLETED',
                    total_files INTEGER DEFAULT 0,
                    ingested_drawings INTEGER DEFAULT 0,
                    core_drawings INTEGER DEFAULT 0,
                    quarantined_drawings INTEGER DEFAULT 0,
                    skipped_duplicates INTEGER DEFAULT 0,
                    failed_files INTEGER DEFAULT 0,
                    total_cases INTEGER DEFAULT 0,
                    eligible_cases INTEGER DEFAULT 0,
                    notes TEXT DEFAULT '',
                    summary_json TEXT DEFAULT '{}'
                );
                """
            )

            # Safe schema evolution for existing DB files
            d_cols = {r[1] for r in conn.execute("PRAGMA table_info(drawings)").fetchall()}
            if "drawing_domain" not in d_cols:
                conn.execute("ALTER TABLE drawings ADD COLUMN drawing_domain TEXT DEFAULT 'UNKNOWN'")
            if "drawing_domain_reason" not in d_cols:
                conn.execute("ALTER TABLE drawings ADD COLUMN drawing_domain_reason TEXT DEFAULT ''")
            if "process_callouts_json" not in d_cols:
                conn.execute("ALTER TABLE drawings ADD COLUMN process_callouts_json TEXT DEFAULT '[]'")
            if "view_topology_json" not in d_cols:
                conn.execute("ALTER TABLE drawings ADD COLUMN view_topology_json TEXT DEFAULT '{}'")
            if "general_tolerance_table_json" not in d_cols:
                conn.execute("ALTER TABLE drawings ADD COLUMN general_tolerance_table_json TEXT DEFAULT '[]'")
            if "batch_id" not in d_cols:
                conn.execute("ALTER TABLE drawings ADD COLUMN batch_id TEXT DEFAULT 'INITIAL_CORPUS'")
            if "scheme_id" not in d_cols:
                conn.execute("ALTER TABLE drawings ADD COLUMN scheme_id TEXT DEFAULT 'COMPANY_MAIN'")
            if "admin_disabled" not in d_cols:
                conn.execute("ALTER TABLE drawings ADD COLUMN admin_disabled INTEGER DEFAULT 0")
            if "file_sha256" not in d_cols:
                conn.execute("ALTER TABLE drawings ADD COLUMN file_sha256 TEXT DEFAULT ''")

            tc_cols = {r[1] for r in conn.execute("PRAGMA table_info(tolerance_cases)").fetchall()}
            if "drawing_domain" not in tc_cols:
                conn.execute("ALTER TABLE tolerance_cases ADD COLUMN drawing_domain TEXT DEFAULT 'UNKNOWN'")
            if "cpk_symbol" not in tc_cols:
                conn.execute("ALTER TABLE tolerance_cases ADD COLUMN cpk_symbol TEXT DEFAULT ''")
            if "view_type" not in tc_cols:
                conn.execute("ALTER TABLE tolerance_cases ADD COLUMN view_type TEXT DEFAULT 'front'")
            if "placement_side" not in tc_cols:
                conn.execute("ALTER TABLE tolerance_cases ADD COLUMN placement_side TEXT")
            if "clock_angle_deg" not in tc_cols:
                conn.execute("ALTER TABLE tolerance_cases ADD COLUMN clock_angle_deg REAL")
            if "batch_id" not in tc_cols:
                conn.execute("ALTER TABLE tolerance_cases ADD COLUMN batch_id TEXT DEFAULT 'INITIAL_CORPUS'")
            if "scheme_id" not in tc_cols:
                conn.execute("ALTER TABLE tolerance_cases ADD COLUMN scheme_id TEXT DEFAULT 'COMPANY_MAIN'")

            # Ensure default scheme exists
            now_iso = datetime.now(timezone.utc).isoformat()
            conn.execute(
                """
                INSERT OR IGNORE INTO corpus_schemes (scheme_id, name, description, is_default, created_at)
                VALUES ('COMPANY_MAIN', '公司通用圖庫（預設）', '全公司共用之歷史 2D/3D 標註與公差推薦大庫', 1, ?)
                """,
                (now_iso,),
            )

            conn.execute("DROP INDEX IF EXISTS idx_tc_role_nom")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tc_role_nom ON tolerance_cases(retrieval_eligible, drawing_domain, feature_role, nominal_value)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tc_family_role ON tolerance_cases(part_family, feature_role, evidence_tier)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tc_drawing ON tolerance_cases(drawing_file)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_drawings_batch ON drawings(batch_id, scheme_id)"
            )

    def clear_all(self) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM tolerance_cases")
            conn.execute("DELETE FROM drawings")

    def upsert_drawing(self, drawing: Dict[str, Any]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO drawings (
                    drawing_file, dxf_path, step_path, svg_path, part_number,
                    title_raw, drawing_domain, drawing_domain_reason,
                    part_family, part_family_confidence, material_raw,
                    material_process, drawn_by, has_cpk_notes, view_count,
                    dim_count, notes_excerpt, process_callouts_json,
                    view_topology_json, general_tolerance_table_json,
                    extracted_at, batch_id, scheme_id, admin_disabled, file_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    drawing["drawing_file"],
                    drawing.get("dxf_path", ""),
                    drawing.get("step_path", ""),
                    drawing.get("svg_path", ""),
                    drawing.get("part_number", ""),
                    drawing.get("title_raw", ""),
                    drawing.get("drawing_domain", "UNKNOWN"),
                    drawing.get("drawing_domain_reason", ""),
                    drawing.get("part_family", "GENERAL"),
                    float(drawing.get("part_family_confidence", 0.0)),
                    drawing.get("material_raw", ""),
                    drawing.get("material_process", "UNKNOWN"),
                    drawing.get("drawn_by", ""),
                    1 if drawing.get("has_cpk_notes") else 0,
                    int(drawing.get("view_count", 0)),
                    int(drawing.get("dim_count", 0)),
                    drawing.get("notes_excerpt", "")[:500],
                    json.dumps(drawing.get("process_callouts") or [], ensure_ascii=False),
                    json.dumps(drawing.get("view_topology") or {}, ensure_ascii=False),
                    json.dumps(drawing.get("general_tolerance_table") or [], ensure_ascii=False),
                    now,
                    str(drawing.get("batch_id") or "INITIAL_CORPUS"),
                    str(drawing.get("scheme_id") or "COMPANY_MAIN"),
                    1 if drawing.get("admin_disabled") else 0,
                    str(drawing.get("file_sha256") or ""),
                ),
            )

    def upsert_cases_batch(self, cases: List[Dict[str, Any]]) -> None:
        if not cases:
            return
        rows = []
        for c in cases:
            g2d = c.get("geometry_2d") or {}
            p_side = c.get("placement_side")
            if not p_side and isinstance(g2d, dict):
                p_side = g2d.get("placement_side")
            c_ang = c.get("clock_angle_deg")
            if c_ang is None and isinstance(g2d, dict):
                c_ang = g2d.get("clock_angle_deg")
            if c_ang is not None:
                c_ang = float(c_ang)
            rows.append(
                (
                    c["case_id"],
                    c["drawing_file"],
                    c.get("entity_handle", ""),
                    c.get("dim_type", "LINEAR"),
                    c.get("dimension_category", "LINEAR"),
                    float(c["nominal_value"]),
                    c.get("prefix", ""),
                    int(c.get("pattern_count", 1)),
                    c.get("raw_text", ""),
                    1 if c.get("is_reference") else 0,
                    1 if c.get("is_critical_cpk") else 0,
                    c.get("cpk_marker", ""),
                    c.get("cpk_symbol", ""),
                    c.get("tol_mode", "NONE"),
                    c.get("fit_class") or "",
                    c.get("upper_dev"),
                    c.get("lower_dev"),
                    c.get("tol_span"),
                    c.get("tol_source", ""),
                    1 if c.get("is_explicit_tol", True) else 0,
                    c.get("drawing_domain", "CORE_MECHANICAL"),
                    c.get("part_family", "GENERAL"),
                    c.get("material_process", "UNKNOWN"),
                    c.get("feature_role", "unresolved_feature"),
                    c.get("feature_subtype", ""),
                    c.get("view_type", "front"),
                    str(p_side) if p_side else None,
                    c_ang,
                    c.get("evidence_tier", "UNRESOLVED_LOW"),
                    float(c.get("confidence", 0.0)),
                    1 if c.get("retrieval_eligible") else 0,
                    json.dumps(c.get("evidence", []), ensure_ascii=False),
                    json.dumps(c.get("aag_match") or {}, ensure_ascii=False),
                    json.dumps(g2d, ensure_ascii=False),
                    str(c.get("batch_id") or "INITIAL_CORPUS"),
                    str(c.get("scheme_id") or "COMPANY_MAIN"),
                )
            )
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO tolerance_cases (
                    case_id, drawing_file, entity_handle, dim_type, dimension_category,
                    nominal_value, prefix, pattern_count, raw_text, is_reference,
                    is_critical_cpk, cpk_marker, cpk_symbol, tol_mode, fit_class, upper_dev,
                    lower_dev, tol_span, tol_source, is_explicit_tol, drawing_domain,
                    part_family, material_process, feature_role, feature_subtype, view_type,
                    placement_side, clock_angle_deg,
                    evidence_tier, confidence, retrieval_eligible, evidence_json,
                    aag_match_json, geometry_2d_json, batch_id, scheme_id
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                rows,
            )

    def record_build_run(self, summary: Dict[str, Any]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO build_runs (
                    built_at, total_drawings, total_cases, eligible_cases,
                    verified_3d_cases, auto_2d_high_cases, auto_2d_medium_cases,
                    summary_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    int(summary.get("total_drawings", 0)),
                    int(summary.get("total_cases", 0)),
                    int(summary.get("eligible_cases", 0)),
                    int(summary.get("verified_3d_cases", 0)),
                    int(summary.get("auto_2d_high_cases", 0)),
                    int(summary.get("auto_2d_medium_cases", 0)),
                    json.dumps(summary, ensure_ascii=False),
                ),
            )

    def query_eligible_cases(
        self,
        roles: Optional[List[str]] = None,
        nominal: Optional[float] = None,
        nominal_ratio: float = 0.65,
        part_family: Optional[str] = None,
        part_families: Optional[List[str]] = None,
        exclude_families: Optional[List[str]] = None,
        prefer_drawings: Optional[List[str]] = None,
        prefer_materials: Optional[List[str]] = None,
        include_medium: bool = True,
        limit: int = 120,
    ) -> List[Dict[str, Any]]:
        """Fast indexed query for V3 tolerance recommendations (strictly CORE_MECHANICAL)."""
        clauses = [
            "tc.retrieval_eligible = 1",
            "tc.drawing_domain = 'CORE_MECHANICAL'",
            "COALESCE(d.admin_disabled, 0) = 0",
        ]
        params: List[Any] = []
        if not include_medium:
            clauses.append("tc.evidence_tier IN ('VERIFIED_3D_AAG', 'AUTO_2D_HIGH')")
        if roles:
            ph = ",".join("?" for _ in roles)
            clauses.append(f"tc.feature_role IN ({ph})")
            params.extend(roles)
        if exclude_families:
            ph = ",".join("?" for _ in exclude_families)
            clauses.append(f"tc.part_family NOT IN ({ph})")
            params.extend(exclude_families)
        if nominal is not None and nominal > 0:
            lo = max(0.05, nominal * (1.0 - nominal_ratio))
            hi = nominal * (1.0 + nominal_ratio) + 1.5
            clauses.append("tc.nominal_value BETWEEN ? AND ?")
            params.extend([lo, hi])

        order_terms: List[str] = []
        order_params: List[Any] = []
        if prefer_drawings:
            ph = ",".join("?" for _ in prefer_drawings)
            order_terms.append(f"CASE WHEN tc.drawing_file IN ({ph}) THEN 0 ELSE 1 END")
            order_params.extend(prefer_drawings)

        fam_list = [f.upper() for f in (part_families or []) if f]
        if not fam_list and part_family:
            fam_list = [part_family.upper()]
        if fam_list:
            ph = ",".join("?" for _ in fam_list)
            order_terms.append(f"CASE WHEN tc.part_family IN ({ph}) THEN 0 ELSE 1 END")
            order_params.extend(fam_list)

        mat_list = [m.upper() for m in (prefer_materials or []) if m]
        if mat_list:
            ph = ",".join("?" for _ in mat_list)
            order_terms.append(f"CASE WHEN tc.material_process IN ({ph}) THEN 0 ELSE 1 END")
            order_params.extend(mat_list)

        if nominal is not None and nominal > 0:
            order_terms.append("ABS(tc.nominal_value - ?) ASC")
            order_params.append(float(nominal))

        order_terms.extend(
            [
                """CASE tc.evidence_tier
                    WHEN 'VERIFIED_3D_AAG' THEN 0
                    WHEN 'AUTO_2D_HIGH' THEN 1
                    WHEN 'AUTO_2D_MEDIUM' THEN 2
                    ELSE 3
                END""",
                "tc.is_critical_cpk DESC",
                "tc.confidence DESC",
            ]
        )
        sql = f"""
            SELECT tc.*, d.dxf_path, d.step_path, d.svg_path, d.title_raw, d.material_raw, d.drawn_by
            FROM tolerance_cases tc
            LEFT JOIN drawings d ON d.drawing_file = tc.drawing_file
            WHERE {' AND '.join(clauses)}
            ORDER BY {', '.join(order_terms)}
            LIMIT ?
        """
        params.extend(order_params)
        params.append(int(limit))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["evidence"] = json.loads(item.pop("evidence_json") or "[]")
            item["aag_match"] = json.loads(item.pop("aag_match_json") or "{}")
            item["geometry_2d"] = json.loads(item.pop("geometry_2d_json") or "{}")
            if not item.get("placement_side") and isinstance(item["geometry_2d"], dict):
                item["placement_side"] = item["geometry_2d"].get("placement_side")
            if item.get("clock_angle_deg") is None and isinstance(item["geometry_2d"], dict):
                item["clock_angle_deg"] = item["geometry_2d"].get("clock_angle_deg")
            out.append(item)
        return out

    @staticmethod
    def _decode_drawing_row(d_row: sqlite3.Row) -> Dict[str, Any]:
        d_meta = dict(d_row)
        try:
            d_meta["process_callouts"] = json.loads(d_meta.get("process_callouts_json") or "[]")
        except Exception:
            d_meta["process_callouts"] = []
        try:
            d_meta["view_topology"] = json.loads(d_meta.get("view_topology_json") or "{}")
        except Exception:
            d_meta["view_topology"] = {}
        try:
            d_meta["general_tolerance_table"] = json.loads(d_meta.get("general_tolerance_table_json") or "[]")
        except Exception:
            d_meta["general_tolerance_table"] = []
        return d_meta

    def _resolve_drawing_row(self, conn: sqlite3.Connection, drawing_ref: str) -> Optional[sqlite3.Row]:
        ref = str(drawing_ref or "").strip()
        if not ref:
            return None
        stem = Path(ref).stem
        candidates = [ref, f"{stem}.dxf", f"{stem}.DXF"]
        for cand in candidates:
            d_row = conn.execute(
                "SELECT * FROM drawings WHERE drawing_file = ? COLLATE NOCASE LIMIT 1",
                (cand,),
            ).fetchone()
            if d_row is not None:
                return d_row
        return conn.execute(
            "SELECT * FROM drawings WHERE drawing_file LIKE ? COLLATE NOCASE LIMIT 1",
            (f"{stem}%",),
        ).fetchone()

    def get_drawing_metadata(self, drawing_file: str) -> Optional[Dict[str, Any]]:
        """Return parsed drawing-level metadata including view_topology, general_tolerance_table,
        and process_callouts for a historical drawing reference.
        """
        with self._connect() as conn:
            d_row = self._resolve_drawing_row(conn, drawing_file)
            if d_row is None:
                return None
            return self._decode_drawing_row(d_row)

    def get_drawing_cases(
        self,
        drawing_ref: str,
        *,
        only_eligible: bool = True,
        include_general_tol: bool = False,
        include_reference: bool = False,
    ) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
        """Fetch drawing metadata and extracted cases for a single historical company drawing.

        When include_general_tol=True, returns BOTH explicit-tolerance and general-tolerance
        (tol_mode='NONE') verified/high/medium annotations for complete 1-click apply.
        When include_reference=True, also includes parenthesized reference dimensions (is_reference=1).
        """
        ref = str(drawing_ref or "").strip()
        if not ref:
            return None, []
        with self._connect() as conn:
            d_row = self._resolve_drawing_row(conn, ref)
            if d_row is None:
                return None, []
            d_meta = self._decode_drawing_row(d_row)
            df = str(d_meta["drawing_file"])
            where = "drawing_file = ? AND drawing_domain = 'CORE_MECHANICAL'"
            if not include_reference:
                where += " AND is_reference = 0"
            if include_general_tol:
                where += " AND evidence_tier IN ('VERIFIED_3D_AAG', 'AUTO_2D_HIGH', 'AUTO_2D_MEDIUM')"
            elif only_eligible:
                where += " AND retrieval_eligible = 1"
            c_rows = conn.execute(
                f"""
                SELECT * FROM tolerance_cases
                WHERE {where}
                ORDER BY
                    is_reference ASC,
                    is_explicit_tol DESC,
                    CASE evidence_tier
                        WHEN 'VERIFIED_3D_AAG' THEN 0
                        WHEN 'AUTO_2D_HIGH' THEN 1
                        WHEN 'AUTO_2D_MEDIUM' THEN 2
                        ELSE 3
                    END,
                    is_critical_cpk DESC,
                    confidence DESC,
                    nominal_value DESC
                """,
                (df,),
            ).fetchall()
        cases: List[Dict[str, Any]] = []
        for r in c_rows:
            item = dict(r)
            item["cpk_symbol"] = str(item.get("cpk_symbol") or "")
            item["view_type"] = str(item.get("view_type") or "front")
            item["evidence"] = json.loads(item.pop("evidence_json") or "[]")
            item["aag_match"] = json.loads(item.pop("aag_match_json") or "{}")
            item["geometry_2d"] = json.loads(item.pop("geometry_2d_json") or "{}")
            if not item.get("placement_side") and isinstance(item["geometry_2d"], dict):
                item["placement_side"] = item["geometry_2d"].get("placement_side")
            if item.get("clock_angle_deg") is None and isinstance(item["geometry_2d"], dict):
                item["clock_angle_deg"] = item["geometry_2d"].get("clock_angle_deg")
            cases.append(item)
        return d_meta, cases

    def get_stats(self) -> Dict[str, Any]:
        with self._connect() as conn:
            d_cnt = conn.execute("SELECT COUNT(*) FROM drawings").fetchone()[0]
            c_cnt = conn.execute("SELECT COUNT(*) FROM tolerance_cases").fetchone()[0]
            el_cnt = conn.execute(
                "SELECT COUNT(*) FROM tolerance_cases WHERE retrieval_eligible = 1"
            ).fetchone()[0]
            tiers = dict(
                conn.execute(
                    "SELECT evidence_tier, COUNT(*) FROM tolerance_cases GROUP BY evidence_tier"
                ).fetchall()
            )
            roles = dict(
                conn.execute(
                    "SELECT feature_role, COUNT(*) FROM tolerance_cases WHERE retrieval_eligible = 1 GROUP BY feature_role ORDER BY COUNT(*) DESC"
                ).fetchall()
            )
            fams = dict(
                conn.execute(
                    "SELECT part_family, COUNT(*) FROM drawings GROUP BY part_family ORDER BY COUNT(*) DESC"
                ).fetchall()
            )
            domains = dict(
                conn.execute(
                    "SELECT drawing_domain, COUNT(*) FROM drawings GROUP BY drawing_domain ORDER BY COUNT(*) DESC"
                ).fetchall()
            )
        return {
            "db_path": str(self.db_path),
            "total_drawings": d_cnt,
            "total_cases": c_cnt,
            "eligible_cases": el_cnt,
            "eligible_rate_pct": round(100.0 * el_cnt / max(1, c_cnt), 2),
            "tier_counts": tiers,
            "eligible_role_counts": roles,
            "drawing_part_families": fams,
            "drawing_domains": domains,
        }

    def get_selection_priors(
        self,
        part_families: Optional[List[str]] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Compute empirical Forcecon annotation priors per feature_role from CORE_MECHANICAL drawings.

        Returns {feature_role: {presence_rate, avg_per_dwg, cpk_count, drawing_count, total_drawings}}.
        """
        with self._connect() as conn:
            if part_families:
                ph = ",".join("?" for _ in part_families)
                total_dwgs = conn.execute(
                    f"SELECT COUNT(*) FROM drawings WHERE drawing_domain = 'CORE_MECHANICAL' AND part_family IN ({ph})",
                    part_families,
                ).fetchone()[0]
                rows = conn.execute(
                    f"""
                    SELECT feature_role,
                           COUNT(DISTINCT drawing_file) AS dwg_cnt,
                           COUNT(*) AS dim_cnt,
                           SUM(is_critical_cpk) AS cpk_cnt
                    FROM tolerance_cases
                    WHERE drawing_domain = 'CORE_MECHANICAL'
                      AND retrieval_eligible = 1
                      AND part_family IN ({ph})
                    GROUP BY feature_role
                    """,
                    part_families,
                ).fetchall()
            else:
                total_dwgs = conn.execute(
                    "SELECT COUNT(*) FROM drawings WHERE drawing_domain = 'CORE_MECHANICAL'"
                ).fetchone()[0]
                rows = conn.execute(
                    """
                    SELECT feature_role,
                           COUNT(DISTINCT drawing_file) AS dwg_cnt,
                           COUNT(*) AS dim_cnt,
                           SUM(is_critical_cpk) AS cpk_cnt
                    FROM tolerance_cases
                    WHERE drawing_domain = 'CORE_MECHANICAL'
                      AND retrieval_eligible = 1
                    GROUP BY feature_role
                    """
                ).fetchall()

        if total_dwgs <= 0:
            return {}
        out: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            dwg_cnt = int(r["dwg_cnt"] or 0)
            dim_cnt = int(r["dim_cnt"] or 0)
            cpk_cnt = int(r["cpk_cnt"] or 0)
            rate = dwg_cnt / total_dwgs
            out[str(r["feature_role"])] = {
                "presence_rate": round(min(1.0, rate), 4),
                "avg_per_dwg": round(dim_cnt / max(1, dwg_cnt), 2),
                "cpk_count": cpk_cnt,
                "drawing_count": dwg_cnt,
                "total_drawings": int(total_dwgs),
            }
        return out

    def find_similar_company_drawings(
        self,
        *,
        part_families: Optional[List[str]] = None,
        nominal_anchors: Optional[Dict[str, Any]] = None,
        limit: int = 5,
    ) -> List[Dict[str, Any]]:
        """Find the most similar CORE_MECHANICAL Forcecon historical 2D drawings.

        Compares:
        1. Part family compatibility
        2. Multi-diameter fingerprint overlap (all 3D diameters + swept outer envelope vs 2D Ø dims)
        3. Overall envelope / linear dimension overlap (height / length / spans)
        """
        anchors = nominal_anchors or {}
        target_len = float(anchors.get("overall_length") or 0.0)
        target_wid = float(anchors.get("overall_width") or 0.0)
        target_od = float(anchors.get("outer_diameter") or 0.0)
        target_id = float(anchors.get("inner_diameter") or 0.0)
        target_h = float(anchors.get("overall_height") or 0.0)
        is_thin_sheet_3d = bool(anchors.get("is_thin_sheet_3d"))
        is_axial_frame_3d = bool(anchors.get("is_axial_frame_3d"))
        is_open_inlet_cover_3d = bool(anchors.get("is_open_inlet_cover_3d"))
        model_diams = sorted({
            round(float(v), 2)
            for v in (anchors.get("diameters_mm") or [])
            if float(v) >= 1.0
        })
        # Include swept outer envelope (e.g. sculpted fan blade tip diameter from 3D bbox!)
        if target_len >= 5.0 and all(abs(d - target_len) > 1.0 for d in model_diams):
            model_diams.append(round(target_len, 2))
        if target_od >= 1.0 and all(abs(d - target_od) > 0.5 for d in model_diams):
            model_diams.append(round(target_od, 2))
        model_linears = sorted({
            round(float(v), 2)
            for v in (anchors.get("linears_mm") or [])
            if float(v) >= 0.5
        })
        for lv in (target_h, target_len):
            if lv >= 0.5 and all(abs(x - lv) > 0.5 for x in model_linears):
                model_linears.append(round(lv, 2))

        fam_set = {f.upper() for f in (part_families or [])}

        with self._connect() as conn:
            d_rows = conn.execute(
                """
                SELECT drawing_file, title_raw, part_family, material_raw, material_process,
                       drawn_by, has_cpk_notes, dim_count, extracted_at
                FROM drawings
                WHERE drawing_domain = 'CORE_MECHANICAL' AND dim_count > 0 AND COALESCE(admin_disabled, 0) = 0
                """
            ).fetchall()
            c_rows = conn.execute(
                """
                SELECT drawing_file, dimension_category, feature_role, nominal_value, prefix, upper_dev, lower_dev,
                       fit_class, tol_mode, is_explicit_tol, is_reference, is_critical_cpk, cpk_marker, evidence_tier, confidence
                FROM tolerance_cases
                WHERE drawing_domain = 'CORE_MECHANICAL'
                  AND evidence_tier IN ('VERIFIED_3D_AAG', 'AUTO_2D_HIGH', 'AUTO_2D_MEDIUM')
                ORDER BY is_reference ASC, is_explicit_tol DESC, is_critical_cpk DESC, confidence DESC
                """
            ).fetchall()

        cases_by_dwg: Dict[str, List[Dict[str, Any]]] = {}
        for cr in c_rows:
            cases_by_dwg.setdefault(str(cr["drawing_file"]), []).append(dict(cr))

        scored: List[Dict[str, Any]] = []
        fam_3d = str(anchors.get("part_family_3d") or "").upper()
        is_rot_3d = bool(anchors.get("is_rotationally_symmetric"))
        model_overall_env = max(target_len, target_od, max(model_diams) if model_diams else 0.0)

        for dr in d_rows:
            df = str(dr["drawing_file"])
            dcases = cases_by_dwg.get(df) or []
            if not dcases:
                continue
            fam = str(dr["part_family"] or "GENERAL").upper()
            title_raw_s = str(dr["title_raw"] or "")
            fam_exact = fam in fam_set if fam_set else True
            if fam_set and not fam_exact:
                continue
            # Strictly separate cylindrical motor cups (馬達外殼/鐵殼) from non-rotational flat/box housings (底座/上蓋)
            is_motor_cup_dwg = ("馬達外殼" in title_raw_s or "鐵殼" in title_raw_s) and ("底座" not in title_raw_s and "外框" not in title_raw_s)
            if fam_3d == "PLATE_HOUSING_BRACKET" and not is_rot_3d and is_motor_cup_dwg:
                continue

            # 1. Family base score (0.18 — prevents unrelated parts in the same family from inflating to 80%+)
            score = 0.18 if fam_exact else 0.08

            # Deduplicated Ø and Linear fingerprints across ALL non-reference dims (including general-tol dims!)
            dwg_diams = sorted({
                round(float(c["nominal_value"]), 2)
                for c in dcases
                if c.get("dimension_category") == "DIAMETER" and float(c["nominal_value"]) >= 1.0
            })
            dwg_linears = sorted({
                round(float(c["nominal_value"]), 2)
                for c in dcases
                if c.get("dimension_category") == "LINEAR" and float(c["nominal_value"]) >= 0.4
            })
            if not dwg_diams and not dwg_linears:
                continue

            # 2. Primary Envelope Match (0.24): overall length/width/height & max OD envelope
            env_parts: List[float] = []
            overall_cands = [
                float(c["nominal_value"])
                for c in dcases
                if c.get("feature_role") in ("overall_length", "overall_width", "overall_height")
                and float(c["nominal_value"]) >= 1.0
            ]
            # Use true max linear span across all LINEAR dims so untagged overall spans are never truncated
            dwg_max_lin = max(dwg_linears) if dwg_linears else (max(overall_cands) if overall_cands else 0.0)
            if dwg_max_lin > 0.5 and target_len > 0.5:
                best_env_rel = abs(dwg_max_lin - target_len) / max(1.0, target_len)
                if fam == "BLADE_IMPELLER" and target_h > 0.5:
                    best_env_rel = min(best_env_rel, abs(dwg_max_lin - target_h) / max(1.0, target_h))
                env_parts.append(1.0 if best_env_rel <= 0.015 else max(0.0, 1.0 - best_env_rel / 0.28))
            if target_wid > 5.0 and dwg_linears:
                wid_err = min(abs(dl - target_wid) for dl in dwg_linears) / max(1.0, target_wid)
                env_parts.append(1.0 if wid_err <= 0.025 else max(0.0, 1.0 - wid_err / 0.28))
            dwg_max_d = max(dwg_diams) if dwg_diams else 0.0
            model_max_d = max(model_diams) if model_diams else max(target_od, target_len)
            if dwg_max_d > 0.5 and model_max_d > 0.5:
                rel_d = abs(dwg_max_d - model_max_d) / max(1.0, model_max_d)
                env_parts.append(1.0 if rel_d <= 0.025 else max(0.0, 1.0 - rel_d / 0.28))
            if env_parts:
                score += 0.24 * (sum(env_parts) / len(env_parts))
            else:
                score += 0.06

            # 3. Strict Size-Weighted Multi-Diameter Fingerprint (0.30)
            matched_diams: List[float] = []
            if dwg_diams and model_diams:
                per_d_scores: List[float] = []
                per_d_weights: List[float] = []
                max_dd = max(dwg_diams) or 1.0
                for dd in dwg_diams:
                    best_err = min(abs(dd - md) for md in model_diams)
                    tol_d = max(0.35, dd * 0.025)
                    w_d = 0.45 + 0.55 * (dd / max_dd)
                    per_d_weights.append(w_d)
                    if best_err <= tol_d:
                        matched_diams.append(dd)
                        per_d_scores.append(1.0 * w_d)
                    else:
                        rel = best_err / max(1.0, dd)
                        per_d_scores.append(max(0.0, 1.0 - rel / 0.14) * w_d)
                diam_sim_val = sum(per_d_scores) / max(1e-6, sum(per_d_weights))
                d_cov = min(1.0, math.log1p(len(matched_diams)) / math.log1p(6.0)) if matched_diams else 0.30
                score += 0.30 * diam_sim_val * (0.55 + 0.45 * d_cov)
                if len(matched_diams) >= 5 and (len(matched_diams) / len(dwg_diams)) >= 0.70:
                    score += 0.18 * (len(matched_diams) / len(dwg_diams))
            elif not dwg_diams:
                score += 0.08

            # 4. Size-Weighted Full-Drawing Linear Coverage (0.28)
            if dwg_linears and model_linears:
                lin_hits = 0
                lin_sims: List[float] = []
                lin_weights: List[float] = []
                max_dl = max(dwg_linears) or 1.0
                for dl in dwg_linears:
                    best_err = min(abs(dl - ml) for ml in model_linears)
                    rel = best_err / max(1.0, dl)
                    w_l = 0.45 + 0.55 * (dl / max_dl)
                    lin_weights.append(w_l)
                    if best_err <= max(0.35, dl * 0.03):
                        lin_hits += 1
                        lin_sims.append(1.0 * w_l)
                    else:
                        lin_sims.append(max(0.0, 1.0 - rel / 0.18) * w_l)
                lin_hit_rate = lin_hits / len(dwg_linears)
                lin_mean = sum(lin_sims) / max(1e-6, sum(lin_weights))
                score += 0.28 * (0.45 * lin_hit_rate + 0.55 * lin_mean)
            elif not dwg_linears:
                score += 0.08

            # 5. Universal Smooth Envelope Scale Gate:
            #    Continuous decay above 1.15x scale mismatch (gentle 1.15..1.35, steeper >1.35, floored at 0.20).
            #    Using max(dwg_max_lin, dwg_max_d) protects envelope comparison even when a drawing omits an OD prefix.
            dwg_overall_env = max(dwg_max_lin, dwg_max_d)
            if dwg_overall_env >= 0.4 and model_overall_env >= 2.0:
                env_ratio = max(dwg_overall_env, model_overall_env) / min(dwg_overall_env, model_overall_env)
                if env_ratio > 1.15:
                    if env_ratio <= 1.35:
                        scale_gate = (1.15 / env_ratio) ** 0.75
                    else:
                        at_135 = (1.15 / 1.35) ** 0.75
                        scale_gate = max(0.20, at_135 * ((1.35 / env_ratio) ** 1.45))
                    score *= scale_gate

            # Guard ultra-sparse 1-2 dim drawings from outranking well-dimensioned geometric matches
            if (len(dwg_diams) + len(dwg_linears)) < 3:
                score *= 0.40

            # 6. Universal Process / Structural Subtype Compatibility Gate (pure geometry + DB process, ZERO filenames!):
            #    Prevents thin sheet-metal stamping dishes/baseplates from matching deep-cavity molded housings,
            #    and ensures thick square axial frames prioritize matching axial fan frames.
            dwg_proc = str(dr["material_process"] or "UNKNOWN").upper()
            if fam_3d == "PLATE_HOUSING_BRACKET":
                if is_thin_sheet_3d:
                    if dwg_proc == "SHEET_METAL":
                        score += 0.14
                    elif dwg_proc == "PLASTIC_INJECTION":
                        score *= 0.62 if len(dcases) >= 38 else 0.74
                    # Thin stamped plate vs deep-cavity housing axial-height discrimination
                    if 0.15 < target_h <= 2.5 and (target_len <= 0.0 or (target_h / max(target_len, 1e-6)) <= 0.068):
                        deep_h_thresh = max(6.0, target_h * 2.5)
                        excess_overall_h_thresh = max(4.0, target_h * 2.5)
                        cavity_upper_bound = max(35.0, 0.45 * dwg_overall_env) if dwg_overall_env > 10.0 else 35.0
                        overall_h_vals = [
                            float(c["nominal_value"])
                            for c in dcases
                            if c.get("feature_role") == "overall_height" and float(c["nominal_value"]) >= 0.2
                        ]
                        # Note: on stamped sheet-metal plates, planar rib/slot offsets are often tagged step_height;
                        # only treat step_height as deep-cavity axial height on non-sheet-metal (molded/machined) drawings.
                        step_h_vals = (
                            [
                                float(c["nominal_value"])
                                for c in dcases
                                if c.get("feature_role") == "step_height"
                                and 0.2 <= float(c["nominal_value"]) <= cavity_upper_bound
                            ]
                            if dwg_proc != "SHEET_METAL"
                            else []
                        )
                        thin_wall_vals = [
                            float(c["nominal_value"])
                            for c in dcases
                            if c.get("feature_role") in ("wall_thickness", "thickness", "overall_height", "step_height")
                            and 0.15 <= float(c["nominal_value"]) <= 3.5
                        ]
                        has_matching_thin_h = any(
                            abs(v - target_h) <= max(0.25, 0.35 * target_h)
                            for v in thin_wall_vals
                        )
                        has_deep_cavity_h = any(v >= deep_h_thresh for v in (overall_h_vals + step_h_vals))
                        has_excess_overall_h = any(v >= excess_overall_h_thresh for v in overall_h_vals)
                        if has_deep_cavity_h and not has_matching_thin_h:
                            score *= 0.72
                        elif has_excess_overall_h and not has_matching_thin_h:
                            score *= 0.85
                        elif has_matching_thin_h and not has_deep_cavity_h:
                            score += 0.05
                elif is_axial_frame_3d:
                    # Thick square axial frame (h >= 14mm, w/L >= 0.88): strongly reward matching large-bore + thick-height frames
                    has_big_duct = (dwg_max_d >= 0.72 * target_len)
                    has_thick_h = any(12.0 <= dl <= target_h * 1.35 for dl in dwg_linears)
                    if fam == "CASING" and has_big_duct and has_thick_h:
                        score += 0.22
                    elif fam == "CASING" and (has_big_duct or has_thick_h):
                        score += 0.10
                    else:
                        score *= 0.65
                else:
                    # Thick molded housing / cover assy (h > 4.8mm)
                    if dwg_proc == "PLASTIC_INJECTION":
                        score += 0.07
                    elif dwg_proc == "SHEET_METAL" and target_h >= 7.0:
                        score *= 0.80
                if is_open_inlet_cover_3d:
                    if fam == "COVER":
                        score += 0.08
                    else:
                        score *= 0.72
                elif not is_axial_frame_3d:
                    if fam in ("CASING", "BRACKET", "PLATE"):
                        score += 0.06
                    elif fam == "COVER":
                        score *= 0.70
                # Mild sparsity tie-breaker so a 10-dim sparse drawing doesn't beat an equally-matched 20+ dim drawing
                if len(dcases) < 12:
                    score -= 0.04

            # Keep CPK / 3D verification counts strictly for tie-breaking & UI display (never distort geometric similarity!)
            cpk_cnt = sum(1 for c in dcases if c.get("is_critical_cpk"))
            v3d_cnt = sum(1 for c in dcases if c.get("evidence_tier") == "VERIFIED_3D_AAG")

            stem = Path(df).stem
            key_dims: List[Dict[str, Any]] = []
            for c in dcases[:16]:
                u, l = c.get("upper_dev"), c.get("lower_dev")
                if c.get("fit_class"):
                    tstr = str(c["fit_class"])
                elif u is not None and l is not None:
                    if abs(float(u) + float(l)) < 1e-6:
                        tstr = f"±{abs(float(u)):.2f}"
                    else:
                        tstr = f"({float(u):+.3f}/{float(l):+.3f})"
                else:
                    tstr = "一般公差"
                pref = str(c.get("prefix") or "")
                key_dims.append(
                    {
                        "intent_id": f"{stem}_{c['feature_role']}_{c['nominal_value']}",
                        "name": f"{c['feature_role']} {pref}{float(c['nominal_value']):.2f}",
                        "measurement_role": str(c["feature_role"]),
                        "nominal_value": float(c["nominal_value"]),
                        "tolerance_str": tstr,
                        "is_critical_cpk": bool(c.get("is_critical_cpk")),
                        "evidence_tier": str(c.get("evidence_tier") or ""),
                    }
                )

            scored.append(
                {
                    "snapshot_id": f"comp_{stem}",
                    "source_type": "COMPANY_HISTORICAL",
                    "source_label": "力致發行原圖",
                    "can_apply_clone": True,
                    "part_name": stem,
                    "drawing_file": df,
                    "title_raw": str(dr["title_raw"] or ""),
                    "part_family": fam,
                    "customer_id": None,
                    "customer_name": f"力致原圖庫 ({dr['title_raw'] or fam})",
                    "material_process": str(dr["material_process"] or "UNKNOWN"),
                    "material_raw": str(dr["material_raw"] or ""),
                    "drawn_by": str(dr["drawn_by"] or ""),
                    "render_id": "",
                    "matched_diameters_count": len(matched_diams),
                    "total_diameters_count": len(dwg_diams),
                    "similarity": round(min(0.99, score), 3),
                    "_raw_score": round(score, 6),
                    "cpk_count": cpk_cnt,
                    "verified_3d_count": v3d_cnt,
                    "selections": key_dims,
                    "created_at": str(dr["extracted_at"] or ""),
                }
            )

        scored.sort(key=lambda x: (-x["_raw_score"], -x["matched_diameters_count"], -x["verified_3d_count"], x["part_name"]))
        top_items = scored[:limit]
        for item in top_items:
            item.pop("_raw_score", None)
        return top_items

    # ------------------------------------------------------------------
    # Admin Knowledge-Base Management (Schemes, Import Batches, QA)
    # ------------------------------------------------------------------

    def list_schemes(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    s.scheme_id, s.name, s.description, s.is_default, s.created_at,
                    COUNT(DISTINCT d.drawing_file) AS drawing_count,
                    SUM(CASE WHEN d.drawing_domain = 'CORE_MECHANICAL' AND COALESCE(d.admin_disabled, 0) = 0 THEN 1 ELSE 0 END) AS core_count
                FROM corpus_schemes s
                LEFT JOIN drawings d ON COALESCE(d.scheme_id, 'COMPANY_MAIN') = s.scheme_id
                GROUP BY s.scheme_id
                ORDER BY s.is_default DESC, s.created_at ASC
                """
            ).fetchall()
        return [
            {
                "scheme_id": r["scheme_id"],
                "name": r["name"],
                "description": r["description"] or "",
                "is_default": bool(r["is_default"]),
                "created_at": r["created_at"],
                "drawing_count": int(r["drawing_count"] or 0),
                "core_count": int(r["core_count"] or 0),
            }
            for r in rows
        ]

    def create_scheme(self, name: str, description: str = "") -> Dict[str, Any]:
        clean = str(name or "").strip()
        if not clean:
            raise ValueError("Scheme name is required")
        slug = re.sub(r"[^A-Za-z0-9]+", "_", clean).strip("_").upper()[:24]
        scheme_id = f"SCHEME_{slug}_{uuid.uuid4().hex[:6].upper()}" if slug else f"SCHEME_{uuid.uuid4().hex[:8].upper()}"
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO corpus_schemes (scheme_id, name, description, is_default, created_at) VALUES (?, ?, ?, 0, ?)",
                (scheme_id, clean, str(description or "").strip(), now),
            )
        return {
            "scheme_id": scheme_id,
            "name": clean,
            "description": str(description or "").strip(),
            "is_default": False,
            "created_at": now,
            "drawing_count": 0,
            "core_count": 0,
        }

    def existing_drawing_keys(self) -> Tuple[set[str], set[str]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT drawing_file, file_sha256 FROM drawings").fetchall()
        files = {str(r["drawing_file"]).lower() for r in rows if r["drawing_file"]}
        stems = {Path(str(r["drawing_file"])).stem.lower() for r in rows if r["drawing_file"]}
        hashes = {str(r["file_sha256"]).lower() for r in rows if r["file_sha256"]}
        return (files | stems, hashes)

    def create_batch(
        self,
        *,
        batch_name: str,
        scheme_id: str = "COMPANY_MAIN",
        source_folder: str = "",
        imported_by: str = "",
        total_files: int = 0,
        notes: str = "",
    ) -> Dict[str, Any]:
        now = datetime.now(timezone.utc)
        batch_id = f"batch_{now.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        iso = now.isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO import_batches (
                    batch_id, batch_name, scheme_id, source_folder, imported_by,
                    imported_at, status, total_files, notes
                ) VALUES (?, ?, ?, ?, ?, ?, 'RUNNING', ?, ?)
                """,
                (batch_id, batch_name.strip() or batch_id, scheme_id or "COMPANY_MAIN", source_folder, imported_by, iso, int(total_files), notes),
            )
        return {"batch_id": batch_id, "batch_name": batch_name.strip() or batch_id, "scheme_id": scheme_id, "imported_at": iso, "status": "RUNNING"}

    def update_batch(self, batch_id: str, **fields: Any) -> None:
        allowed = {
            "status", "total_files", "ingested_drawings", "core_drawings",
            "quarantined_drawings", "skipped_duplicates", "failed_files",
            "total_cases", "eligible_cases", "notes", "summary_json",
        }
        updates = []
        params: List[Any] = []
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k == "summary_json" and not isinstance(v, str):
                v = json.dumps(v, ensure_ascii=False)
            updates.append(f"{k} = ?")
            params.append(v)
        if not updates:
            return
        params.append(batch_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE import_batches SET {', '.join(updates)} WHERE batch_id = ?", params)

    def list_batches(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    b.*,
                    COALESCE(s.name, b.scheme_id) AS scheme_name,
                    (SELECT COUNT(*) FROM drawings d WHERE d.batch_id = b.batch_id) AS live_drawings,
                    (SELECT COUNT(*) FROM tolerance_cases tc WHERE tc.batch_id = b.batch_id AND tc.retrieval_eligible = 1) AS live_eligible_cases
                FROM import_batches b
                LEFT JOIN corpus_schemes s ON s.scheme_id = b.scheme_id
                ORDER BY b.imported_at DESC
                """
            ).fetchall()
            init_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN drawing_domain = 'CORE_MECHANICAL' THEN 1 ELSE 0 END) AS core_cnt,
                    MIN(extracted_at) AS first_at,
                    MAX(extracted_at) AS last_at
                FROM drawings
                WHERE COALESCE(batch_id, 'INITIAL_CORPUS') = 'INITIAL_CORPUS'
                """
            ).fetchone()
            init_cases = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_cases,
                    SUM(CASE WHEN retrieval_eligible = 1 THEN 1 ELSE 0 END) AS elig_cases
                FROM tolerance_cases
                WHERE COALESCE(batch_id, 'INITIAL_CORPUS') = 'INITIAL_CORPUS'
                """
            ).fetchone()

        result: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["summary"] = json.loads(d.pop("summary_json", "{}") or "{}")
            except Exception:
                d["summary"] = {}
            result.append(d)

        if init_row and int(init_row["total"] or 0) > 0:
            total_init = int(init_row["total"] or 0)
            core_init = int(init_row["core_cnt"] or 0)
            result.append(
                {
                    "batch_id": "INITIAL_CORPUS",
                    "batch_name": "初始建置公司歷史圖庫（3,090 張基準庫）",
                    "scheme_id": "COMPANY_MAIN",
                    "scheme_name": "公司通用圖庫（預設）",
                    "source_folder": "初始離線建置（力致基準庫 + ODA 全量匯入）",
                    "imported_by": "SYSTEM",
                    "imported_at": str(init_row["last_at"] or init_row["first_at"] or ""),
                    "status": "COMPLETED",
                    "total_files": total_init,
                    "ingested_drawings": total_init,
                    "core_drawings": core_init,
                    "quarantined_drawings": max(0, total_init - core_init),
                    "skipped_duplicates": 0,
                    "failed_files": 0,
                    "total_cases": int((init_cases["total_cases"] if init_cases else 0) or 0),
                    "eligible_cases": int((init_cases["elig_cases"] if init_cases else 0) or 0),
                    "live_drawings": total_init,
                    "live_eligible_cases": int((init_cases["elig_cases"] if init_cases else 0) or 0),
                    "notes": "系統初始掛載之歷史圖面基準庫（不建議整批撤回，可針對單張圖隔離或管理）",
                    "summary": {},
                }
            )
        return result

    def rollback_batch(self, batch_id: str) -> Dict[str, Any]:
        if not batch_id or batch_id == "INITIAL_CORPUS":
            raise ValueError("無法整批撤回初始基準圖庫（INITIAL_CORPUS），如需調整請針對單張圖面隔離或刪除")
        with self._connect() as conn:
            d_cnt = conn.execute("SELECT COUNT(*) FROM drawings WHERE batch_id = ?", (batch_id,)).fetchone()[0]
            c_cnt = conn.execute("SELECT COUNT(*) FROM tolerance_cases WHERE batch_id = ?", (batch_id,)).fetchone()[0]
            conn.execute("DELETE FROM tolerance_cases WHERE batch_id = ?", (batch_id,))
            conn.execute("DELETE FROM drawings WHERE batch_id = ?", (batch_id,))
            conn.execute(
                "UPDATE import_batches SET status = 'ROLLED_BACK', notes = COALESCE(notes, '') || ' [已由管理員撤回]' WHERE batch_id = ?",
                (batch_id,),
            )
        return {"batch_id": batch_id, "deleted_drawings": int(d_cnt), "deleted_cases": int(c_cnt)}

    def list_drawings(
        self,
        *,
        batch_id: Optional[str] = None,
        scheme_id: Optional[str] = None,
        domain: Optional[str] = None,
        part_family: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = 80,
        offset: int = 0,
    ) -> Dict[str, Any]:
        clauses: List[str] = []
        params: List[Any] = []
        if batch_id:
            clauses.append("COALESCE(d.batch_id, 'INITIAL_CORPUS') = ?")
            params.append(batch_id)
        if scheme_id:
            clauses.append("COALESCE(d.scheme_id, 'COMPANY_MAIN') = ?")
            params.append(scheme_id)
        if domain:
            if domain == "QUARANTINED":
                clauses.append("(d.drawing_domain != 'CORE_MECHANICAL' OR COALESCE(d.admin_disabled, 0) = 1)")
            else:
                clauses.append("d.drawing_domain = ?")
                params.append(domain)
        if part_family:
            clauses.append("d.part_family = ?")
            params.append(part_family)
        if search:
            like = f"%{search.strip()}%"
            clauses.append("(d.drawing_file LIKE ? OR d.part_number LIKE ? OR d.title_raw LIKE ? OR d.material_raw LIKE ?)")
            params.extend([like, like, like, like])

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connect() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) FROM drawings d {where}", params).fetchone()[0])
            rows = conn.execute(
                f"""
                SELECT
                    d.drawing_file, d.part_number, d.title_raw, d.drawing_domain,
                    d.drawing_domain_reason, d.part_family, d.material_raw, d.material_process,
                    d.drawn_by, d.dim_count, d.extracted_at,
                    COALESCE(d.batch_id, 'INITIAL_CORPUS') AS batch_id,
                    COALESCE(d.scheme_id, 'COMPANY_MAIN') AS scheme_id,
                    COALESCE(d.admin_disabled, 0) AS admin_disabled,
                    COALESCE(s.name, COALESCE(d.scheme_id, 'COMPANY_MAIN')) AS scheme_name,
                    (SELECT COUNT(*) FROM tolerance_cases tc WHERE tc.drawing_file = d.drawing_file) AS total_cases,
                    (SELECT COUNT(*) FROM tolerance_cases tc WHERE tc.drawing_file = d.drawing_file AND tc.retrieval_eligible = 1) AS eligible_cases
                FROM drawings d
                LEFT JOIN corpus_schemes s ON s.scheme_id = COALESCE(d.scheme_id, 'COMPANY_MAIN')
                {where}
                ORDER BY d.extracted_at DESC, d.drawing_file ASC
                LIMIT ? OFFSET ?
                """,
                [*params, int(limit), int(offset)],
            ).fetchall()
        return {
            "total": total,
            "limit": int(limit),
            "offset": int(offset),
            "items": [dict(r) for r in rows],
        }

    def set_drawing_enabled(self, drawing_file: str, enabled: bool) -> Dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT drawing_file, drawing_domain FROM drawings WHERE drawing_file = ?", (drawing_file,)).fetchone()
            if not row:
                raise KeyError(f"Drawing not found: {drawing_file}")
            disabled_val = 0 if enabled else 1
            conn.execute("UPDATE drawings SET admin_disabled = ? WHERE drawing_file = ?", (disabled_val, drawing_file))
            if not enabled:
                conn.execute("UPDATE tolerance_cases SET retrieval_eligible = 0 WHERE drawing_file = ?", (drawing_file,))
            elif row["drawing_domain"] == "CORE_MECHANICAL":
                conn.execute(
                    """
                    UPDATE tolerance_cases
                    SET retrieval_eligible = 1
                    WHERE drawing_file = ?
                      AND is_explicit_tol = 1
                      AND is_reference = 0
                      AND COALESCE(tol_mode, 'NONE') != 'NONE'
                      AND confidence >= 0.45
                    """,
                    (drawing_file,),
                )
            elig = int(
                conn.execute(
                    "SELECT COUNT(*) FROM tolerance_cases WHERE drawing_file = ? AND retrieval_eligible = 1",
                    (drawing_file,),
                ).fetchone()[0]
            )
        return {"drawing_file": drawing_file, "enabled": enabled, "eligible_cases": elig}

    def delete_drawing(self, drawing_file: str) -> Dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT drawing_file FROM drawings WHERE drawing_file = ?", (drawing_file,)).fetchone()
            if not row:
                raise KeyError(f"Drawing not found: {drawing_file}")
            c_cnt = int(conn.execute("SELECT COUNT(*) FROM tolerance_cases WHERE drawing_file = ?", (drawing_file,)).fetchone()[0])
            conn.execute("DELETE FROM tolerance_cases WHERE drawing_file = ?", (drawing_file,))
            conn.execute("DELETE FROM drawings WHERE drawing_file = ?", (drawing_file,))
        return {"drawing_file": drawing_file, "deleted_cases": c_cnt}


# Ergonomic alias for downstream V4 consumers
HistoricalStore = HistoricalToleranceStoreV3
