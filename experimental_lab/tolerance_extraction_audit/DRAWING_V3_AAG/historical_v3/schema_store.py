"""Isolated SQLite + JSON storage for V3 Intelligent Historical Tolerance Corpus.

Stored under DRAWING_V3_AAG/runs/historical_v3/v3_historical_tolerances.db.
Strictly separate from legacy feature_case_base.json and user v3_personal.db.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


DEFAULT_V3_HIST_DIR = Path(__file__).resolve().parents[1] / "runs" / "historical_v3"
DEFAULT_V3_HIST_DB = DEFAULT_V3_HIST_DIR / "v3_historical_tolerances.db"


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
                """
            )

            # Safe schema evolution for existing DB files created before drawing_domain was added
            d_cols = {r[1] for r in conn.execute("PRAGMA table_info(drawings)").fetchall()}
            if "drawing_domain" not in d_cols:
                conn.execute("ALTER TABLE drawings ADD COLUMN drawing_domain TEXT DEFAULT 'UNKNOWN'")
            if "drawing_domain_reason" not in d_cols:
                conn.execute("ALTER TABLE drawings ADD COLUMN drawing_domain_reason TEXT DEFAULT ''")
            tc_cols = {r[1] for r in conn.execute("PRAGMA table_info(tolerance_cases)").fetchall()}
            if "drawing_domain" not in tc_cols:
                conn.execute("ALTER TABLE tolerance_cases ADD COLUMN drawing_domain TEXT DEFAULT 'UNKNOWN'")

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
                    dim_count, notes_excerpt, extracted_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    now,
                ),
            )

    def upsert_cases_batch(self, cases: List[Dict[str, Any]]) -> None:
        if not cases:
            return
        rows = []
        for c in cases:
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
                    c.get("view_type", "ORTHO"),
                    c.get("evidence_tier", "UNRESOLVED_LOW"),
                    float(c.get("confidence", 0.0)),
                    1 if c.get("retrieval_eligible") else 0,
                    json.dumps(c.get("evidence", []), ensure_ascii=False),
                    json.dumps(c.get("aag_match") or {}, ensure_ascii=False),
                    json.dumps(c.get("geometry_2d") or {}, ensure_ascii=False),
                )
            )
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO tolerance_cases (
                    case_id, drawing_file, entity_handle, dim_type, dimension_category,
                    nominal_value, prefix, pattern_count, raw_text, is_reference,
                    is_critical_cpk, cpk_marker, tol_mode, fit_class, upper_dev,
                    lower_dev, tol_span, tol_source, is_explicit_tol, drawing_domain,
                    part_family, material_process, feature_role, feature_subtype, view_type,
                    evidence_tier, confidence, retrieval_eligible, evidence_json,
                    aag_match_json, geometry_2d_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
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
        include_medium: bool = True,
        limit: int = 80,
    ) -> List[Dict[str, Any]]:
        """Fast indexed query for V3 tolerance recommendations (strictly CORE_MECHANICAL)."""
        clauses = ["tc.retrieval_eligible = 1", "tc.drawing_domain = 'CORE_MECHANICAL'"]
        params: List[Any] = []
        if not include_medium:
            clauses.append("tc.evidence_tier IN ('VERIFIED_3D_AAG', 'AUTO_2D_HIGH')")
        if roles:
            ph = ",".join("?" for _ in roles)
            clauses.append(f"tc.feature_role IN ({ph})")
            params.extend(roles)
        if nominal is not None and nominal > 0:
            lo = max(0.05, nominal * (1.0 - nominal_ratio))
            hi = nominal * (1.0 + nominal_ratio) + 1.5
            clauses.append("tc.nominal_value BETWEEN ? AND ?")
            params.extend([lo, hi])
        sql = f"""
            SELECT tc.*, d.dxf_path, d.step_path, d.svg_path, d.title_raw, d.material_raw, d.drawn_by
            FROM tolerance_cases tc
            LEFT JOIN drawings d ON d.drawing_file = tc.drawing_file
            WHERE {' AND '.join(clauses)}
            ORDER BY
                CASE WHEN tc.part_family = ? THEN 0 ELSE 1 END,
                CASE tc.evidence_tier
                    WHEN 'VERIFIED_3D_AAG' THEN 0
                    WHEN 'AUTO_2D_HIGH' THEN 1
                    WHEN 'AUTO_2D_MEDIUM' THEN 2
                    ELSE 3
                END,
                tc.is_critical_cpk DESC,
                tc.confidence DESC
            LIMIT ?
        """
        params.append(part_family or "")
        params.append(int(limit))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["evidence"] = json.loads(item.pop("evidence_json") or "[]")
            item["aag_match"] = json.loads(item.pop("aag_match_json") or "{}")
            item["geometry_2d"] = json.loads(item.pop("geometry_2d_json") or "{}")
            out.append(item)
        return out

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
