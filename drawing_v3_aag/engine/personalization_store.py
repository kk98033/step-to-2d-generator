"""Phase 4A: Isolated SQLite personalization store for V3 (never touches main DB).

Stores:
  - Engineer profile preferences (tolerance display format: LIMITS vs ISO_CLASS)
  - Customer / project scopes
  - Curated personal GOLD tolerance cases (with adoption count & recency)
  - Feature selection habit statistics (auto-precheck + preferred view/side)
  - Completed drawing structural snapshots (Clone-from-Similar-Drawing)
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence


VALID_REFERENCE_SOURCE_MODES = ("COMPANY_ONLY", "PERSONAL_ONLY", "BOTH")
VALID_TARGET_DBS = ("personal", "customer", "company")


def compute_canonical_part_key(
    part_name: str,
    part_family: str,
    *,
    model_id: str = "",
    part_id: str = "",
    structural_signature: dict[str, Any] | None = None,
) -> str:
    """Stable canonical key for Latest-Only Upsert (prevents infinite duplicate stacking per part)."""
    raw_name = str(part_id or part_name or "").strip()
    if raw_name in ("_full_assembly", "__full_assembly__") and model_id:
        raw_name = re.sub(r"_[0-9a-f]{8}_batch$", "", str(model_id), flags=re.IGNORECASE)
        raw_name = re.sub(r"_batch$", "", raw_name, flags=re.IGNORECASE)
    # Strip trailing instance suffixes (_1, _1_1) and revision suffixes (-R00, -A01)
    norm = re.sub(r"(_\d+)+$", "", raw_name.upper())
    norm = re.sub(r"[-_][RA]\d{2}$", "", norm)
    norm = re.sub(r"[^A-Z0-9]+", "_", norm).strip("_")
    fam = str(part_family or "GENERAL").strip().upper()
    if norm:
        return f"{fam}::{norm}"
    sig = structural_signature or {}
    bbox = sig.get("sorted_bbox_mm") or []
    bbox_tag = "_".join(str(int(round(float(v)))) for v in bbox[:3]) if len(bbox) == 3 else "NOBBOX"
    return f"{fam}::GEOM_{bbox_tag}"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _signature_similarity(sig_a: dict[str, Any], sig_b: dict[str, Any]) -> float:
    """Compute 0..1 structural similarity between two V3 structural signatures."""
    if not sig_a or not sig_b:
        return 0.0
    score = 0.0
    # 1. Part family match (0.30)
    if sig_a.get("part_family") == sig_b.get("part_family"):
        score += 0.30
    # 2. Sorted bounding box ratio similarity (0.30)
    ba = sig_a.get("sorted_bbox_mm") or []
    bb = sig_b.get("sorted_bbox_mm") or []
    if len(ba) == 3 and len(bb) == 3:
        ratios = []
        for x, y in zip(ba, bb):
            hi = max(abs(float(x)), abs(float(y)), 1e-3)
            ratios.append(1.0 - min(1.0, abs(float(x) - float(y)) / hi))
        score += 0.30 * (sum(ratios) / 3.0)
    # 3. Role histogram cosine similarity (0.25)
    ra = sig_a.get("role_histogram") or {}
    rb = sig_b.get("role_histogram") or {}
    keys = set(ra) | set(rb)
    if keys:
        dot = sum(float(ra.get(k, 0)) * float(rb.get(k, 0)) for k in keys)
        na = math.sqrt(sum(float(ra.get(k, 0)) ** 2 for k in keys))
        nb = math.sqrt(sum(float(rb.get(k, 0)) ** 2 for k in keys))
        if na > 0 and nb > 0:
            score += 0.25 * (dot / (na * nb))
    # 4. Diameter set overlap (0.15)
    da = sig_a.get("diameters_mm") or []
    db = sig_b.get("diameters_mm") or []
    if da and db:
        matched = 0
        for v in da:
            if any(abs(float(v) - float(w)) <= max(0.25, float(v) * 0.05) for w in db):
                matched += 1
        score += 0.15 * (matched / max(len(da), len(db)))
    elif not da and not db:
        score += 0.15
    return round(min(1.0, score), 4)


class V3PersonalizationStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS v3_profiles (
                    profile_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    tolerance_display_format TEXT NOT NULL DEFAULT 'LIMITS',
                    default_material_process TEXT NOT NULL DEFAULT 'UNSPECIFIED',
                    default_customer_id TEXT,
                    reference_source_mode TEXT NOT NULL DEFAULT 'COMPANY_ONLY',
                    default_render_theme TEXT NOT NULL DEFAULT 'dark',
                    auto_load_render_history INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS v3_customers (
                    customer_id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    UNIQUE(profile_id, name)
                );
                CREATE TABLE IF NOT EXISTS v3_personal_cases (
                    case_id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL,
                    customer_id TEXT,
                    part_name TEXT NOT NULL,
                    part_family TEXT NOT NULL,
                    material_process TEXT NOT NULL,
                    fit_function TEXT NOT NULL,
                    measurement_role TEXT NOT NULL,
                    dim_type TEXT NOT NULL,
                    nominal_value REAL NOT NULL,
                    face_signature TEXT NOT NULL DEFAULT '',
                    tolerance_config_json TEXT NOT NULL,
                    source_drawing TEXT NOT NULL DEFAULT '',
                    render_id TEXT NOT NULL DEFAULT '',
                    canonical_part_key TEXT NOT NULL DEFAULT '',
                    snapshot_id TEXT NOT NULL DEFAULT '',
                    target_db TEXT NOT NULL DEFAULT 'personal',
                    is_active INTEGER NOT NULL DEFAULT 1,
                    adopted_count INTEGER NOT NULL DEFAULT 1,
                    last_used_at TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS v3_selection_habits (
                    profile_id TEXT NOT NULL,
                    part_family TEXT NOT NULL,
                    measurement_role TEXT NOT NULL,
                    selected_count INTEGER NOT NULL DEFAULT 0,
                    shown_count INTEGER NOT NULL DEFAULT 0,
                    total_instances_selected INTEGER NOT NULL DEFAULT 0,
                    preferred_view TEXT,
                    preferred_side TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (profile_id, part_family, measurement_role)
                );
                CREATE TABLE IF NOT EXISTS v3_customer_selection_habits (
                    profile_id TEXT NOT NULL,
                    customer_id TEXT NOT NULL,
                    part_family TEXT NOT NULL,
                    measurement_role TEXT NOT NULL,
                    selected_count INTEGER NOT NULL DEFAULT 0,
                    shown_count INTEGER NOT NULL DEFAULT 0,
                    total_instances_selected INTEGER NOT NULL DEFAULT 0,
                    preferred_view TEXT,
                    preferred_side TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (profile_id, customer_id, part_family, measurement_role)
                );
                CREATE TABLE IF NOT EXISTS v3_drawing_snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL,
                    customer_id TEXT,
                    part_name TEXT NOT NULL,
                    part_family TEXT NOT NULL,
                    material_process TEXT NOT NULL,
                    render_id TEXT NOT NULL DEFAULT '',
                    model_id TEXT NOT NULL DEFAULT '',
                    part_id TEXT NOT NULL DEFAULT '',
                    canonical_part_key TEXT NOT NULL DEFAULT '',
                    target_db TEXT NOT NULL DEFAULT 'personal',
                    is_active INTEGER NOT NULL DEFAULT 1,
                    structural_signature_json TEXT NOT NULL,
                    selections_json TEXT NOT NULL,
                    snapshot_meta_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS v3_render_history (
                    history_id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL,
                    model_id TEXT NOT NULL,
                    part_id TEXT NOT NULL,
                    part_name TEXT NOT NULL,
                    render_id TEXT NOT NULL,
                    render_cache_key TEXT NOT NULL DEFAULT '',
                    engine_version TEXT NOT NULL DEFAULT '5.5.0',
                    render_theme TEXT NOT NULL DEFAULT 'dark',
                    paper_scale_label TEXT NOT NULL DEFAULT '',
                    dimension_count INTEGER NOT NULL DEFAULT 0,
                    gates_passed_count INTEGER NOT NULL DEFAULT 0,
                    gates_total INTEGER NOT NULL DEFAULT 14,
                    material_process TEXT NOT NULL DEFAULT 'UNSPECIFIED',
                    reference_drawing_file TEXT NOT NULL DEFAULT '',
                    output_dir_rel TEXT NOT NULL DEFAULT '',
                    result_json TEXT NOT NULL,
                    request_payload_json TEXT NOT NULL,
                    saved_to_ref_db TEXT NOT NULL DEFAULT '',
                    saved_snapshot_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_v3_rh_lookup
                    ON v3_render_history (profile_id, model_id, part_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_v3_rh_cache
                    ON v3_render_history (profile_id, model_id, part_id, render_cache_key);
                CREATE TABLE IF NOT EXISTS v3_meta (
                    meta_key TEXT PRIMARY KEY,
                    meta_val INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS v3_demonstration_rules (
                    rule_id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL,
                    customer_id TEXT,
                    part_family TEXT NOT NULL,
                    source_part_name TEXT NOT NULL,
                    measurement_role TEXT NOT NULL,
                    dim_type TEXT NOT NULL,
                    face_signatures_json TEXT NOT NULL,
                    preferred_view TEXT,
                    preferred_side TEXT,
                    fit_function TEXT NOT NULL DEFAULT 'AUTO',
                    tolerance_config_json TEXT,
                    used_count INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            # Safe migrations for existing v3_personal.db
            p_cols = {row["name"] for row in conn.execute("PRAGMA table_info(v3_profiles)").fetchall()}
            if "reference_source_mode" not in p_cols:
                conn.execute("ALTER TABLE v3_profiles ADD COLUMN reference_source_mode TEXT NOT NULL DEFAULT 'COMPANY_ONLY'")
            if "default_render_theme" not in p_cols:
                conn.execute("ALTER TABLE v3_profiles ADD COLUMN default_render_theme TEXT NOT NULL DEFAULT 'dark'")
            if "auto_load_render_history" not in p_cols:
                conn.execute("ALTER TABLE v3_profiles ADD COLUMN auto_load_render_history INTEGER NOT NULL DEFAULT 1")
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(v3_personal_cases)").fetchall()}
            if "render_id" not in cols:
                conn.execute("ALTER TABLE v3_personal_cases ADD COLUMN render_id TEXT NOT NULL DEFAULT ''")
            if "canonical_part_key" not in cols:
                conn.execute("ALTER TABLE v3_personal_cases ADD COLUMN canonical_part_key TEXT NOT NULL DEFAULT ''")
            if "snapshot_id" not in cols:
                conn.execute("ALTER TABLE v3_personal_cases ADD COLUMN snapshot_id TEXT NOT NULL DEFAULT ''")
            if "target_db" not in cols:
                conn.execute("ALTER TABLE v3_personal_cases ADD COLUMN target_db TEXT NOT NULL DEFAULT 'personal'")
            if "is_active" not in cols:
                conn.execute("ALTER TABLE v3_personal_cases ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1")
            h_cols = {row["name"] for row in conn.execute("PRAGMA table_info(v3_selection_habits)").fetchall()}
            if "total_instances_selected" not in h_cols:
                conn.execute(
                    "ALTER TABLE v3_selection_habits ADD COLUMN total_instances_selected INTEGER NOT NULL DEFAULT 0"
                )
            s_cols = {row["name"] for row in conn.execute("PRAGMA table_info(v3_drawing_snapshots)").fetchall()}
            if "render_id" not in s_cols:
                conn.execute(
                    "ALTER TABLE v3_drawing_snapshots ADD COLUMN render_id TEXT NOT NULL DEFAULT ''"
                )
            if "model_id" not in s_cols:
                conn.execute("ALTER TABLE v3_drawing_snapshots ADD COLUMN model_id TEXT NOT NULL DEFAULT ''")
            if "part_id" not in s_cols:
                conn.execute("ALTER TABLE v3_drawing_snapshots ADD COLUMN part_id TEXT NOT NULL DEFAULT ''")
            if "canonical_part_key" not in s_cols:
                conn.execute("ALTER TABLE v3_drawing_snapshots ADD COLUMN canonical_part_key TEXT NOT NULL DEFAULT ''")
            if "target_db" not in s_cols:
                conn.execute("ALTER TABLE v3_drawing_snapshots ADD COLUMN target_db TEXT NOT NULL DEFAULT 'personal'")
            if "is_active" not in s_cols:
                conn.execute("ALTER TABLE v3_drawing_snapshots ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1")
            if "snapshot_meta_json" not in s_cols:
                conn.execute("ALTER TABLE v3_drawing_snapshots ADD COLUMN snapshot_meta_json TEXT NOT NULL DEFAULT '{}'")
            # Ensure default engineer profile exists
            conn.execute(
                """
                INSERT OR IGNORE INTO v3_profiles (profile_id, display_name, tolerance_display_format, default_material_process, updated_at)
                VALUES ('default_engineer', '預設工程師', 'LIMITS', 'UNSPECIFIED', ?)
                """,
                (_utc_now(),),
            )

    def _bump_ref_state_version(
        self,
        conn: sqlite3.Connection,
        profile_id: str | None = None,
        *,
        include_global: bool = False,
    ) -> None:
        """Increment monotonic reference-state version (NEVER called by v3_render_history writes)."""
        keys: list[str] = []
        if profile_id:
            keys.append(f"ref_ver:{profile_id}")
        if include_global or not profile_id:
            keys.append("ref_ver:__global__")
        for k in keys:
            conn.execute(
                """
                INSERT INTO v3_meta (meta_key, meta_val) VALUES (?, 1)
                ON CONFLICT(meta_key) DO UPDATE SET meta_val = meta_val + 1
                """,
                (k,),
            )

    def get_ref_state_version(self, profile_id: str = "default_engineer") -> tuple[int, int]:
        """Return (profile_ref_ver, global_ref_ver) for exact analysis cache invalidation."""
        pk = f"ref_ver:{profile_id}"
        gk = "ref_ver:__global__"
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT meta_key, meta_val FROM v3_meta WHERE meta_key IN (?, ?)",
                (pk, gk),
            ).fetchall()
        vals = {str(r["meta_key"]): int(r["meta_val"]) for r in rows}
        return (vals.get(pk, 0), vals.get(gk, 0))

    def has_demonstration_rules(
        self,
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
    ) -> bool:
        with self._connect() as conn:
            if customer_id:
                row = conn.execute(
                    """
                    SELECT 1 FROM v3_demonstration_rules
                    WHERE profile_id = ? AND (customer_id = ? OR customer_id IS NULL OR customer_id = '')
                    LIMIT 1
                    """,
                    (profile_id, customer_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT 1 FROM v3_demonstration_rules WHERE profile_id = ? LIMIT 1",
                    (profile_id,),
                ).fetchone()
        return row is not None

    # --- Profile & Preferences ---
    def get_profile(self, profile_id: str = "default_engineer") -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM v3_profiles WHERE profile_id = ?", (profile_id,)).fetchone()
            if not row:
                now = _utc_now()
                conn.execute(
                    """
                    INSERT INTO v3_profiles (
                        profile_id, display_name, tolerance_display_format, default_material_process,
                        reference_source_mode, default_render_theme, auto_load_render_history, updated_at
                    ) VALUES (?, ?, 'LIMITS', 'UNSPECIFIED', 'COMPANY_ONLY', 'dark', 1, ?)
                    """,
                    (profile_id, profile_id, now),
                )
                row = conn.execute("SELECT * FROM v3_profiles WHERE profile_id = ?", (profile_id,)).fetchone()
            out = dict(row)
            out["reference_source_mode"] = (
                out.get("reference_source_mode")
                if out.get("reference_source_mode") in VALID_REFERENCE_SOURCE_MODES
                else "COMPANY_ONLY"
            )
            out["default_render_theme"] = "light" if out.get("default_render_theme") == "light" else "dark"
            out["auto_load_render_history"] = bool(out.get("auto_load_render_history", 1))
            return out

    def update_profile(
        self,
        profile_id: str = "default_engineer",
        *,
        display_name: str | None = None,
        tolerance_display_format: str | None = None,
        default_material_process: str | None = None,
        default_customer_id: str | None = None,
        reference_source_mode: str | None = None,
        default_render_theme: str | None = None,
        auto_load_render_history: bool | None = None,
    ) -> dict[str, Any]:
        cur = self.get_profile(profile_id)
        fmt = tolerance_display_format if tolerance_display_format in ("LIMITS", "ISO_CLASS") else cur["tolerance_display_format"]
        mat = default_material_process or cur["default_material_process"]
        dname = display_name or cur["display_name"]
        cid = default_customer_id if default_customer_id is not None else cur["default_customer_id"]
        rmode_raw = str(reference_source_mode or "").strip().upper()
        rmode = rmode_raw if rmode_raw in VALID_REFERENCE_SOURCE_MODES else cur["reference_source_mode"]
        rtheme_raw = str(default_render_theme or "").strip().lower()
        rtheme = rtheme_raw if rtheme_raw in ("dark", "light") else cur["default_render_theme"]
        aload = int(bool(auto_load_render_history)) if auto_load_render_history is not None else int(bool(cur["auto_load_render_history"]))
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE v3_profiles
                SET display_name = ?, tolerance_display_format = ?, default_material_process = ?,
                    default_customer_id = ?, reference_source_mode = ?, default_render_theme = ?,
                    auto_load_render_history = ?, updated_at = ?
                WHERE profile_id = ?
                """,
                (dname, fmt, mat, cid, rmode, rtheme, aload, _utc_now(), profile_id),
            )
            self._bump_ref_state_version(conn, profile_id)
        return self.get_profile(profile_id)

    # --- Customers ---
    def list_customers(self, profile_id: str = "default_engineer") -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM v3_customers WHERE profile_id = ? ORDER BY name ASC",
                (profile_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def create_customer(self, name: str, profile_id: str = "default_engineer", notes: str = "") -> dict[str, Any]:
        clean = str(name or "").strip()
        if not clean:
            raise ValueError("客戶名稱不可空白")
        cid = f"cust_{uuid.uuid4().hex[:8]}"
        now = _utc_now()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM v3_customers WHERE profile_id = ? AND name = ?",
                (profile_id, clean),
            ).fetchone()
            if existing:
                return dict(existing)
            conn.execute(
                "INSERT INTO v3_customers (customer_id, profile_id, name, notes, created_at) VALUES (?, ?, ?, ?, ?)",
                (cid, profile_id, clean, notes, now),
            )
            self._bump_ref_state_version(conn, profile_id)
            row = conn.execute("SELECT * FROM v3_customers WHERE customer_id = ?", (cid,)).fetchone()
            return dict(row)

    def delete_customer(
        self,
        customer_id: str,
        profile_id: str = "default_engineer",
        *,
        delete_snapshots: bool = False,
    ) -> dict[str, int]:
        cid = str(customer_id or "").strip()
        if not cid:
            return {"deleted_customer": 0, "deleted_snapshots": 0}
        with self._connect() as conn:
            row = conn.execute(
                "SELECT customer_id FROM v3_customers WHERE customer_id = ? AND profile_id = ?",
                (cid, profile_id),
            ).fetchone()
            if not row:
                return {"deleted_customer": 0, "deleted_snapshots": 0}
            del_snaps = 0
            if delete_snapshots:
                del_snaps = int(
                    conn.execute(
                        "DELETE FROM v3_drawing_snapshots WHERE profile_id = ? AND customer_id = ? AND target_db = 'customer'",
                        (profile_id, cid),
                    ).rowcount
                    or 0
                )
            else:
                conn.execute(
                    "UPDATE v3_drawing_snapshots SET customer_id = NULL, target_db = 'personal' WHERE profile_id = ? AND customer_id = ? AND target_db = 'customer'",
                    (profile_id, cid),
                )
            conn.execute(
                "UPDATE v3_profiles SET default_customer_id = NULL WHERE profile_id = ? AND default_customer_id = ?",
                (profile_id, cid),
            )
            del_cust = int(
                conn.execute(
                    "DELETE FROM v3_customers WHERE customer_id = ? AND profile_id = ?",
                    (cid, profile_id),
                ).rowcount
                or 0
            )
            self._bump_ref_state_version(conn, profile_id)
            return {"deleted_customer": del_cust, "deleted_snapshots": del_snaps}

    # --- Personal Curated GOLD Cases ---
    def archive_personal_case(
        self,
        *,
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
        part_name: str,
        part_family: str,
        material_process: str,
        fit_function: str,
        measurement_role: str,
        dim_type: str,
        nominal_value: float,
        tolerance_config: dict[str, Any],
        face_signature: str = "",
        source_drawing: str = "",
        render_id: str = "",
        canonical_part_key: str = "",
        snapshot_id: str = "",
        target_db: str = "personal",
    ) -> dict[str, Any]:
        """Archive or reinforce a personal GOLD tolerance case (scoped to active latest snapshot)."""
        tol_json = json.dumps(tolerance_config, sort_keys=True, ensure_ascii=False)
        now = _utc_now()
        tdb = target_db if target_db in VALID_TARGET_DBS else ("customer" if customer_id else "personal")
        ckey = canonical_part_key or compute_canonical_part_key(part_name, part_family)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM v3_personal_cases
                WHERE profile_id = ? AND IFNULL(customer_id, '') = IFNULL(?, '')
                  AND target_db = ? AND is_active = 1
                  AND part_family = ? AND material_process = ? AND measurement_role = ?
                  AND dim_type = ? AND ABS(nominal_value - ?) < 0.02
                  AND tolerance_config_json = ?
                  AND IFNULL(canonical_part_key, '') = ?
                """,
                (profile_id, customer_id, tdb, part_family, material_process, measurement_role, dim_type, float(nominal_value), tol_json, ckey),
            ).fetchall()
            if rows:
                cid = rows[0]["case_id"]
                conn.execute(
                    "UPDATE v3_personal_cases SET adopted_count = adopted_count + 1, last_used_at = ?, part_name = ?, render_id = CASE WHEN ? != '' THEN ? ELSE render_id END, snapshot_id = CASE WHEN ? != '' THEN ? ELSE snapshot_id END WHERE case_id = ?",
                    (now, part_name, render_id, render_id, snapshot_id, snapshot_id, cid),
                )
                self._bump_ref_state_version(conn, profile_id, include_global=(tdb == "company"))
                row = conn.execute("SELECT * FROM v3_personal_cases WHERE case_id = ?", (cid,)).fetchone()
                return self._hydrate_case(dict(row))

            cid = f"pcase_{uuid.uuid4().hex[:10]}"
            conn.execute(
                """
                INSERT INTO v3_personal_cases (
                    case_id, profile_id, customer_id, part_name, part_family, material_process,
                    fit_function, measurement_role, dim_type, nominal_value, face_signature,
                    tolerance_config_json, source_drawing, render_id, canonical_part_key,
                    snapshot_id, target_db, is_active, adopted_count, last_used_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1, ?, ?)
                """,
                (
                    cid, profile_id, customer_id, part_name, part_family, material_process,
                    fit_function, measurement_role, dim_type, float(nominal_value), face_signature,
                    tol_json, source_drawing or part_name, render_id, ckey, snapshot_id, tdb, now, now,
                ),
            )
            self._bump_ref_state_version(conn, profile_id, include_global=(tdb == "company"))
            row = conn.execute("SELECT * FROM v3_personal_cases WHERE case_id = ?", (cid,)).fetchone()
            return self._hydrate_case(dict(row))

    @staticmethod
    def _hydrate_case(row: dict[str, Any]) -> dict[str, Any]:
        row["tolerance_config"] = json.loads(row.pop("tolerance_config_json"))
        return row

    def list_personal_cases(
        self,
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
        *,
        only_active: bool = True,
    ) -> list[dict[str, Any]]:
        active_sql = " AND is_active = 1" if only_active else ""
        with self._connect() as conn:
            if customer_id:
                rows = conn.execute(
                    f"SELECT * FROM v3_personal_cases WHERE profile_id = ? AND customer_id = ?{active_sql} ORDER BY last_used_at DESC",
                    (profile_id, customer_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT * FROM v3_personal_cases WHERE profile_id = ?{active_sql} ORDER BY last_used_at DESC",
                    (profile_id,),
                ).fetchall()
            return [self._hydrate_case(dict(r)) for r in rows]

    def deactivate_cases_for_part(
        self,
        *,
        profile_id: str,
        target_db: str,
        customer_id: str | None,
        canonical_part_key: str,
    ) -> int:
        """Latest-Only Upsert helper: deactivate old tolerance cases of the same part in target_db."""
        with self._connect() as conn:
            if target_db == "company":
                cur = conn.execute(
                    "UPDATE v3_personal_cases SET is_active = 0 WHERE target_db = 'company' AND canonical_part_key = ? AND is_active = 1",
                    (canonical_part_key,),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE v3_personal_cases SET is_active = 0
                    WHERE profile_id = ? AND target_db = ? AND IFNULL(customer_id, '') = IFNULL(?, '')
                      AND canonical_part_key = ? AND is_active = 1
                    """,
                    (profile_id, target_db, customer_id, canonical_part_key),
                )
            if cur.rowcount > 0:
                self._bump_ref_state_version(conn, profile_id, include_global=(target_db == "company"))
            return int(cur.rowcount)

    def delete_personal_case(self, case_id: str, profile_id: str = "default_engineer") -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM v3_personal_cases WHERE case_id = ? AND profile_id = ?",
                (case_id, profile_id),
            )
            if cur.rowcount > 0:
                self._bump_ref_state_version(conn, profile_id)
            return cur.rowcount > 0

    # --- Feature Selection Habits (Auto-Precheck + Preferred View/Side + Customer Scopes) ---
    def record_selection_habits(
        self,
        *,
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
        part_family: str,
        shown_intents: Sequence[dict[str, Any]],
        selected_items: Sequence[dict[str, Any]],
    ) -> None:
        sel_by_id = {str(s.get("intent_id")): s for s in selected_items}
        role_shown: dict[str, int] = {}
        role_sel: dict[str, tuple[int, str | None, str | None]] = {}

        for intent in shown_intents:
            role = str(intent.get("measurement_role") or "UNKNOWN")
            role_shown[role] = role_shown.get(role, 0) + 1
            if intent["intent_id"] in sel_by_id:
                s = sel_by_id[intent["intent_id"]]
                cnt, _, _ = role_sel.get(role, (0, None, None))
                role_sel[role] = (
                    cnt + 1,
                    s.get("view") or intent.get("preferred_view"),
                    s.get("side") or intent.get("default_side"),
                )

        now = _utc_now()
        with self._connect() as conn:
            for role, _sh_cnt in role_shown.items():
                sel_cnt, pview, pside = role_sel.get(role, (0, None, None))
                inc_shown = 1
                inc_sel = 1 if sel_cnt > 0 else 0
                inc_inst = int(sel_cnt)

                # 1. Update general personal habit
                existing = conn.execute(
                    "SELECT * FROM v3_selection_habits WHERE profile_id = ? AND part_family = ? AND measurement_role = ?",
                    (profile_id, part_family, role),
                ).fetchone()
                if existing:
                    conn.execute(
                        """
                        UPDATE v3_selection_habits
                        SET selected_count = selected_count + ?, shown_count = shown_count + ?,
                            total_instances_selected = total_instances_selected + ?,
                            preferred_view = COALESCE(?, preferred_view),
                            preferred_side = COALESCE(?, preferred_side),
                            updated_at = ?
                        WHERE profile_id = ? AND part_family = ? AND measurement_role = ?
                        """,
                        (inc_sel, inc_shown, inc_inst, pview, pside, now, profile_id, part_family, role),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO v3_selection_habits (
                            profile_id, part_family, measurement_role, selected_count, shown_count,
                            total_instances_selected, preferred_view, preferred_side, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (profile_id, part_family, role, inc_sel, inc_shown, inc_inst, pview, pside, now),
                    )

                # 2. Also update customer-scoped habit if drawing for a specific customer
                if customer_id:
                    c_existing = conn.execute(
                        """
                        SELECT * FROM v3_customer_selection_habits
                        WHERE profile_id = ? AND customer_id = ? AND part_family = ? AND measurement_role = ?
                        """,
                        (profile_id, customer_id, part_family, role),
                    ).fetchone()
                    if c_existing:
                        conn.execute(
                            """
                            UPDATE v3_customer_selection_habits
                            SET selected_count = selected_count + ?, shown_count = shown_count + ?,
                                total_instances_selected = total_instances_selected + ?,
                                preferred_view = COALESCE(?, preferred_view),
                                preferred_side = COALESCE(?, preferred_side),
                                updated_at = ?
                            WHERE profile_id = ? AND customer_id = ? AND part_family = ? AND measurement_role = ?
                            """,
                            (inc_sel, inc_shown, inc_inst, pview, pside, now, profile_id, customer_id, part_family, role),
                        )
                    else:
                        conn.execute(
                            """
                            INSERT INTO v3_customer_selection_habits (
                                profile_id, customer_id, part_family, measurement_role, selected_count,
                                shown_count, total_instances_selected, preferred_view, preferred_side, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (profile_id, customer_id, part_family, role, inc_sel, inc_shown, inc_inst, pview, pside, now),
                        )
            self._bump_ref_state_version(conn, profile_id)

    def get_habit_defaults(
        self,
        profile_id: str,
        part_family: str,
        customer_id: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM v3_selection_habits WHERE profile_id = ? AND part_family = ?",
                (profile_id, part_family),
            ).fetchall()
            cust_map: dict[str, Any] = {}
            if customer_id:
                c_rows = conn.execute(
                    """
                    SELECT * FROM v3_customer_selection_habits
                    WHERE profile_id = ? AND customer_id = ? AND part_family = ?
                    """,
                    (profile_id, customer_id, part_family),
                ).fetchall()
                cust_map = {str(r["measurement_role"]): r for r in c_rows}

            all_roles = {str(r["measurement_role"]) for r in rows} | set(cust_map.keys())
            p_map = {str(r["measurement_role"]): r for r in rows}
            out: dict[str, dict[str, Any]] = {}
            for role in all_roles:
                pr = p_map.get(role)
                cr = cust_map.get(role)
                p_shown = int(pr["shown_count"]) if pr else 0
                p_sel = int(pr["selected_count"]) if pr else 0
                p_inst = int(pr["total_instances_selected"]) if (pr and "total_instances_selected" in pr.keys()) else p_sel
                c_shown = int(cr["shown_count"]) if cr else 0
                c_sel = int(cr["selected_count"]) if cr else 0
                c_inst = int(cr["total_instances_selected"]) if cr else 0

                eff_shown = c_shown if c_shown > 0 else max(1, p_shown)
                eff_sel = c_sel if c_shown > 0 else p_sel
                rate = eff_sel / max(1, eff_shown)
                avg_inst = (
                    (c_inst / max(1, c_sel)) if c_sel > 0
                    else ((p_inst / max(1, p_sel)) if p_sel > 0 else 1.0)
                )
                out[role] = {
                    "selected_count": p_sel,
                    "shown_count": p_shown,
                    "selection_rate": round(rate, 3),
                    "customer_selected_count": c_sel,
                    "customer_shown_count": c_shown,
                    "avg_instances": round(max(1.0, avg_inst), 2),
                    "auto_precheck": (c_shown >= 1 and (c_sel / max(1, c_shown)) >= 0.65) or (p_shown >= 2 and (p_sel / max(1, p_shown)) >= 0.70),
                    "preferred_view": (cr["preferred_view"] if (cr and cr["preferred_view"]) else (pr["preferred_view"] if pr else None)),
                    "preferred_side": (cr["preferred_side"] if (cr and cr["preferred_side"]) else (pr["preferred_side"] if pr else None)),
                }
            return out

    # --- Drawing Snapshots (Latest-Only Upsert per canonical_part_key in target_db!) ---
    def save_drawing_snapshot(
        self,
        *,
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
        part_name: str,
        part_family: str,
        material_process: str,
        structural_signature: dict[str, Any],
        selections: Sequence[dict[str, Any]],
        render_id: str = "",
        model_id: str = "",
        part_id: str = "",
        target_db: str = "personal",
        canonical_part_key: str = "",
        snapshot_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sid = f"snap_{uuid.uuid4().hex[:10]}"
        now = _utc_now()
        tdb = target_db if target_db in VALID_TARGET_DBS else ("customer" if customer_id else "personal")
        eff_cid = customer_id if tdb == "customer" else None
        ckey = canonical_part_key or compute_canonical_part_key(
            part_name, part_family, model_id=model_id, part_id=part_id, structural_signature=structural_signature
        )
        superseded_count = 0
        with self._connect() as conn:
            # Latest-Only Upsert: supersede previous snapshots of this part in the same target_db
            if tdb == "company":
                cur = conn.execute(
                    "UPDATE v3_drawing_snapshots SET is_active = 0 WHERE target_db = 'company' AND canonical_part_key = ? AND is_active = 1",
                    (ckey,),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE v3_drawing_snapshots SET is_active = 0
                    WHERE profile_id = ? AND target_db = ? AND IFNULL(customer_id, '') = IFNULL(?, '')
                      AND canonical_part_key = ? AND is_active = 1
                    """,
                    (profile_id, tdb, eff_cid, ckey),
                )
            superseded_count = int(cur.rowcount)
            conn.execute(
                """
                INSERT INTO v3_drawing_snapshots (
                    snapshot_id, profile_id, customer_id, part_name, part_family,
                    material_process, render_id, model_id, part_id, canonical_part_key,
                    target_db, is_active, structural_signature_json, selections_json,
                    snapshot_meta_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    sid, profile_id, eff_cid, part_name, part_family, material_process, render_id,
                    model_id, part_id, ckey, tdb,
                    json.dumps(structural_signature, ensure_ascii=False),
                    json.dumps(list(selections), ensure_ascii=False),
                    json.dumps(snapshot_meta or {}, ensure_ascii=False),
                    now,
                ),
            )
            self._bump_ref_state_version(conn, profile_id, include_global=(tdb == "company"))
            return {
                "snapshot_id": sid,
                "part_name": part_name,
                "render_id": render_id,
                "target_db": tdb,
                "customer_id": eff_cid,
                "canonical_part_key": ckey,
                "superseded_count": superseded_count,
                "created_at": now,
            }

    def list_active_snapshots(
        self,
        *,
        profile_id: str = "default_engineer",
        target_db: str | None = None,
        customer_id: str | None = None,
        include_company: bool = False,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            cust_map = {
                str(c["customer_id"]): str(c["name"])
                for c in conn.execute("SELECT customer_id, name FROM v3_customers WHERE profile_id = ?", (profile_id,)).fetchall()
            }
            if target_db == "company":
                rows = conn.execute(
                    "SELECT * FROM v3_drawing_snapshots WHERE target_db = 'company' AND is_active = 1 ORDER BY created_at DESC"
                ).fetchall()
            elif include_company:
                rows = conn.execute(
                    "SELECT * FROM v3_drawing_snapshots WHERE (profile_id = ? OR target_db = 'company') AND is_active = 1 ORDER BY created_at DESC",
                    (profile_id,),
                ).fetchall()
            elif customer_id:
                rows = conn.execute(
                    "SELECT * FROM v3_drawing_snapshots WHERE profile_id = ? AND customer_id = ? AND is_active = 1 ORDER BY created_at DESC",
                    (profile_id, customer_id),
                ).fetchall()
            elif target_db in ("personal", "customer"):
                rows = conn.execute(
                    "SELECT * FROM v3_drawing_snapshots WHERE profile_id = ? AND target_db = ? AND is_active = 1 ORDER BY created_at DESC",
                    (profile_id, target_db),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM v3_drawing_snapshots WHERE profile_id = ? AND target_db != 'company' AND is_active = 1 ORDER BY created_at DESC",
                    (profile_id,),
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            sels = json.loads(r["selections_json"])
            raw_meta = r["snapshot_meta_json"] if "snapshot_meta_json" in r.keys() else "{}"
            try:
                smeta = json.loads(raw_meta or "{}") if isinstance(raw_meta, str) else {}
            except Exception:
                smeta = {}
            if not isinstance(smeta, dict):
                smeta = {}
            cid = r["customer_id"]
            tdb = str(r["target_db"] or ("customer" if cid else "personal"))
            out.append({
                "snapshot_id": r["snapshot_id"],
                "profile_id": r["profile_id"],
                "target_db": tdb,
                "customer_id": cid,
                "customer_name": cust_map.get(str(cid), "客戶庫") if cid else ("公司參考庫" if tdb == "company" else "個人參考庫"),
                "part_name": r["part_name"],
                "part_family": r["part_family"],
                "material_process": r["material_process"],
                "render_id": r["render_id"],
                "model_id": r["model_id"],
                "part_id": r["part_id"],
                "canonical_part_key": r["canonical_part_key"],
                "dimension_count": len(sels),
                "enabled_views": list(smeta.get("enabled_views") or []),
                "has_notes": bool(smeta.get("drawing_notes")),
                "has_surface_zones": bool(smeta.get("surface_zones")),
                "created_at": r["created_at"],
            })
        return out

    def delete_snapshot(self, snapshot_id: str, profile_id: str, *, is_admin: bool = False) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM v3_drawing_snapshots WHERE snapshot_id = ?", (snapshot_id,)).fetchone()
            if not row:
                return False
            if row["target_db"] == "company" and not is_admin:
                return False
            if row["target_db"] != "company" and row["profile_id"] != profile_id and not is_admin:
                return False
            conn.execute("UPDATE v3_drawing_snapshots SET is_active = 0 WHERE snapshot_id = ?", (snapshot_id,))
            conn.execute("UPDATE v3_personal_cases SET is_active = 0 WHERE snapshot_id = ?", (snapshot_id,))
            conn.execute(
                "UPDATE v3_render_history SET saved_to_ref_db = '', saved_snapshot_id = '' WHERE saved_snapshot_id = ?",
                (snapshot_id,),
            )
            self._bump_ref_state_version(
                conn,
                str(row["profile_id"]),
                include_global=(row["target_db"] == "company"),
            )
            return True

    def reset_personal_habits(self, profile_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM v3_selection_habits WHERE profile_id = ?", (profile_id,))
            conn.execute("DELETE FROM v3_customer_selection_habits WHERE profile_id = ?", (profile_id,))
            self._bump_ref_state_version(conn, profile_id)

    def find_similar_drawings(
        self,
        structural_signature: dict[str, Any],
        *,
        profile_id: str = "default_engineer",
        min_similarity: float = 0.72,
        limit: int = 3,
        include_company_saved: bool = False,
        only_company_saved: bool = False,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if only_company_saved:
                rows = conn.execute(
                    "SELECT * FROM v3_drawing_snapshots WHERE target_db = 'company' AND is_active = 1 ORDER BY created_at DESC LIMIT 80"
                ).fetchall()
            elif include_company_saved:
                rows = conn.execute(
                    "SELECT * FROM v3_drawing_snapshots WHERE (profile_id = ? OR target_db = 'company') AND is_active = 1 ORDER BY created_at DESC LIMIT 80",
                    (profile_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM v3_drawing_snapshots WHERE profile_id = ? AND target_db != 'company' AND is_active = 1 ORDER BY created_at DESC LIMIT 60",
                    (profile_id,),
                ).fetchall()
            cust_map = {
                str(c["customer_id"]): str(c["name"])
                for c in conn.execute("SELECT customer_id, name FROM v3_customers WHERE profile_id = ?", (profile_id,)).fetchall()
            }
        matches: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str, str]] = set()
        for r in rows:
            tdb = str(r["target_db"] or ("customer" if r["customer_id"] else "personal"))
            ckey = str(r["canonical_part_key"] or r["part_name"] or r["snapshot_id"])
            dedup_k = (tdb, str(r["customer_id"] or ""), ckey)
            if dedup_k in seen_keys:
                continue
            seen_keys.add(dedup_k)
            sig = json.loads(r["structural_signature_json"])
            sim = _signature_similarity(structural_signature, sig)
            if sim >= min_similarity:
                rid = str(r["render_id"] or "") if "render_id" in r.keys() else ""
                cid = r["customer_id"]
                raw_meta = r["snapshot_meta_json"] if "snapshot_meta_json" in r.keys() else "{}"
                try:
                    smeta = json.loads(raw_meta or "{}") if isinstance(raw_meta, str) else {}
                except Exception:
                    smeta = {}
                if not isinstance(smeta, dict):
                    smeta = {}
                matches.append({
                    "snapshot_id": r["snapshot_id"],
                    "part_name": r["part_name"],
                    "part_family": r["part_family"],
                    "target_db": tdb,
                    "customer_id": cid,
                    "customer_name": cust_map.get(str(cid), "客戶庫") if cid else ("公司精選參考庫" if tdb == "company" else "個人通用"),
                    "material_process": r["material_process"],
                    "render_id": rid,
                    "structural_signature": sig,
                    "similarity": sim,
                    "selections": json.loads(r["selections_json"]),
                    "enabled_views": list(smeta.get("enabled_views") or []),
                    "include_section": smeta.get("include_section"),
                    "drawing_notes": list(smeta.get("drawing_notes") or []),
                    "surface_zones": list(smeta.get("surface_zones") or []),
                    "general_tolerance_table": smeta.get("general_tolerance_table"),
                    "view_alignment_plan": smeta.get("view_alignment_plan"),
                    "thermal_zone_override": smeta.get("thermal_zone_override"),
                    "reference_drawing_file": smeta.get("reference_drawing_file"),
                    "part_max_extent_mm": smeta.get("part_max_extent_mm"),
                    "balloon_mode": smeta.get("balloon_mode"),
                    "balloon_color_scheme": smeta.get("balloon_color_scheme"),
                    "balloon_numbering_mode": smeta.get("balloon_numbering_mode"),
                    "show_bom_balloons": smeta.get("show_bom_balloons"),
                    "include_iso": smeta.get("include_iso"),
                    "snapshot_meta": smeta,
                    "created_at": r["created_at"],
                })
        matches.sort(key=lambda m: (m["similarity"], m["created_at"]), reverse=True)
        return matches[:limit]

    # --- Auto-Saved Non-Recommending Render History & Instant Cache ---
    def save_render_history(
        self,
        *,
        profile_id: str,
        model_id: str,
        part_id: str,
        part_name: str,
        render_id: str,
        render_cache_key: str,
        engine_version: str,
        render_theme: str,
        paper_scale_label: str,
        dimension_count: int,
        gates_passed_count: int,
        gates_total: int,
        material_process: str,
        reference_drawing_file: str,
        output_dir_rel: str,
        result_payload: dict[str, Any],
        request_payload: dict[str, Any],
        max_unpinned_per_part: int = 10,
    ) -> tuple[dict[str, Any], list[str]]:
        """Persist a rendered drawing into non-recommending history; auto-prune oldest unpinned drafts."""
        hid = f"rh_{uuid.uuid4().hex[:10]}"
        now = _utc_now()
        pruned_dirs: list[str] = []
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO v3_render_history (
                    history_id, profile_id, model_id, part_id, part_name, render_id,
                    render_cache_key, engine_version, render_theme, paper_scale_label,
                    dimension_count, gates_passed_count, gates_total, material_process,
                    reference_drawing_file, output_dir_rel, result_json, request_payload_json,
                    saved_to_ref_db, saved_snapshot_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', ?)
                """,
                (
                    hid, profile_id, model_id, part_id, part_name, render_id,
                    render_cache_key, engine_version, render_theme, paper_scale_label,
                    int(dimension_count), int(gates_passed_count), int(gates_total),
                    material_process, reference_drawing_file, output_dir_rel,
                    json.dumps(result_payload, ensure_ascii=False),
                    json.dumps(request_payload, ensure_ascii=False),
                    now,
                ),
            )
            if max_unpinned_per_part > 0:
                old_rows = conn.execute(
                    """
                    SELECT history_id, output_dir_rel FROM v3_render_history
                    WHERE profile_id = ? AND model_id = ? AND part_id = ?
                      AND saved_snapshot_id = ''
                    ORDER BY created_at DESC
                    LIMIT -1 OFFSET ?
                    """,
                    (profile_id, model_id, part_id, int(max_unpinned_per_part)),
                ).fetchall()
                for orow in old_rows:
                    conn.execute("DELETE FROM v3_render_history WHERE history_id = ?", (orow["history_id"],))
                    if orow["output_dir_rel"]:
                        pruned_dirs.append(str(orow["output_dir_rel"]))
            row = conn.execute("SELECT * FROM v3_render_history WHERE history_id = ?", (hid,)).fetchone()
        return self._hydrate_history_row(dict(row)), pruned_dirs

    @staticmethod
    def _hydrate_history_row(row: dict[str, Any], *, include_payloads: bool = True) -> dict[str, Any]:
        rj = row.pop("result_json", "{}")
        rq = row.pop("request_payload_json", "{}")
        if include_payloads:
            row["result"] = json.loads(rj) if rj else {}
            row["request_payload"] = json.loads(rq) if rq else {}
        else:
            res_obj = json.loads(rj) if rj else {}
            row["files"] = res_obj.get("files") or {}
            row["png_url"] = res_obj.get("png_url") or ""
            row["svg_url"] = res_obj.get("svg_url") or ""
        return row

    def find_cached_render(
        self,
        *,
        profile_id: str,
        model_id: str,
        part_id: str,
        render_cache_key: str,
    ) -> dict[str, Any] | None:
        if not render_cache_key:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM v3_render_history
                WHERE profile_id = ? AND model_id = ? AND part_id = ? AND render_cache_key = ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (profile_id, model_id, part_id, render_cache_key),
            ).fetchone()
        return self._hydrate_history_row(dict(row)) if row else None

    def get_latest_render_history(
        self,
        *,
        profile_id: str,
        model_id: str,
        part_id: str,
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM v3_render_history
                WHERE profile_id = ? AND model_id = ? AND part_id = ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (profile_id, model_id, part_id),
            ).fetchone()
        return self._hydrate_history_row(dict(row)) if row else None

    def list_render_history(
        self,
        *,
        profile_id: str,
        model_id: str | None = None,
        part_id: str | None = None,
        limit: int = 80,
        include_payloads: bool = False,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM v3_render_history WHERE profile_id = ?"
        params: list[Any] = [profile_id]
        if model_id:
            sql += " AND model_id = ?"
            params.append(model_id)
        if part_id:
            sql += " AND part_id = ?"
            params.append(part_id)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(int(limit))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._hydrate_history_row(dict(r), include_payloads=include_payloads) for r in rows]

    def get_render_history_item(self, history_id: str, profile_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM v3_render_history WHERE history_id = ? AND profile_id = ?",
                (history_id, profile_id),
            ).fetchone()
        return self._hydrate_history_row(dict(row), include_payloads=True) if row else None

    def mark_render_history_saved(
        self,
        history_id: str,
        profile_id: str,
        *,
        target_db: str,
        snapshot_id: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE v3_render_history SET saved_to_ref_db = ?, saved_snapshot_id = ? WHERE history_id = ? AND profile_id = ?",
                (target_db, snapshot_id, history_id, profile_id),
            )

    def delete_render_history(self, history_id: str, profile_id: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT output_dir_rel FROM v3_render_history WHERE history_id = ? AND profile_id = ?",
                (history_id, profile_id),
            ).fetchone()
            if not row:
                return None
            conn.execute(
                "DELETE FROM v3_render_history WHERE history_id = ? AND profile_id = ?",
                (history_id, profile_id),
            )
            return str(row["output_dir_rel"] or "")

    def batch_delete_render_history(self, history_ids: Sequence[str], profile_id: str) -> tuple[int, list[str]]:
        clean_ids = [str(h).strip() for h in history_ids if str(h).strip()]
        if not clean_ids:
            return 0, []
        placeholders = ",".join("?" for _ in clean_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT history_id, output_dir_rel FROM v3_render_history WHERE profile_id = ? AND history_id IN ({placeholders})",
                [profile_id, *clean_ids],
            ).fetchall()
            deleted_dirs = [str(r["output_dir_rel"]) for r in rows if r["output_dir_rel"]]
            cur = conn.execute(
                f"DELETE FROM v3_render_history WHERE profile_id = ? AND history_id IN ({placeholders})",
                [profile_id, *clean_ids],
            )
            return int(cur.rowcount), deleted_dirs

    # --- Learn-by-Demonstration Rules (Engineer × Customer AAG Topology Rules) ---
    def save_demonstration_rule(
        self,
        *,
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
        part_family: str,
        source_part_name: str,
        measurement_role: str,
        dim_type: str,
        face_signatures: Sequence[dict[str, Any]],
        preferred_view: str | None = None,
        preferred_side: str | None = None,
        fit_function: str = "AUTO",
        tolerance_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sigs_json = json.dumps(list(face_signatures), sort_keys=True, ensure_ascii=False)
        tol_json = json.dumps(tolerance_config, sort_keys=True, ensure_ascii=False) if tolerance_config else None
        now = _utc_now()
        with self._connect() as conn:
            existing = conn.execute(
                """
                SELECT * FROM v3_demonstration_rules
                WHERE profile_id = ? AND IFNULL(customer_id, '') = IFNULL(?, '')
                  AND part_family = ? AND measurement_role = ? AND face_signatures_json = ?
                """,
                (profile_id, customer_id, part_family, measurement_role, sigs_json),
            ).fetchone()
            if existing:
                rid = existing["rule_id"]
                conn.execute(
                    """
                    UPDATE v3_demonstration_rules
                    SET used_count = used_count + 1, preferred_view = COALESCE(?, preferred_view),
                        preferred_side = COALESCE(?, preferred_side), fit_function = ?,
                        tolerance_config_json = COALESCE(?, tolerance_config_json), updated_at = ?
                    WHERE rule_id = ?
                    """,
                    (preferred_view, preferred_side, fit_function, tol_json, now, rid),
                )
                self._bump_ref_state_version(conn, profile_id)
                row = conn.execute("SELECT * FROM v3_demonstration_rules WHERE rule_id = ?", (rid,)).fetchone()
                return self._hydrate_demo_rule(dict(row))

            rid = f"demo_{uuid.uuid4().hex[:8]}"
            conn.execute(
                """
                INSERT INTO v3_demonstration_rules (
                    rule_id, profile_id, customer_id, part_family, source_part_name,
                    measurement_role, dim_type, face_signatures_json, preferred_view,
                    preferred_side, fit_function, tolerance_config_json, used_count,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    rid, profile_id, customer_id, part_family, source_part_name,
                    measurement_role, dim_type, sigs_json, preferred_view,
                    preferred_side, fit_function, tol_json, now, now,
                ),
            )
            self._bump_ref_state_version(conn, profile_id)
            row = conn.execute("SELECT * FROM v3_demonstration_rules WHERE rule_id = ?", (rid,)).fetchone()
            return self._hydrate_demo_rule(dict(row))

    @staticmethod
    def _hydrate_demo_rule(row: dict[str, Any]) -> dict[str, Any]:
        row["face_signatures"] = json.loads(row.pop("face_signatures_json"))
        tj = row.pop("tolerance_config_json", None)
        row["tolerance_config"] = json.loads(tj) if tj else None
        return row

    def list_demonstration_rules(
        self,
        *,
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
        part_family: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            sql = "SELECT * FROM v3_demonstration_rules WHERE profile_id = ?"
            params: list[Any] = [profile_id]
            if customer_id:
                # Include both customer-specific rules AND general engineer rules (customer-specific ranked first!)
                sql += " AND (customer_id = ? OR customer_id IS NULL OR customer_id = '')"
                params.append(customer_id)
            if part_family:
                sql += " AND part_family = ?"
                params.append(part_family)
            sql += " ORDER BY (CASE WHEN customer_id = ? THEN 0 ELSE 1 END), used_count DESC, updated_at DESC"
            params.append(customer_id or "")
            rows = conn.execute(sql, params).fetchall()
            return [self._hydrate_demo_rule(dict(r)) for r in rows]

    def delete_demonstration_rule(self, rule_id: str, profile_id: str = "default_engineer") -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM v3_demonstration_rules WHERE rule_id = ? AND profile_id = ?",
                (rule_id, profile_id),
            )
            if cur.rowcount > 0:
                self._bump_ref_state_version(conn, profile_id)
            return cur.rowcount > 0

    def inspect_model_db_impact(
        self,
        model_id: str,
        profile_id: str,
        *,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        """Count persisted V3/V5 database records linked to ``model_id`` before deletion."""
        mid = str(model_id or "").strip()
        if not mid:
            return {
                "personal_snapshots": 0,
                "company_snapshots": 0,
                "personal_cases": 0,
                "render_history": 0,
                "total_ref_records": 0,
                "can_delete_company_db": bool(is_admin),
            }
        with self._connect() as conn:
            if is_admin:
                p_snaps = conn.execute(
                    "SELECT snapshot_id, render_id FROM v3_drawing_snapshots WHERE model_id = ? AND target_db != 'company' AND is_active = 1",
                    (mid,),
                ).fetchall()
                hist_rows = conn.execute(
                    "SELECT history_id, render_id FROM v3_render_history WHERE model_id = ?",
                    (mid,),
                ).fetchall()
            else:
                p_snaps = conn.execute(
                    "SELECT snapshot_id, render_id FROM v3_drawing_snapshots WHERE model_id = ? AND profile_id = ? AND target_db != 'company' AND is_active = 1",
                    (mid, profile_id),
                ).fetchall()
                hist_rows = conn.execute(
                    "SELECT history_id, render_id FROM v3_render_history WHERE model_id = ? AND profile_id = ?",
                    (mid, profile_id),
                ).fetchall()
            c_snaps = conn.execute(
                "SELECT snapshot_id, render_id FROM v3_drawing_snapshots WHERE model_id = ? AND target_db = 'company' AND is_active = 1",
                (mid,),
            ).fetchall()
            render_ids = {
                str(r["render_id"])
                for r in (*p_snaps, *c_snaps, *hist_rows)
                if r["render_id"]
            }
            p_cases = 0
            if render_ids:
                placeholders = ",".join("?" for _ in render_ids)
                if is_admin:
                    p_cases = int(
                        conn.execute(
                            f"SELECT COUNT(*) FROM v3_personal_cases WHERE render_id IN ({placeholders})",
                            tuple(render_ids),
                        ).fetchone()[0]
                        or 0
                    )
                else:
                    p_cases = int(
                        conn.execute(
                            f"SELECT COUNT(*) FROM v3_personal_cases WHERE profile_id = ? AND render_id IN ({placeholders})",
                            (profile_id, *tuple(render_ids)),
                        ).fetchone()[0]
                        or 0
                    )
        personal_snaps_cnt = len(p_snaps)
        company_snaps_cnt = len(c_snaps)
        render_hist_cnt = len(hist_rows)
        return {
            "personal_snapshots": personal_snaps_cnt,
            "company_snapshots": company_snaps_cnt,
            "personal_cases": p_cases,
            "render_history": render_hist_cnt,
            "total_ref_records": personal_snaps_cnt + company_snaps_cnt + p_cases,
            "can_delete_company_db": bool(is_admin),
        }

    def delete_model_db_records(
        self,
        model_id: str,
        profile_id: str,
        *,
        is_admin: bool = False,
        include_company: bool = False,
    ) -> dict[str, int]:
        """Purge V3/V5 reference snapshots, cases, and render history linked to ``model_id``."""
        mid = str(model_id or "").strip()
        if not mid:
            return {
                "deleted_personal_snapshots": 0,
                "deleted_company_snapshots": 0,
                "deleted_personal_cases": 0,
                "deleted_render_history": 0,
            }
        with self._connect() as conn:
            if is_admin:
                snap_rows = conn.execute(
                    "SELECT render_id FROM v3_drawing_snapshots WHERE model_id = ?",
                    (mid,),
                ).fetchall()
                hist_rows = conn.execute(
                    "SELECT render_id FROM v3_render_history WHERE model_id = ?",
                    (mid,),
                ).fetchall()
            else:
                snap_rows = conn.execute(
                    "SELECT render_id FROM v3_drawing_snapshots WHERE model_id = ? AND profile_id = ? AND target_db != 'company'",
                    (mid, profile_id),
                ).fetchall()
                hist_rows = conn.execute(
                    "SELECT render_id FROM v3_render_history WHERE model_id = ? AND profile_id = ?",
                    (mid, profile_id),
                ).fetchall()
            render_ids = {
                str(r["render_id"])
                for r in (*snap_rows, *hist_rows)
                if r["render_id"]
            }

            if is_admin:
                del_p_snaps = int(
                    conn.execute(
                        "DELETE FROM v3_drawing_snapshots WHERE model_id = ? AND target_db != 'company'",
                        (mid,),
                    ).rowcount
                    or 0
                )
                del_c_snaps = 0
                if include_company:
                    del_c_snaps = int(
                        conn.execute(
                            "DELETE FROM v3_drawing_snapshots WHERE model_id = ? AND target_db = 'company'",
                            (mid,),
                        ).rowcount
                        or 0
                    )
                del_hist = int(
                    conn.execute(
                        "DELETE FROM v3_render_history WHERE model_id = ?",
                        (mid,),
                    ).rowcount
                    or 0
                )
            else:
                del_p_snaps = int(
                    conn.execute(
                        "DELETE FROM v3_drawing_snapshots WHERE model_id = ? AND profile_id = ? AND target_db != 'company'",
                        (mid, profile_id),
                    ).rowcount
                    or 0
                )
                del_c_snaps = 0
                del_hist = int(
                    conn.execute(
                        "DELETE FROM v3_render_history WHERE model_id = ? AND profile_id = ?",
                        (mid, profile_id),
                    ).rowcount
                    or 0
                )

            del_cases = 0
            if render_ids:
                placeholders = ",".join("?" for _ in render_ids)
                if is_admin:
                    del_cases = int(
                        conn.execute(
                            f"DELETE FROM v3_personal_cases WHERE render_id IN ({placeholders})",
                            tuple(render_ids),
                        ).rowcount
                        or 0
                    )
                else:
                    del_cases = int(
                        conn.execute(
                            f"DELETE FROM v3_personal_cases WHERE profile_id = ? AND render_id IN ({placeholders})",
                            (profile_id, *tuple(render_ids)),
                        ).rowcount
                        or 0
                    )

            if del_p_snaps or del_c_snaps or del_cases:
                self._bump_ref_state_version(conn, profile_id, include_global=(del_c_snaps > 0))
            return {
                "deleted_personal_snapshots": del_p_snaps,
                "deleted_company_snapshots": del_c_snaps,
                "deleted_personal_cases": del_cases,
                "deleted_render_history": del_hist,
            }
