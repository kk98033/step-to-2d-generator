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
from bisect import bisect_left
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


# =============================================================================
# V5-M2B Fine-Grained 10-Family Compatibility Matrix & Alias Expansion
# =============================================================================

_FAMILY_ALIAS_EXPAND: Dict[str, Tuple[str, ...]] = {
    "FIN": ("FIN_STACK", "HEATSINK"),
    "FIN_STACK": ("FIN_STACK", "HEATSINK"),
    "TUBE": ("HEATPIPE", "HEATSINK"),
    "PIPE": ("HEATPIPE", "HEATSINK"),
    "HEATPIPE": ("HEATPIPE", "HEATSINK"),
    "HEATPIPE_TUBE": ("HEATPIPE", "VAPOR_CHAMBER", "HEATSINK"),
    "VAPOR_CHAMBER": ("VAPOR_CHAMBER", "COLDPLATE", "HEATPIPE", "HEATSINK"),
    "COLDPLATE": ("COLDPLATE", "VAPOR_CHAMBER", "HEATSINK"),
    "COLDPLATE_PLATE": ("COLDPLATE", "VAPOR_CHAMBER", "HEATSINK"),
    "HEATSINK": ("HEATSINK", "FIN_STACK", "HEATPIPE", "VAPOR_CHAMBER", "COLDPLATE"),
    "PLATE": ("COLDPLATE", "VAPOR_CHAMBER", "COVER", "CASING", "BRACKET", "HEATSINK"),
    "COVER": ("COVER",),
    "COVER_SHELL": ("COVER", "CASING", "BRACKET"),
    "CASING": ("CASING",),
    "CASING_RING": ("CASING", "BUSHING", "BEARING"),
    "HOUSING_BLOWER": ("CASING", "COVER"),
    "BRACKET": ("BRACKET", "COVER", "CASING"),
    "IMPELLER_BLADE": ("BLADE_IMPELLER",),
    "BLADE_IMPELLER": ("BLADE_IMPELLER",),
    "SHAFT": ("SHAFT",),
    "BEARING": ("BEARING", "BUSHING"),
    "BUSHING": ("BUSHING", "BEARING"),
    "MODULE": ("ASSEMBLY",),
    "ASSEMBLY": ("ASSEMBLY",),
    "ASSEMBLY_MODULE": ("ASSEMBLY",),
}

_FAMILY_COMPAT_MATRIX: Dict[str, Dict[str, float]] = {
    "IMPELLER_BLADE": {
        "BLADE_IMPELLER": 1.00, "CASING": 0.14, "ASSEMBLY": 0.12,
    },
    "BLADE_IMPELLER": {
        "BLADE_IMPELLER": 1.00, "CASING": 0.14, "ASSEMBLY": 0.12,
    },
    "SHAFT": {
        "SHAFT": 1.00, "BUSHING": 0.42, "BEARING": 0.36, "CASING": 0.10,
    },
    "BEARING": {
        "BEARING": 1.00, "BUSHING": 0.80, "SHAFT": 0.35, "CASING": 0.20,
    },
    "BUSHING": {
        "BUSHING": 1.00, "BEARING": 0.78, "SHAFT": 0.35, "CASING": 0.25,
    },
    "HEATPIPE_TUBE": {
        "HEATPIPE": 1.00, "VAPOR_CHAMBER": 0.56, "HEATSINK": 0.54,
        "COLDPLATE": 0.36, "FIN_STACK": 0.32, "ASSEMBLY": 0.22,
        "BRACKET": 0.12, "CASING": 0.10, "COVER": 0.10, "BLADE_IMPELLER": 0.05,
    },
    "HEATPIPE": {
        "HEATPIPE": 1.00, "VAPOR_CHAMBER": 0.56, "HEATSINK": 0.54,
        "COLDPLATE": 0.36, "FIN_STACK": 0.32, "ASSEMBLY": 0.22,
        "BLADE_IMPELLER": 0.05,
    },
    "VAPOR_CHAMBER": {
        "VAPOR_CHAMBER": 1.00, "COLDPLATE": 0.76, "HEATSINK": 0.68,
        "HEATPIPE": 0.58, "FIN_STACK": 0.40, "COVER": 0.28, "CASING": 0.22,
        "BRACKET": 0.20, "BLADE_IMPELLER": 0.05,
    },
    "FIN_STACK": {
        "FIN_STACK": 1.00, "HEATSINK": 0.88, "COLDPLATE": 0.50,
        "VAPOR_CHAMBER": 0.44, "HEATPIPE": 0.34, "BRACKET": 0.24,
        "COVER": 0.22, "CASING": 0.20, "BLADE_IMPELLER": 0.05,
    },
    "COLDPLATE_PLATE": {
        "COLDPLATE": 1.00, "HEATSINK": 0.84, "VAPOR_CHAMBER": 0.78,
        "FIN_STACK": 0.50, "COVER": 0.34, "BRACKET": 0.34,
        "CASING": 0.24, "HEATPIPE": 0.28, "BLADE_IMPELLER": 0.05,
    },
    "COLDPLATE": {
        "COLDPLATE": 1.00, "HEATSINK": 0.84, "VAPOR_CHAMBER": 0.78,
        "FIN_STACK": 0.50, "COVER": 0.34, "BRACKET": 0.34,
        "CASING": 0.24, "BLADE_IMPELLER": 0.05,
    },
    "COVER_SHELL": {
        "COVER": 1.00, "CASING": 0.66, "BRACKET": 0.56, "COLDPLATE": 0.40,
        "VAPOR_CHAMBER": 0.34, "HEATSINK": 0.30, "BLADE_IMPELLER": 0.06,
    },
    "COVER": {
        "COVER": 1.00, "CASING": 0.66, "BRACKET": 0.56, "COLDPLATE": 0.40,
        "BLADE_IMPELLER": 0.06,
    },
    "HOUSING_BLOWER": {
        "CASING": 1.00, "COVER": 0.66, "BRACKET": 0.56, "BUSHING": 0.36,
        "ASSEMBLY": 0.32, "COLDPLATE": 0.35, "BLADE_IMPELLER": 0.06,
    },
    "CASING_RING": {
        "CASING": 1.00, "BUSHING": 0.62, "BEARING": 0.55, "COVER": 0.45,
        "BRACKET": 0.38, "BLADE_IMPELLER": 0.08,
    },
    "CASING": {
        "CASING": 1.00, "COVER": 0.66, "BRACKET": 0.56, "BUSHING": 0.40,
        "BLADE_IMPELLER": 0.06,
    },
    "BRACKET": {
        "BRACKET": 1.00, "COVER": 0.78, "CASING": 0.78, "COLDPLATE": 0.52,
        "HEATSINK": 0.38, "BLADE_IMPELLER": 0.06,
    },
    "PLATE_HOUSING_BRACKET": {
        "CASING": 0.96, "COVER": 0.92, "BRACKET": 0.90, "COLDPLATE": 0.80,
        "VAPOR_CHAMBER": 0.72, "HEATSINK": 0.75, "FIN_STACK": 0.65,
        "LAMINATION": 0.45, "BLADE_IMPELLER": 0.06,
    },
    "ASSEMBLY_MODULE": {
        "ASSEMBLY": 1.00, "COLDPLATE": 0.78, "HEATSINK": 0.52, "CASING": 0.42,
        "VAPOR_CHAMBER": 0.42, "FIN_STACK": 0.36, "COVER": 0.35, "HEATPIPE": 0.30,
        "BRACKET": 0.28, "BLADE_IMPELLER": 0.18,
    },
    "ASSEMBLY": {
        "ASSEMBLY": 1.00, "COLDPLATE": 0.78, "HEATSINK": 0.52, "CASING": 0.42,
        "COVER": 0.35, "BLADE_IMPELLER": 0.18,
    },
}

_RE_DB_COUNT_TOKEN = re.compile(
    r"(?:(\d{1,3})\s*(?:葉|叶|片|齒|齿|PCS|BLADES?|FINS?)|(?:數量|数量|總數量|总数量)\s*[:：=]?\s*(\d{1,3}))",
    re.IGNORECASE,
)


def _nearest_dist_sorted(vals: List[float], target: float) -> float:
    """Exact O(log N) nearest-neighbor distance in a sorted non-empty float list."""
    n = len(vals)
    idx = bisect_left(vals, target)
    if idx == 0:
        return abs(vals[0] - target)
    if idx >= n:
        return abs(target - vals[-1])
    d_lo = target - vals[idx - 1]
    d_hi = vals[idx] - target
    return d_lo if d_lo <= d_hi else d_hi


def _expand_family_filter(part_families: Optional[List[str]]) -> set[str]:
    if not part_families:
        return set()
    expanded: set[str] = set()
    for raw in part_families:
        tok = str(raw or "").strip().upper()
        if not tok:
            continue
        expanded.add(tok)
        for alias in _FAMILY_ALIAS_EXPAND.get(tok, ()):
            expanded.add(alias)
    return expanded


def _family_compatibility(query_fam: str, db_fam: str, expanded_filter: set[str]) -> float:
    qf = (query_fam or "").strip().upper()
    df = (db_fam or "GENERAL").strip().upper()
    if qf and qf in _FAMILY_COMPAT_MATRIX:
        row = _FAMILY_COMPAT_MATRIX[qf]
        if df in row:
            return row[df]
        return 1.00 if df == qf else 0.08
    if expanded_filter:
        return 1.00 if df in expanded_filter else 0.15
    return 0.75 if df != "GENERAL" else 0.40


def _extract_db_pattern_counts(
    dcases: List[Dict[str, Any]],
    title_raw: str,
    notes_excerpt: str,
) -> List[int]:
    counts: set[int] = set()
    for c in dcases:
        pc = int(c.get("pattern_count") or 1)
        if 2 <= pc <= 120:
            counts.add(pc)
    blob = f"{title_raw or ''} {notes_excerpt or ''}"
    for m in _RE_DB_COUNT_TOKEN.finditer(blob):
        val_s = m.group(1) or m.group(2)
        if val_s:
            try:
                v = int(val_s)
                if 2 <= v <= 200:
                    counts.add(v)
            except Exception:
                pass
    return sorted(counts)


class HistoricalToleranceStoreV3:
    """SQLite-backed store for V3 extracted historical drawings & tolerance cases."""

    def __init__(self, db_path: Optional[str | Path] = None):
        self.db_path = Path(db_path) if db_path else DEFAULT_V3_HIST_DB
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        self._sim_corpus_cache: Dict[Tuple[Tuple[str, ...], bool], Tuple[int, List[Dict[str, Any]]]] = {}

    def _get_sim_corpus(
        self,
        domains_to_query: List[str],
        explicit_non_3d: bool,
    ) -> List[Dict[str, Any]]:
        """Load and pre-parse drawing + case + 1:1 view-topology fingerprints once per DB mtime."""
        try:
            mtime_ns = self.db_path.stat().st_mtime_ns
        except OSError:
            mtime_ns = 0
        ckey = (tuple(domains_to_query), bool(explicit_non_3d))
        cached = self._sim_corpus_cache.get(ckey)
        if cached is not None and cached[0] == mtime_ns:
            return cached[1]

        tier_clause = (
            ""
            if explicit_non_3d
            else "AND evidence_tier IN ('VERIFIED_3D_AAG', 'AUTO_2D_HIGH', 'AUTO_2D_MEDIUM')"
        )
        dom_placeholders = ",".join("?" for _ in domains_to_query)
        with self._connect() as conn:
            d_rows = conn.execute(
                f"""
                SELECT drawing_file, title_raw, drawing_domain, part_family, material_raw, material_process,
                       drawn_by, has_cpk_notes, view_count, dim_count, notes_excerpt, view_topology_json,
                       spec_tables_json, extracted_at
                FROM drawings
                WHERE drawing_domain IN ({dom_placeholders})
                  AND dim_count > 0
                  AND COALESCE(admin_disabled, 0) = 0
                """,
                domains_to_query,
            ).fetchall()
            c_rows = conn.execute(
                f"""
                SELECT drawing_file, dimension_category, feature_role, nominal_value, prefix, pattern_count,
                       upper_dev, lower_dev, fit_class, tol_mode, is_explicit_tol, is_reference,
                       is_critical_cpk, cpk_marker, evidence_tier, confidence
                FROM tolerance_cases
                WHERE drawing_domain IN ({dom_placeholders})
                  {tier_clause}
                ORDER BY is_reference ASC, is_explicit_tol DESC, is_critical_cpk DESC, confidence DESC
                """,
                domains_to_query,
            ).fetchall()

        cases_by_dwg: Dict[str, List[Dict[str, Any]]] = {}
        for cr in c_rows:
            cases_by_dwg.setdefault(str(cr["drawing_file"]), []).append(dict(cr))

        entries: List[Dict[str, Any]] = []
        for dr in d_rows:
            df = str(dr["drawing_file"])
            dcases = cases_by_dwg.get(df) or []
            if not dcases:
                continue
            fam = str(dr["part_family"] or "GENERAL").strip().upper()
            dwg_domain = str(dr["drawing_domain"] or "CORE_MECHANICAL").strip().upper()
            title_raw_s = str(dr["title_raw"] or "")
            notes_ex = str(dr["notes_excerpt"] or "")

            dwg_diams = sorted({
                round(float(c["nominal_value"]), 3)
                for c in dcases
                if c.get("dimension_category") == "DIAMETER" and float(c["nominal_value"]) >= 1.0
            })
            dwg_linears = sorted({
                round(float(c["nominal_value"]), 3)
                for c in dcases
                if c.get("dimension_category") == "LINEAR" and float(c["nominal_value"]) >= 0.4
            })
            dwg_radii = sorted({
                round(float(c["nominal_value"]), 3)
                for c in dcases
                if c.get("dimension_category") == "RADIUS" and float(c["nominal_value"]) >= 0.5
            })
            dwg_angles = sorted({
                round(float(c["nominal_value"]), 2)
                for c in dcases
                if c.get("dimension_category") == "ANGULAR" and 1.0 <= float(c["nominal_value"]) <= 179.9
            })
            if not dwg_diams and not dwg_linears:
                continue

            vt_views_spans: List[float] = []
            vt_view_pairs: List[Tuple[float, float, str]] = []
            vt_view_cnt = int(dr["view_count"] or 0)
            vt_has_sec = False
            vt_has_spec = bool(str(dr["spec_tables_json"] or "").strip() not in ("", "[]"))
            try:
                vt_obj = json.loads(dr["view_topology_json"] or "{}")
                if isinstance(vt_obj, dict):
                    vt_view_cnt = max(vt_view_cnt, int(vt_obj.get("view_count") or 0))
                    vt_has_sec = bool(vt_obj.get("has_section"))
                    if not vt_has_spec and vt_obj.get("spec_tables"):
                        vt_has_spec = True
                    for vw in (vt_obj.get("views") or []):
                        if isinstance(vw, dict) and not vw.get("is_detail") and not vw.get("is_iso") and vw.get("view_type") != "iso":
                            w_v = float(vw.get("width") or 0.0)
                            h_v = float(vw.get("height") or 0.0)
                            vt_str = str(vw.get("view_type") or "").strip().lower()
                            if w_v >= 0.4:
                                vt_views_spans.append(w_v)
                            if h_v >= 0.4:
                                vt_views_spans.append(h_v)
                            if w_v >= 0.4 and h_v >= 0.4:
                                vt_view_pairs.append((max(w_v, h_v), min(w_v, h_v), vt_str))
            except Exception:
                pass

            dwg_max_lin = max(dwg_linears) if dwg_linears else 0.0
            dwg_max_d = max(dwg_diams) if dwg_diams else 0.0
            dwg_dim_max = max(dwg_max_lin, dwg_max_d)

            vt_env_3: Optional[Tuple[float, float, float]] = None
            if vt_view_pairs:
                # Reject uncorroborated outlier views (e.g. unflagged ISO/callout boxes inflated >1.25x
                # beyond front/back views) by preferring canonical front/back views and cross-view consensus!
                fb_pairs = [p for p in vt_view_pairs if p[2] in ("front", "back")]
                if fb_pairs:
                    best_pair = max(fb_pairs, key=lambda p: (p[0] * p[1], p[0]))
                else:
                    # Prefer largest view corroborated by at least one other view span (within 10%)
                    corrob = []
                    for i_p, p in enumerate(vt_view_pairs):
                        if len(vt_view_pairs) <= 2 or any(
                            j_p != i_p and (
                                abs(p[0] - q[0]) <= max(3.0, 0.10 * p[0])
                                or abs(p[0] - q[1]) <= max(3.0, 0.10 * p[0])
                            )
                            for j_p, q in enumerate(vt_view_pairs)
                        ):
                            corrob.append(p)
                    pool_p = corrob if corrob else vt_view_pairs
                    best_pair = max(pool_p, key=lambda p: (p[0] * p[1], p[0]))

                vt_dmax = best_pair[0]
                vt_dmid = best_pair[1]
                is_1to1_sane = (
                    dwg_dim_max <= 0.4
                    or (0.72 * dwg_dim_max <= vt_dmax <= 3.20 * dwg_dim_max)
                )
                if is_1to1_sane and vt_dmax >= 1.0:
                    side_mins = [
                        p[1] for p in vt_view_pairs
                        if p[2] != "section" and 0.45 * vt_dmid <= p[0] <= 1.25 * vt_dmax
                    ]
                    if not side_mins:
                        side_mins = [p[1] for p in vt_view_pairs if p[0] >= 0.45 * vt_dmid]
                    vt_dmin = min(side_mins) if side_mins else vt_dmid
                    vt_env_3 = (
                        round(vt_dmax, 3),
                        round(max(vt_dmin, vt_dmid), 3),
                        round(min(vt_dmin, vt_dmid), 3),
                    )

            entries.append({
                "drawing_file": df,
                "title_raw": title_raw_s,
                "drawing_domain": dwg_domain,
                "part_family": fam,
                "material_raw": str(dr["material_raw"] or ""),
                "material_process": str(dr["material_process"] or "UNKNOWN").upper(),
                "drawn_by": str(dr["drawn_by"] or ""),
                "notes_excerpt": notes_ex,
                "extracted_at": str(dr["extracted_at"] or ""),
                "dcases": dcases,
                "dwg_diams": dwg_diams,
                "dwg_linears": dwg_linears,
                "dwg_radii": dwg_radii,
                "dwg_angles": dwg_angles,
                "dwg_max_lin": dwg_max_lin,
                "dwg_max_d": dwg_max_d,
                "dwg_dim_max": dwg_dim_max,
                "vt_views_spans": vt_views_spans,
                "vt_env_3": vt_env_3,
                "vt_view_cnt": vt_view_cnt,
                "vt_has_sec": vt_has_sec,
                "vt_has_spec": vt_has_spec,
                "db_counts": _extract_db_pattern_counts(dcases, title_raw_s, notes_ex),
                "h_role_cands": [
                    float(c["nominal_value"])
                    for c in dcases
                    if c.get("feature_role") in ("overall_height", "wall_thickness", "thickness", "step_height")
                    and float(c["nominal_value"]) >= 0.15
                ],
                "overall_h_vals": [
                    float(c["nominal_value"])
                    for c in dcases
                    if c.get("feature_role") == "overall_height" and float(c["nominal_value"]) >= 0.2
                ],
                "step_h_vals_raw": [
                    float(c["nominal_value"])
                    for c in dcases
                    if c.get("feature_role") == "step_height" and float(c["nominal_value"]) >= 0.2
                ],
                "thin_wall_vals": [
                    float(c["nominal_value"])
                    for c in dcases
                    if c.get("feature_role") in ("wall_thickness", "thickness", "overall_height", "step_height")
                    and 0.15 <= float(c["nominal_value"]) <= 3.5
                ],
                "is_motor_cup_dwg": ("馬達外殼" in title_raw_s or "鐵殼" in title_raw_s) and (
                    "底座" not in title_raw_s and "外框" not in title_raw_s
                ),
                "cpk_cnt": sum(1 for c in dcases if c.get("is_critical_cpk")),
                "v3d_cnt": sum(1 for c in dcases if c.get("evidence_tier") == "VERIFIED_3D_AAG"),
                "explicit_tol_cnt": sum(1 for c in dcases if c.get("is_explicit_tol")),
            })

        self._sim_corpus_cache[ckey] = (mtime_ns, entries)
        return entries

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _is_schema_ready_readonly(self) -> bool:
        """Zero-write fast check so read-only queries/subprocesses NEVER dirty db mtime or rebuild indexes."""
        try:
            if not self.db_path.is_file() or self.db_path.stat().st_size == 0:
                return False
            uri = f"file:{self.db_path.resolve().as_posix()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True)
            try:
                tables = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if not {"drawings", "tolerance_cases", "corpus_schemes"}.issubset(tables):
                    return False
                d_cols = {r[1] for r in conn.execute("PRAGMA table_info(drawings)").fetchall()}
                if not {
                    "drawing_domain",
                    "process_callouts_json",
                    "view_topology_json",
                    "general_tolerance_table_json",
                    "admin_disabled",
                    "file_sha256",
                    "spec_tables_json",
                }.issubset(d_cols):
                    return False
                tc_cols = {r[1] for r in conn.execute("PRAGMA table_info(tolerance_cases)").fetchall()}
                if not {
                    "drawing_domain",
                    "cpk_symbol",
                    "view_type",
                    "placement_side",
                    "clock_angle_deg",
                    "batch_id",
                    "scheme_id",
                    "dim_orientation",
                    "decimal_places",
                }.issubset(tc_cols):
                    return False
                idxs = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='index'"
                    ).fetchall()
                }
                if "idx_tc_role_nom" not in idxs:
                    return False
                has_default = conn.execute(
                    "SELECT 1 FROM corpus_schemes WHERE scheme_id = 'COMPANY_MAIN' LIMIT 1"
                ).fetchone()
                return has_default is not None
            finally:
                conn.close()
        except Exception:
            return False

    def _init_schema(self) -> None:
        if self._is_schema_ready_readonly():
            return
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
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
            if "spec_tables_json" not in d_cols:
                conn.execute("ALTER TABLE drawings ADD COLUMN spec_tables_json TEXT DEFAULT ''")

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
            if "dim_orientation" not in tc_cols:
                conn.execute("ALTER TABLE tolerance_cases ADD COLUMN dim_orientation TEXT DEFAULT ''")
            if "decimal_places" not in tc_cols:
                conn.execute("ALTER TABLE tolerance_cases ADD COLUMN decimal_places INTEGER DEFAULT 2")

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
        vt_obj = drawing.get("view_topology") or {}
        spec_tables_raw = drawing.get("spec_tables")
        if spec_tables_raw is None and isinstance(vt_obj, dict):
            spec_tables_raw = vt_obj.get("spec_tables")
        if isinstance(spec_tables_raw, str):
            spec_tables_json = spec_tables_raw
        elif spec_tables_raw is not None:
            spec_tables_json = json.dumps(spec_tables_raw, ensure_ascii=False)
        else:
            spec_tables_json = str(drawing.get("spec_tables_json") or "")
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
                    spec_tables_json,
                    extracted_at, batch_id, scheme_id, admin_disabled, file_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    drawing.get("notes_excerpt", "")[:4000],
                    json.dumps(drawing.get("process_callouts") or [], ensure_ascii=False),
                    json.dumps(vt_obj, ensure_ascii=False),
                    json.dumps(drawing.get("general_tolerance_table") or [], ensure_ascii=False),
                    spec_tables_json,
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
            raw_dec = c.get("decimal_places", 2)
            dec_places = 2 if raw_dec is None else int(raw_dec)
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
                    str(c.get("dim_orientation") or ""),
                    dec_places,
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
                    placement_side, clock_angle_deg, dim_orientation, decimal_places,
                    evidence_tier, confidence, retrieval_eligible, evidence_json,
                    aag_match_json, geometry_2d_json, batch_id, scheme_id
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                rows,
            )

    def insert_tolerance_cases(self, cases: List[Dict[str, Any]]) -> None:
        """Backward/V5-compatible alias for upsert_cases_batch."""
        self.upsert_cases_batch(cases)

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
        allow_domains: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Fast indexed query for V3/V5 tolerance recommendations (domain-isolated)."""
        fam_check = [str(f).strip().upper() for f in (part_families or []) if f]
        if part_family:
            fam_check.append(str(part_family).strip().upper())
        if allow_domains:
            doms = sorted({str(d).strip().upper() for d in allow_domains if str(d).strip()})
        elif any(f in ("ASSEMBLY", "ASSEMBLY_MODULE", "MODULE") for f in fam_check):
            doms = ["CORE_MECHANICAL", "ASSEMBLY_MODULE"]
        else:
            doms = ["CORE_MECHANICAL"]
        dom_ph = ",".join("?" for _ in doms)
        clauses = [
            "tc.retrieval_eligible = 1",
            f"tc.drawing_domain IN ({dom_ph})",
            "COALESCE(d.admin_disabled, 0) = 0",
        ]
        params: List[Any] = list(doms)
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
    def _normalize_spec_tables(raw_tables: Any) -> List[Dict[str, Any]]:
        """Normalize stored spec_tables JSON into render-ready dicts containing
        'title' (str), 'headers' (list[str]), and 'rows' (list[list[str]]).
        Backward-compatible with legacy entries that only stored flat 'texts'.
        """
        if not isinstance(raw_tables, list):
            return []

        def _dec(val: Any) -> str:
            s = str(val or "").strip()
            s = re.sub(r"%%[Dd]", "°", s)
            s = re.sub(r"%%[Pp]", "±", s)
            s = re.sub(r"%%[Cc]", "Ø", s)
            return re.sub(r"\s+", " ", s).strip()

        out: List[Dict[str, Any]] = []
        for entry in raw_tables:
            if not isinstance(entry, dict):
                continue
            item = dict(entry)
            title = _dec(item.get("title") or item.get("name") or "")
            headers = [_dec(h) for h in (item.get("headers") or []) if _dec(h)]
            raw_rows = item.get("rows")
            rows: List[List[str]] = []
            if isinstance(raw_rows, list) and raw_rows:
                for r in raw_rows:
                    if isinstance(r, (list, tuple)):
                        cleaned = [_dec(c) for c in r if _dec(c)]
                        if cleaned:
                            rows.append(cleaned)
                    elif isinstance(r, str) and _dec(r):
                        rows.append([_dec(r)])
            else:
                # Synthesize compact rows from legacy flat 'texts' list
                raw_txts = [_dec(t) for t in (item.get("texts") or []) if _dec(t)]
                body = [t for t in raw_txts if t != title]
                if not title and raw_txts:
                    title = raw_txts[0]
                    body = raw_txts[1:]
                # Pair numbered items / label-value pairs cleanly
                idx = 0
                while idx < len(body) and len(rows) < 10:
                    cur = body[idx]
                    if re.fullmatch(r"\d{1,2}\.?", cur) and idx + 1 < len(body):
                        lbl = f"{cur.rstrip('.')}. {body[idx + 1]}"
                        if idx + 2 < len(body) and not re.fullmatch(r"\d{1,2}\.?", body[idx + 2]):
                            rows.append([lbl, body[idx + 2]])
                            idx += 3
                        else:
                            rows.append([lbl])
                            idx += 2
                    elif idx + 1 < len(body) and not re.fullmatch(r"\d{1,2}\.?", body[idx + 1]):
                        rows.append([cur, body[idx + 1]])
                        idx += 2
                    else:
                        rows.append([cur])
                        idx += 1
            if rows or headers:
                item["title"] = title or "SPECIFICATION TABLE"
                item["headers"] = headers
                item["rows"] = rows
                out.append(item)
            elif title:
                # Preserve lightweight metadata-only spec_table stubs cleanly
                out.append(item)
        return out

    @classmethod
    def _decode_drawing_row(cls, d_row: sqlite3.Row) -> Dict[str, Any]:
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
        try:
            st_raw = d_meta.get("spec_tables_json") or ""
            parsed_st = json.loads(st_raw) if st_raw.strip() else []
        except Exception:
            parsed_st = []
        if not parsed_st and isinstance(d_meta.get("view_topology"), dict):
            parsed_st = d_meta["view_topology"].get("spec_tables") or []
        d_meta["spec_tables"] = cls._normalize_spec_tables(parsed_st)
        if isinstance(d_meta.get("view_topology"), dict) and d_meta["spec_tables"]:
            d_meta["view_topology"]["spec_tables"] = d_meta["spec_tables"]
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
            where = "drawing_file = ? AND drawing_domain IN ('CORE_MECHANICAL', 'ASSEMBLY_MODULE')"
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
            item["dim_orientation"] = str(item.get("dim_orientation") or "")
            item["decimal_places"] = int(item.get("decimal_places") if item.get("decimal_places") is not None else 2)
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
        allow_domains: Optional[List[str]] = None,
        dedup_by_part_code: bool = True,
    ) -> List[Dict[str, Any]]:
        """Find the most similar historical 2D company drawings using V5 domain-aware
        de-saturated geometric retrieval.

        Compares:
        1. Domain routing (`CORE_MECHANICAL` for single 3D parts; `ASSEMBLY_MODULE` +
           `CORE_MECHANICAL` for multi-solid/assembly queries; explicit `allow_domains` override).
        2. Fine-grained 10-family compatibility matrix with strong cross-family penalties.
        3. Continuous 3-axis envelope `(d_max, d_mid, d_min)` proximity.
        4. Bidirectional exact-L1 multi-diameter proximity + Jaccard overlap (0.1mm sensitive).
        5. Bidirectional exact-L1 linear span proximity.
        6. Pattern / blade / fin count & structural richness (`dim_count` + `view_topology`).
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
        is_rot_3d = bool(anchors.get("is_rotationally_symmetric"))

        fam_3d_raw = str(anchors.get("part_family_3d") or "").strip().upper()
        subfam_3d_raw = str(anchors.get("part_subfamily_3d") or "").strip().upper()
        fam_3d = subfam_3d_raw if subfam_3d_raw in _FAMILY_COMPAT_MATRIX else fam_3d_raw

        # Collect 3D pattern / blade / fin counts if supplied by 3D extractor
        model_pattern_counts: List[int] = []
        for k_cnt in ("blade_count", "fin_count"):
            raw_v = anchors.get(k_cnt)
            if raw_v is not None:
                try:
                    iv = int(raw_v)
                    if 2 <= iv <= 200:
                        model_pattern_counts.append(iv)
                except Exception:
                    pass
        for k_lst in ("hole_pattern_counts", "pattern_counts"):
            for raw_v in (anchors.get(k_lst) or []):
                try:
                    iv = int(raw_v)
                    if 2 <= iv <= 200:
                        model_pattern_counts.append(iv)
                except Exception:
                    pass
        model_pattern_counts = sorted(set(model_pattern_counts))

        model_diams = sorted({
            round(float(v), 3)
            for v in (anchors.get("diameters_mm") or [])
            if float(v) >= 1.0
        })
        if target_len >= 5.0 and is_rot_3d and all(abs(d - target_len) > 1.0 for d in model_diams):
            model_diams.append(round(target_len, 3))
        elif target_len >= 5.0 and fam_3d in ("IMPELLER_BLADE", "BLADE_IMPELLER") and all(abs(d - target_len) > 1.0 for d in model_diams):
            model_diams.append(round(target_len, 3))
        if target_od >= 1.0 and all(abs(d - target_od) > 0.5 for d in model_diams):
            model_diams.append(round(target_od, 3))
        if target_id >= 1.0 and all(abs(d - target_id) > 0.5 for d in model_diams):
            model_diams.append(round(target_id, 3))
        model_diams = sorted(set(model_diams))

        model_linears = sorted({
            round(float(v), 3)
            for v in (anchors.get("linears_mm") or [])
            if float(v) >= 0.4
        })
        for lv in (target_h, target_wid, target_len):
            if lv >= 0.4 and all(abs(x - lv) > 0.5 for x in model_linears):
                model_linears.append(round(lv, 3))
        model_linears = sorted(set(model_linears))

        # Collect 3D bend/fillet radii and bend angles (critical for HEATPIPE_TUBE / bent parts)
        raw_radii: List[float] = []
        for rk in ("radii_mm", "bend_radii_mm", "fillet_radii_mm", "radii"):
            for rv in (anchors.get(rk) or []):
                try:
                    fv = float(rv)
                    if fv >= 0.5:
                        raw_radii.append(round(fv, 3))
                except Exception:
                    pass
        model_radii = sorted(set(raw_radii))

        raw_angles: List[float] = []
        for ak in ("angles_deg", "bend_angles_deg", "angles"):
            for av in (anchors.get(ak) or []):
                try:
                    fv = float(av)
                    if 1.0 <= fv <= 179.9:
                        raw_angles.append(round(fv, 2))
                except Exception:
                    pass
        model_angles = sorted(set(raw_angles))

        # Build sorted 3-axis 3D envelope (d_max, d_mid, d_min)
        eff_wid = target_wid if target_wid > 0.5 else (target_od if (is_rot_3d and target_od > 0.5) else target_len)
        raw_axes = [v for v in (target_len, eff_wid, target_h) if v > 0.1]
        raw_axes.sort(reverse=True)
        env_3d_max = raw_axes[0] if len(raw_axes) >= 1 else max(target_od, max(model_diams) if model_diams else 0.0)
        env_3d_mid = raw_axes[1] if len(raw_axes) >= 2 else 0.0
        env_3d_min = raw_axes[2] if len(raw_axes) >= 3 else target_h
        model_overall_env = max(env_3d_max, target_len, target_od, max(model_diams) if model_diams else 0.0)

        # Domain-Aware Routing (NEVER treat multi-solid single parts like FIN_STACK/COVER/CASING/BLADE as ASSEMBLY!)
        _explicit_single_part_fams = {
            "FIN_STACK", "IMPELLER_BLADE", "BLADE_IMPELLER", "HEATPIPE_TUBE", "HEATPIPE",
            "SHAFT", "CASING_RING", "PLATE_HOUSING_BRACKET", "HOUSING_BLOWER",
            "COVER_SHELL", "COVER", "CASING", "BRACKET", "COLDPLATE_PLATE", "COLDPLATE",
        }
        is_explicit_single_part = (
            fam_3d_raw in _explicit_single_part_fams or subfam_3d_raw in _explicit_single_part_fams
        )
        is_assembly_query = bool(
            fam_3d_raw == "ASSEMBLY_MODULE"
            or subfam_3d_raw == "ASSEMBLY_MODULE"
            or anchors.get("is_assembly_3d")
            or (not is_explicit_single_part and int(anchors.get("solid_count") or 1) > 1)
            or any(str(f).strip().upper() in ("ASSEMBLY", "ASSEMBLY_MODULE", "MODULE") for f in (part_families or []))
        )
        if allow_domains:
            domains_to_query = sorted({str(d).strip().upper() for d in allow_domains if str(d).strip()})
        elif is_assembly_query:
            domains_to_query = ["ASSEMBLY_MODULE", "CORE_MECHANICAL"]
        else:
            domains_to_query = ["CORE_MECHANICAL"]

        expanded_fam_set = _expand_family_filter(part_families)

        explicit_non_3d = bool(
            allow_domains
            and any(d not in ("CORE_MECHANICAL", "ASSEMBLY_MODULE") for d in domains_to_query)
        )
        corpus_entries = self._get_sim_corpus(domains_to_query, explicit_non_3d)

        scored: List[Dict[str, Any]] = []
        is_heatpipe_q = fam_3d in ("HEATPIPE_TUBE", "HEATPIPE")

        for ent in corpus_entries:
            df = ent["drawing_file"]
            dcases = ent["dcases"]
            fam = ent["part_family"]
            dwg_domain = ent["drawing_domain"]
            title_raw_s = ent["title_raw"]
            notes_ex = ent["notes_excerpt"]

            # Family filter check (supports canonical alias expansion)
            if expanded_fam_set and fam not in expanded_fam_set:
                continue

            # Strictly separate cylindrical motor cups (馬達外殼/鐵殼) from flat/box housings (底座/上蓋)
            if fam_3d in ("PLATE_HOUSING_BRACKET", "HOUSING_BLOWER", "COVER_SHELL", "COLDPLATE_PLATE") and not is_rot_3d and ent["is_motor_cup_dwg"]:
                continue

            # 1. Fine-grained family compatibility in [0.05, 1.00]
            fam_compat = _family_compatibility(fam_3d, fam, expanded_fam_set)
            if not expanded_fam_set and fam_3d in _FAMILY_COMPAT_MATRIX and fam_compat < 0.08:
                continue
            if is_assembly_query and dwg_domain == "ASSEMBLY_MODULE":
                fam_compat = 1.00 if fam == "ASSEMBLY" else max(fam_compat, 0.90)

            dwg_diams = ent["dwg_diams"]
            dwg_linears = ent["dwg_linears"]
            dwg_radii = ent["dwg_radii"]
            dwg_angles = ent["dwg_angles"]
            dwg_max_lin = ent["dwg_max_lin"]
            dwg_max_d = ent["dwg_max_d"]
            vt_views_spans = ent["vt_views_spans"]
            vt_env_3 = ent["vt_env_3"]
            vt_view_cnt = ent["vt_view_cnt"]
            vt_has_sec = ent["vt_has_sec"]
            vt_has_spec = ent["vt_has_spec"]

            # 2. Continuous 3-Axis Envelope (d_max, d_mid, d_min) Proximity — ZERO plateau!
            # Fuse 1:1 orthographic view_topology_json with dimension extents for ALL families!
            if vt_env_3 is not None:
                vt_dmax, vt_dmid, vt_dmin = vt_env_3
                dwg_overall_env = max(dwg_max_lin, dwg_max_d, vt_dmax)
                dwg_all_spans = sorted(set(dwg_linears + dwg_diams + [round(v, 2) for v in vt_views_spans]))
            elif is_heatpipe_q and vt_views_spans:
                dwg_overall_env = max(dwg_max_lin, dwg_max_d, max(vt_views_spans))
                dwg_all_spans = sorted(set(dwg_linears + dwg_diams + [round(v, 2) for v in vt_views_spans]))
            else:
                dwg_overall_env = max(dwg_max_lin, dwg_max_d)
                dwg_all_spans = sorted(set(dwg_linears + dwg_diams))

            env_weighted_sum = 0.0
            env_weight_tot = 0.0
            if vt_env_3 is not None and env_3d_max > 0.5:
                vt_dmax, vt_dmid, vt_dmin = vt_env_3
                rel_vt_max = abs(vt_dmax - env_3d_max) / max(1.0, env_3d_max)
                k_vt_max = math.exp(-rel_vt_max / 0.075)
                env_weighted_sum += 0.42 * k_vt_max
                env_weight_tot += 0.42
                if env_3d_mid > 0.5:
                    best_mid_vt = min(abs(vt_dmid - env_3d_mid), min(abs(v - env_3d_mid) for v in vt_views_spans))
                    rel_vt_mid = best_mid_vt / max(1.0, env_3d_mid)
                    k_vt_mid = math.exp(-rel_vt_mid / 0.075)
                    env_weighted_sum += 0.30 * k_vt_mid
                    env_weight_tot += 0.30
                if env_3d_min > 0.15:
                    best_min_vt = min(abs(vt_dmin - env_3d_min), min(abs(v - env_3d_min) for v in vt_views_spans))
                    h_pool_vt = ent["h_role_cands"] or dwg_linears
                    if h_pool_vt:
                        best_min_dim = min(abs(v - env_3d_min) for v in h_pool_vt)
                        best_min_eff = min(best_min_vt, best_min_dim * 1.15)
                    else:
                        best_min_eff = best_min_vt
                    rel_vt_min = best_min_eff / max(0.5, env_3d_min)
                    k_vt_min = math.exp(-rel_vt_min / 0.11)
                    env_weighted_sum += 0.28 * k_vt_min
                    env_weight_tot += 0.28
            else:
                if env_3d_max > 0.5 and dwg_overall_env > 0.4:
                    rel_max = abs(dwg_overall_env - env_3d_max) / max(1.0, env_3d_max)
                    k_max = math.exp(-rel_max / 0.12)
                    env_weighted_sum += 0.48 * k_max
                    env_weight_tot += 0.48
                if env_3d_mid > 1.0 and dwg_all_spans:
                    best_mid_err = min(abs(v - env_3d_mid) for v in dwg_all_spans)
                    rel_mid = best_mid_err / max(1.0, env_3d_mid)
                    k_mid = math.exp(-rel_mid / 0.12)
                    env_weighted_sum += 0.28 * k_mid
                    env_weight_tot += 0.28
                if env_3d_min > 0.15 and dwg_linears:
                    h_pool = ent["h_role_cands"] if ent["h_role_cands"] else dwg_linears
                    best_min_err = min(abs(v - env_3d_min) for v in h_pool)
                    rel_min = best_min_err / max(0.5, env_3d_min)
                    k_min = math.exp(-rel_min / 0.16)
                    env_weighted_sum += 0.24 * k_min
                    env_weight_tot += 0.24
            s_envelope = (env_weighted_sum / env_weight_tot) if env_weight_tot > 0.0 else 0.40

            # 3. Bidirectional Exact-L1 Multi-Diameter Proximity + Jaccard (0.1mm sensitive!)
            matched_diams: List[float] = []
            has_diam_signal = bool(dwg_diams and model_diams)
            s_diam = 0.0
            if has_diam_signal:
                max_dd = dwg_diams[-1] or 1.0
                fwd_num = 0.0
                fwd_den = 0.0
                for dd in dwg_diams:
                    best_err = _nearest_dist_sorted(model_diams, dd)
                    w_d = 0.40 + 0.60 * (dd / max_dd)
                    scale_d = max(0.30, 0.022 * dd)
                    k_d = math.exp(-best_err / scale_d)
                    fwd_num += w_d * k_d
                    fwd_den += w_d
                    if best_err <= max(0.35, dd * 0.025):
                        matched_diams.append(dd)
                fwd_d = fwd_num / max(1e-6, fwd_den)

                max_md = model_diams[-1] or 1.0
                rev_num = 0.0
                rev_den = 0.0
                rev_hits = 0
                for md in model_diams:
                    best_err = _nearest_dist_sorted(dwg_diams, md)
                    w_m = 0.40 + 0.60 * (md / max_md)
                    scale_m = max(0.35, 0.025 * md)
                    rev_num += w_m * math.exp(-best_err / scale_m)
                    rev_den += w_m
                    if best_err <= max(0.35, md * 0.025):
                        rev_hits += 1
                rev_d = rev_num / max(1e-6, rev_den)

                union_d = max(1, len(dwg_diams) + len(model_diams) - min(len(matched_diams), rev_hits))
                jacc_d = min(len(matched_diams), rev_hits) / union_d
                s_diam = 0.56 * fwd_d + 0.26 * rev_d + 0.18 * jacc_d
            elif not model_diams and not dwg_diams:
                s_diam = 0.0
            else:
                s_diam = 0.12

            # 4. Bidirectional Exact-L1 Multi-Linear Proximity (zero plateau, O(M log K)!)
            has_lin_signal = bool(dwg_linears and model_linears)
            s_linear = 0.0
            if has_lin_signal:
                max_dl = dwg_linears[-1] or 1.0
                l_fwd_num = 0.0
                l_fwd_den = 0.0
                for dl in dwg_linears:
                    best_err = _nearest_dist_sorted(model_linears, dl)
                    w_l = 0.40 + 0.60 * (dl / max_dl)
                    scale_l = max(0.35, 0.030 * dl)
                    l_fwd_num += w_l * math.exp(-best_err / scale_l)
                    l_fwd_den += w_l
                lin_fwd = l_fwd_num / max(1e-6, l_fwd_den)

                max_ml = model_linears[-1] or 1.0
                l_rev_num = 0.0
                l_rev_den = 0.0
                for ml in model_linears:
                    best_err = _nearest_dist_sorted(dwg_linears, ml)
                    w_ml = 0.40 + 0.60 * (ml / max_ml)
                    scale_ml = max(0.40, 0.035 * ml)
                    l_rev_num += w_ml * math.exp(-best_err / scale_ml)
                    l_rev_den += w_ml
                lin_rev = l_rev_num / max(1e-6, l_rev_den)
                s_linear = 0.68 * lin_fwd + 0.32 * lin_rev
            elif not model_linears and not dwg_linears:
                s_linear = 0.0
            else:
                s_linear = 0.12

            # 4B. Bidirectional Exact-L1 Bend/Fillet Radius & Bend Angle Proximity
            has_rad_signal = bool(dwg_radii and model_radii)
            s_radius = 0.0
            if has_rad_signal:
                r_fwd = sum(
                    math.exp(-_nearest_dist_sorted(model_radii, dr_v) / max(0.35, 0.030 * dr_v))
                    for dr_v in dwg_radii
                ) / len(dwg_radii)
                r_rev = sum(
                    math.exp(-_nearest_dist_sorted(dwg_radii, mr_v) / max(0.35, 0.030 * mr_v))
                    for mr_v in model_radii
                ) / len(model_radii)
                s_radius = 0.58 * r_fwd + 0.42 * r_rev
            elif model_radii and not dwg_radii:
                s_radius = 0.15

            has_ang_signal = bool(dwg_angles and model_angles)
            s_angle = 0.0
            if has_ang_signal:
                a_fwd = sum(
                    math.exp(-_nearest_dist_sorted(model_angles, da_v) / max(0.80, 0.020 * da_v))
                    for da_v in dwg_angles
                ) / len(dwg_angles)
                a_rev = sum(
                    math.exp(-_nearest_dist_sorted(dwg_angles, ma_v) / max(0.80, 0.020 * ma_v))
                    for ma_v in model_angles
                ) / len(model_angles)
                s_angle = 0.58 * a_fwd + 0.42 * a_rev
            elif model_angles and not dwg_angles:
                s_angle = 0.15

            # 5. Pattern / Blade / Fin Count Proximity
            db_counts = ent["db_counts"]
            has_pat_signal = bool(model_pattern_counts and db_counts)
            s_pattern = 0.0
            if has_pat_signal:
                p_scores = [
                    math.exp(-min(abs(mc - dc) for dc in db_counts) / max(2.0, 0.15 * mc))
                    for mc in model_pattern_counts
                ]
                s_pattern = sum(p_scores) / len(p_scores)

            # 6. Structural Richness & View Topology Compatibility
            dim_rich = 1.0 - math.exp(-len(dcases) / 14.0)
            topo_bonus = 0.0
            if vt_view_cnt >= 2:
                topo_bonus += 0.14
            if vt_has_sec and (is_rot_3d or fam_3d in ("IMPELLER_BLADE", "HOUSING_BLOWER", "CASING_RING", "COLDPLATE_PLATE")):
                topo_bonus += 0.08
            if vt_has_spec:
                topo_bonus += 0.05
            s_richness = min(1.0, 0.75 * dim_rich + topo_bonus)

            # Normalized Convex Combination (strictly <= 1.0 -> eliminates flat 0.990 saturation!)
            w_fam = 0.15
            w_env = 0.35 if vt_env_3 is not None else 0.25
            # Flattened heatpipes lack full 360° 3D cylinders, and top-level ASSEMBLY drawings typically
            # omit internal screw-hole Ø callouts even though the 3D assembly has dozens of fasteners!
            ignore_raw_pipe_od = bool(is_heatpipe_q and not model_diams and len(dwg_diams) <= 2)
            ignore_assy_no_diam = bool(is_assembly_query and not dwg_diams)
            w_diam = 0.0 if (ignore_raw_pipe_od or ignore_assy_no_diam) else (
                (0.14 if is_assembly_query else 0.25) if (dwg_diams or model_diams) else 0.0
            )
            w_lin = (0.34 if is_heatpipe_q else (0.30 if is_assembly_query else 0.22)) if (dwg_linears or model_linears) else 0.0
            w_rad = (0.18 if is_heatpipe_q else (0.0 if is_assembly_query else 0.07)) if (has_rad_signal or (is_heatpipe_q and model_radii)) else 0.0
            w_ang = (0.16 if is_heatpipe_q else (0.0 if is_assembly_query else 0.05)) if (has_ang_signal or (is_heatpipe_q and model_angles)) else 0.0
            w_pat = 0.06 if has_pat_signal else 0.0
            w_rich = 0.04
            w_sum = max(1e-6, w_fam + w_env + w_diam + w_lin + w_rad + w_ang + w_pat + w_rich)

            score = (
                w_fam * fam_compat
                + w_env * s_envelope
                + w_diam * s_diam
                + w_lin * s_linear
                + w_rad * s_radius
                + w_ang * s_angle
                + w_pat * s_pattern
                + w_rich * s_richness
            ) / w_sum

            # Strong cross-family multiplicative gate so unrelated families never hijack Top-1
            if fam_compat < 0.70:
                fam_gate = 0.20 if fam_compat < 0.15 else (0.25 + 0.75 * fam_compat)
                score *= fam_gate

            # Universal Smooth Envelope Scale Gate (monotonic decay >1.15x, floored at 0.20)
            if dwg_overall_env >= 0.4 and model_overall_env >= 2.0:
                env_ratio = max(dwg_overall_env, model_overall_env) / min(dwg_overall_env, model_overall_env)
                if env_ratio > 1.15:
                    if env_ratio <= 1.35:
                        scale_gate = (1.15 / env_ratio) ** 0.75
                    else:
                        at_135 = (1.15 / 1.35) ** 0.75
                        scale_gate = max(0.20, at_135 * ((1.35 / env_ratio) ** 1.45))
                    score *= scale_gate

            # Guard ultra-sparse 1-2 dim drawings from outranking well-dimensioned parts
            if (len(dwg_diams) + len(dwg_linears)) < 3:
                score *= 0.40

            # Universal Process / Structural Subtype Compatibility Gate (bounded residual boosts!)
            dwg_proc = ent["material_process"]
            if fam_3d in ("PLATE_HOUSING_BRACKET", "HOUSING_BLOWER", "COVER_SHELL", "COLDPLATE_PLATE"):
                if is_thin_sheet_3d:
                    if dwg_proc == "SHEET_METAL":
                        score += 0.06 * (1.0 - score)
                    elif dwg_proc == "PLASTIC_INJECTION" and target_h <= 2.6:
                        score *= 0.76 if len(dcases) >= 38 else 0.84
                    if 0.15 < target_h <= 2.5 and (target_len <= 0.0 or (target_h / max(target_len, 1e-6)) <= 0.045):
                        deep_h_thresh = max(6.0, target_h * 2.5)
                        excess_overall_h_thresh = max(4.0, target_h * 2.5)
                        cavity_upper_bound = max(35.0, 0.45 * dwg_overall_env) if dwg_overall_env > 10.0 else 35.0
                        overall_h_vals = ent["overall_h_vals"]
                        step_h_vals = (
                            [v for v in ent["step_h_vals_raw"] if v <= cavity_upper_bound]
                            if dwg_proc != "SHEET_METAL"
                            else []
                        )
                        thin_wall_vals = ent["thin_wall_vals"]
                        has_matching_thin_h = any(
                            abs(v - target_h) <= max(0.25, 0.35 * target_h)
                            for v in thin_wall_vals
                        )
                        has_deep_cavity_h = any(v >= deep_h_thresh for v in (overall_h_vals + step_h_vals))
                        has_excess_overall_h = any(v >= excess_overall_h_thresh for v in overall_h_vals)
                        if has_deep_cavity_h and not has_matching_thin_h:
                            score *= 0.76
                        elif has_excess_overall_h and not has_matching_thin_h:
                            score *= 0.88
                        elif has_matching_thin_h and not has_deep_cavity_h:
                            score += 0.05 * (1.0 - score)
                elif is_axial_frame_3d:
                    has_big_duct = (dwg_max_d >= 0.72 * target_len) if target_len > 0 else False
                    has_thick_h = any(12.0 <= dl <= target_h * 1.35 for dl in dwg_linears) if target_h > 0 else False
                    if fam == "CASING" and has_big_duct and has_thick_h:
                        score += 0.24 * (1.0 - score)
                    elif fam == "CASING" and (has_big_duct or has_thick_h):
                        score += 0.10 * (1.0 - score)
                    else:
                        score *= 0.65
                else:
                    if dwg_proc == "PLASTIC_INJECTION":
                        score += 0.06 * (1.0 - score)
                    elif dwg_proc == "SHEET_METAL" and target_h >= 7.0:
                        score *= 0.84

                if fam_3d == "PLATE_HOUSING_BRACKET":
                    if is_open_inlet_cover_3d:
                        if fam == "COVER":
                            score += 0.08 * (1.0 - score)
                        else:
                            score *= 0.80
                    elif not is_axial_frame_3d:
                        if fam in ("CASING", "BRACKET", "PLATE"):
                            score += 0.06 * (1.0 - score)
                        elif fam == "COVER":
                            score *= 0.78

                if len(dcases) < 12:
                    score *= 0.94

            # Smooth high-resolution final similarity in [0.0000, 0.9899] (zero 0.990 saturation ties!)
            sim_val = round(max(0.0, min(0.9899, score * 0.9899)), 4)

            cpk_cnt = ent["cpk_cnt"]
            v3d_cnt = ent["v3d_cnt"]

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
                    "drawing_domain": dwg_domain,
                    "title_raw": title_raw_s,
                    "part_family": fam,
                    "customer_id": None,
                    "customer_name": f"力致原圖庫 ({title_raw_s or fam})",
                    "material_process": dwg_proc,
                    "material_raw": ent["material_raw"],
                    "drawn_by": ent["drawn_by"],
                    "render_id": "",
                    "matched_diameters_count": len(matched_diams),
                    "total_diameters_count": len(dwg_diams),
                    "similarity": sim_val,
                    "_raw_score": round(score, 6),
                    "_rich_tie": (
                        1 if vt_has_spec else 0,
                        ent["explicit_tol_cnt"],
                        len(dcases),
                    ),
                    "cpk_count": cpk_cnt,
                    "verified_3d_count": v3d_cnt,
                    "selections": key_dims,
                    "created_at": ent["extracted_at"],
                }
            )

        # Prefer released revisions (-R02 > -R01 > -R00 > -A05 > -A00) when geometric scores are tied!
        def _rev_priority(part_name: str) -> Tuple[int, int]:
            m_r = re.search(r"[-_]([RA])(\d{1,3})(?:[-_]S\d+)?$", str(part_name or "").upper())
            if not m_r:
                return (1, 0)
            is_rel = 2 if m_r.group(1) == "R" else 0
            return (is_rel, int(m_r.group(2)))

        scored.sort(
            key=lambda x: (
                -round(x["_raw_score"], 4),
                -x["matched_diameters_count"],
                -x["verified_3d_count"],
                -_rev_priority(x["part_name"])[0],
                -_rev_priority(x["part_name"])[1],
                -x["_rich_tie"][0],
                -x["_rich_tie"][1],
                -x["_rich_tie"][2],
                x["part_name"],
            )
        )
        if dedup_by_part_code:
            # Keep at most 1 highest-scoring revision/sheet per canonical part code (strips ONLY
            # explicit revision `-R00/-A01` and sheet `_S1/_S2` suffixes, NEVER numeric part IDs like `_100`!).
            deduped: List[Dict[str, Any]] = []
            seen_codes: set[str] = set()
            for item in scored:
                raw_pn = str(item.get("part_name") or "").upper()
                s_c = re.sub(r"(?:[-_]S\d+)+$", "", raw_pn)
                s_c = re.sub(r"[-_][RA]\d{1,3}$", "", s_c)
                if s_c and s_c in seen_codes:
                    continue
                if s_c:
                    seen_codes.add(s_c)
                deduped.append(item)
                if len(deduped) >= limit:
                    break
            top_items = deduped
        else:
            top_items = scored[:limit]
        for item in top_items:
            item.pop("_raw_score", None)
            item.pop("_rich_tie", None)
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
