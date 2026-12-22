"""Phase 4B: Native V3 Tolerance & 5-Tier Personalized Recommendation Engine.

Zero legacy FeatureRelationGraph / experimental_feature_bridge dependency.
Operates directly on V3 AAG DimensionIntents + Material/Process + Fit Function +
Engineer Personal/Customer Curated Cases + Read-Only Company CaseBase + ISO 286.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from auto_2d_drawing.tolerance.case_base import FeatureCaseBase
from auto_2d_drawing.tolerance.iso_tolerance_table import lookup_iso_fit_deviation

from .personalization_store import V3PersonalizationStore
try:
    from ..historical_v3.schema_store import DEFAULT_V3_HIST_DB, HistoricalToleranceStoreV3
except ImportError:
    from historical_v3.schema_store import DEFAULT_V3_HIST_DB, HistoricalToleranceStoreV3


def lookup_iso_286(nominal: float, fit_class: str) -> tuple[float, float] | None:
    """Thin wrapper returning (upper_dev, lower_dev) in mm for ISO 286 fit codes."""
    res = lookup_iso_fit_deviation(nominal, fit_class)
    if res is None:
        return None
    return (float(res[0]), float(res[1]))


_V3_ROLE_MAP: dict[str, list[str]] = {
    "INNER_DIAMETER": ["bearing_bore", "bore_id", "mounting_hole", "pin_hole"],
    "HOLE_DIAMETER": ["mounting_hole", "pin_hole", "bearing_bore", "bore_id"],
    "BEARING_BORE": ["bearing_bore", "bore_id"],
    "OUTER_DIAMETER": ["outer_diameter", "shaft_od", "shaft_journal", "boss_od"],
    "SHAFT_DIAMETER": ["shaft_journal", "shaft_od", "outer_diameter"],
    "BOSS_DIAMETER": ["boss_od", "outer_diameter", "shaft_od"],
    "CONICAL_END_DIAMETER": ["outer_diameter", "shaft_od", "boss_od"],
    "CONICAL_END_HOLE_DIAMETER": ["bore_id", "mounting_hole", "bearing_bore"],
    "PCD": ["hole_pcd"],
    "HOLE_PCD": ["hole_pcd"],
    "HOLE_PITCH": ["hole_pitch"],
    "CENTER_DISTANCE": ["hole_pitch"],
    "OVERALL_LENGTH": ["overall_length", "overall_height", "overall_width"],
    "OVERALL_HEIGHT": ["overall_height", "overall_length", "step_height"],
    "OVERALL_WIDTH": ["overall_length", "overall_width", "overall_height"],
    "WALL_THICKNESS": ["wall_thickness", "plate_thickness"],
    "RADIAL_WALL": ["wall_thickness", "plate_thickness"],
    "STEP_LENGTH": ["step_length", "locating_shoulder", "step_height", "planar_span"],
    "SHAFT_SEGMENT_LENGTH": ["step_length", "locating_shoulder", "step_height", "planar_span"],
    "GROOVE_END_LOCATOR": ["step_length", "locating_shoulder", "planar_span"],
    "TAPER_AXIAL_LENGTH": ["step_length", "locating_shoulder", "planar_span"],
    "AXIAL_SPAN": ["step_length", "overall_length", "step_height", "planar_span"],
    "DATUM_STEP_SPAN": ["step_height", "step_length", "planar_span", "wall_thickness"],
    "DATUM_FEATURE_COORD": ["planar_span", "step_height", "hole_pitch"],
    "DATUM_HOLE_COORD": ["hole_pitch", "planar_span"],
    "REVOLVED_ENVELOPE_OD": ["outer_diameter", "boss_od", "overall_length"],
    "OBLONG_SLOT_LENGTH": ["oblong_slot_length", "planar_span", "wall_thickness"],
    "OBLONG_SLOT_WIDTH": ["oblong_slot_width", "wall_thickness", "planar_span"],
    "GROOVE_WIDTH": ["retaining_ring_groove"],
    "CHAMFER": ["pilot_chamfer"],
    "FILLET": ["transition_fillet", "arc_profile_radius"],
    "RADIUS": ["transition_fillet", "arc_profile_radius"],
    "PLANAR_DIHEDRAL_ANGLE": ["planar_bevel_angle", "angular_feature"],
    "HOLE_PATTERN_ANGLE": ["circular_hole_pitch_angle", "angular_feature"],
    "RADIAL_SLOT_WIDTH_ANGLE": ["radial_slot_width_angle", "angular_feature"],
    "RADIAL_SLOT_HALF_ANGLE": ["radial_slot_half_angle", "angular_feature"],
    "RADIAL_PATTERN_ANGLE": ["radial_slot_width_angle", "radial_slot_half_angle", "angular_feature"],
    "ANGLE": ["angular_feature", "radial_slot_width_angle", "radial_slot_half_angle", "circular_hole_pitch_angle", "planar_bevel_angle", "pilot_chamfer"],
}

_UI_MAT_TO_HIST_MAT: dict[str, set[str]] = {
    "GRINDING_SHAFT": {"STEEL_TURNED", "BRASS_TURNED", "SINTERED_BEARING"},
    "STAMPING_METAL": {"SHEET_METAL", "COPPER_FORMED"},
    "INJECTION_PLASTIC": {"PLASTIC_INJECTION"},
    "CNC_MACHINING": {"ALUMINUM_CNC", "STEEL_TURNED", "BRASS_TURNED"},
    "DIE_CASTING": {"DIE_CAST_AL"},
}

_HIST_MAT_TO_UI_MAT: dict[str, str] = {
    "PLASTIC_INJECTION": "INJECTION_PLASTIC",
    "STEEL_TURNED": "GRINDING_SHAFT",
    "BRASS_TURNED": "CNC_MACHINING",
    "SHEET_METAL": "STAMPING_METAL",
    "COPPER_FORMED": "STAMPING_METAL",
    "DIE_CAST_AL": "DIE_CASTING",
    "ALUMINUM_CNC": "CNC_MACHINING",
}

# Map V3 AAG part families to historical SQLite part families (fixes IMPELLER_BLADE <-> BLADE_IMPELLER etc.)
_V3_FAMILY_TO_HIST_FAMILIES: dict[str, set[str]] = {
    "SHAFT": {"SHAFT"},
    "CASING_RING": {"CASING", "BUSHING"},
    "IMPELLER_BLADE": {"BLADE_IMPELLER"},
    "BLADE_IMPELLER": {"BLADE_IMPELLER"},
    "PLATE_HOUSING_BRACKET": {"COVER", "CASING", "BRACKET", "PLATE"},
    "HOUSING_BLOWER": {"CASING", "COVER"},
    "COVER_SHELL": {"COVER", "PLATE", "BRACKET"},
    "COLDPLATE_PLATE": {"PLATE", "HEATSINK", "BRACKET"},
    "BRACKET": {"BRACKET", "PLATE", "COVER"},
    "HEATPIPE_TUBE": {"HEATPIPE", "HEATSINK", "TUBE", "PIPE"},
    "FIN_STACK": {"FIN", "HEATSINK"},
    "ASSEMBLY_MODULE": {"ASSEMBLY", "HEATSINK", "MODULE"},
    "COVER": {"COVER", "CASING"},
    "CASING": {"CASING", "BUSHING"},
    "BUSHING": {"BUSHING", "CASING"},
    "BEARING": {"BEARING"},
    "LAMINATION": {"LAMINATION"},
}

# Specialty precision families that must NOT cross-contaminate unrelated part families (e.g. sintered oilite bearing -> plastic blade)
_ISOLATED_HIST_FAMILIES: set[str] = {"BEARING", "LAMINATION", "BUSHING"}


def _target_hist_roles(dim_type: str, measurement_role: str) -> list[str]:
    mr = measurement_role.upper()
    if mr in _V3_ROLE_MAP:
        return _V3_ROLE_MAP[mr]
    for key, roles in _V3_ROLE_MAP.items():
        if key in mr:
            return roles
    if dim_type == "DIAMETER":
        if any(k in mr for k in ("INNER", "HOLE", "BORE")):
            return ["bearing_bore", "bore_id", "mounting_hole", "pin_hole"]
        return ["shaft_journal", "shaft_od", "outer_diameter", "boss_od"]
    if dim_type == "RADIUS":
        return ["transition_fillet", "arc_profile_radius"]
    if dim_type == "CHAMFER":
        return ["pilot_chamfer"]
    if dim_type == "ANGULAR":
        return ["angular_feature", "pilot_chamfer"]
    return ["planar_span", "step_height", "step_length", "wall_thickness", "overall_length", "overall_height"]


def _hist_row_to_tol_config(row: dict[str, Any]) -> dict[str, Any]:
    mode = str(row.get("tol_mode") or "NONE")
    up = row.get("upper_dev")
    lo = row.get("lower_dev")
    fit = row.get("fit_class") or ""
    if mode == "FIT" and fit:
        return {
            "mode": "FIT",
            "fit_class": fit,
            "upper_dev": float(up or 0.0),
            "lower_dev": float(lo or 0.0),
            "source": row.get("tol_source") or "V3_HIST",
        }
    if up is not None and lo is not None:
        u, l = float(up), float(lo)
        if abs(u + l) < 1e-6 and u > 0:
            return {
                "mode": "CUSTOM_SYMMETRIC",
                "dev": round(abs(u), 5),
                "upper_dev": round(u, 5),
                "lower_dev": round(l, 5),
                "source": row.get("tol_source") or "V3_HIST",
            }
        return {
            "mode": "CUSTOM_LIMITS",
            "upper_dev": round(u, 5),
            "lower_dev": round(l, 5),
            "source": row.get("tol_source") or "V3_HIST",
        }
    return {"mode": "NONE"}


MATERIAL_PROCESSES = {
    "UNSPECIFIED": {"label": "未指定製程", "dxf_label": "UNSPECIFIED", "general_linear_tol": 0.05},
    "GRINDING_SHAFT": {"label": "精密車削／無心研磨軸 (SUS420J2)", "dxf_label": "SUS420J2 / GRINDING SHAFT", "general_linear_tol": 0.03},
    "STAMPING_METAL": {"label": "金屬沖壓五金 (SECC / AL)", "dxf_label": "SECC / STAMPING METAL", "general_linear_tol": 0.05},
    "INJECTION_PLASTIC": {"label": "塑膠射出成形 (PBT+GF / ABS)", "dxf_label": "PBT+30%GF / INJECTION", "general_linear_tol": 0.10},
    "CNC_MACHINING": {"label": "CNC 精密加工 (AL6061 / SUS)", "dxf_label": "AL6061 / CNC MACHINING", "general_linear_tol": 0.05},
    "DIE_CASTING": {"label": "壓鑄成形 (ADC12)", "dxf_label": "ADC12 / DIE CASTING", "general_linear_tol": 0.08},
}

FIT_FUNCTIONS = {
    "AUTO": "自動推斷",
    "BEARING_SLIDING": "軸承滑配 (Shaft g6 / Hole H7)",
    "PRESS_FIT": "緊配壓入 (Shaft p6 / Hole H7)",
    "LOCATING_PIN_HOLE": "精密定位配合 (Shaft h6 / Hole H7)",
    "CLEARANCE_HOLE": "一般過孔 / 閃避配合",
    "FREE_GENERAL": "自由非配合尺寸 (通用公差)",
}


def format_tolerance_value(
    tol_config: dict[str, Any],
    *,
    display_format: str = "LIMITS",
) -> str:
    mode = str(tol_config.get("mode") or "NONE")
    if mode == "NONE":
        return ""
    if mode == "CUSTOM_SYMMETRIC":
        dev = abs(float(tol_config.get("dev") or 0.0))
        return f"±{dev:.2f}"
    if mode == "FIT":
        fit_class = str(tol_config.get("fit_class") or "")
        up = float(tol_config.get("upper_dev") or 0.0)
        lo = float(tol_config.get("lower_dev") or 0.0)
        if display_format == "ISO_CLASS" and fit_class:
            return f"{fit_class} ({up:+.3f}/{lo:+.3f})"
        return f"({up:+.3f}/{lo:+.3f})"
    if mode in ("CUSTOM_LIMITS", "GROOVE"):
        up = float(tol_config.get("upper_dev") or 0.0)
        lo = float(tol_config.get("lower_dev") or 0.0)
        return f"({up:+.3f}/{lo:+.3f})"
    return ""


def _nominal_size_bucket(dim_type: str, nominal: float) -> str:
    """Universal ISO/Forcecon magnitude bucket so tiny bearing bores never donate tight fits to large structural bores."""
    dt = str(dim_type or "LINEAR").upper()
    v = float(nominal or 0.0)
    if dt == "DIAMETER":
        if v < 6.0:
            return "D_MICRO"       # precision shafts / bearing bores (Ø2..6)
        if v < 16.0:
            return "D_SMALL"       # mounting holes / boss sleeves (Ø6..16)
        if v < 40.0:
            return "D_MEDIUM"      # motor hubs / inner cavities (Ø16..40)
        if v < 85.0:
            return "D_LARGE"       # blower shrouds / fan hubs (Ø40..85)
        return "D_XLARGE"          # axial fan tip ODs / 120mm ducts (Ø85+)
    if v < 1.5:
        return "L_THIN"            # sheet metal thickness / draw height / chamfers
    if v < 6.0:
        return "L_STEP"            # ribs / walls / shallow steps
    if v < 20.0:
        return "L_MEDIUM"          # flanges / hub heights
    if v < 60.0:
        return "L_SPAN"            # hole datum coords / pitches
    return "L_ENVELOPE"            # overall W x H x L


def _tol_signature(tol_config: dict[str, Any]) -> str:
    mode = str(tol_config.get("mode") or "NONE")
    if mode == "CUSTOM_SYMMETRIC":
        return f"SYM:{round(abs(float(tol_config.get('dev') or 0.0)), 4)}"
    if mode == "FIT":
        return f"FIT:{tol_config.get('fit_class')}:{round(float(tol_config.get('upper_dev') or 0.0), 4)}/{round(float(tol_config.get('lower_dev') or 0.0), 4)}"
    return f"LIM:{round(float(tol_config.get('upper_dev') or 0.0), 4)}/{round(float(tol_config.get('lower_dev') or 0.0), 4)}"


def _recency_bonus(iso_ts: str | None) -> float:
    if not iso_ts:
        return 0.0
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        age_days = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0)
        return 0.06 * math.exp(-age_days / 180.0)
    except Exception:
        return 0.0


def _iso_context_recommendation(
    intent: dict[str, Any],
    material_process: str,
    fit_function: str,
) -> tuple[dict[str, Any], str, str] | None:
    """Deterministic ISO 286 / manufacturing-process tolerance recommendation (zero hallucination)."""
    dim_type = str(intent.get("dim_type") or "").upper()
    role = str(intent.get("measurement_role") or "").upper()
    nominal = float(intent.get("nominal_value") or 0.0)
    if nominal <= 0.0 or dim_type not in ("DIAMETER", "LINEAR"):
        return None

    is_hole = ("INNER" in role) or ("HOLE" in role)
    # Plastic injection parts do not use tight ISO IT6 metal fits
    if material_process == "INJECTION_PLASTIC":
        if fit_function in ("PRESS_FIT", "LOCATING_PIN_HOLE", "BEARING_SLIDING"):
            return ({"mode": "CUSTOM_SYMMETRIC", "dev": 0.05}, "TIER_2_PROCESS_CONTEXT", "塑膠射出配合面（收縮考量，建議 ±0.05 mm）")
        return ({"mode": "CUSTOM_SYMMETRIC", "dev": 0.10}, "TIER_3_GENERAL_FALLBACK", "塑膠射出一般尺寸（通用公差 ±0.10 mm）")

    if dim_type == "DIAMETER":
        fit_class = None
        reason = ""
        if fit_function == "BEARING_SLIDING":
            fit_class = "H7" if is_hole else "g6"
            reason = f"軸承滑配標準配合（ISO 286 {fit_class}）"
        elif fit_function == "PRESS_FIT":
            fit_class = "H7" if is_hole else "p6"
            reason = f"緊配壓入標準配合（ISO 286 {fit_class}）"
        elif fit_function == "LOCATING_PIN_HOLE":
            fit_class = "H7" if is_hole else "h6"
            reason = f"精密定位標準配合（ISO 286 {fit_class}）"
        elif fit_function == "CLEARANCE_HOLE":
            return ({"mode": "CUSTOM_LIMITS", "upper_dev": 0.10, "lower_dev": 0.0}, "TIER_2_PROCESS_CONTEXT", "一般過孔單向正公差 (+0.100/+0.000)")
        elif fit_function == "AUTO" and material_process == "GRINDING_SHAFT" and "SHAFT_SEGMENT_DIAMETER" in role:
            fit_class = "g6"
            reason = "精密研磨軸預設軸承位參考（ISO 286 g6，請依實際裝配確認）"

        if fit_class:
            devs = lookup_iso_fit_deviation(nominal, fit_class)
            if devs is not None:
                up, lo = devs
                return (
                    {"mode": "FIT", "fit_class": fit_class, "upper_dev": up, "lower_dev": lo, "is_hole": is_hole},
                    "TIER_2_ISO_CONTEXT",
                    reason,
                )

    # Stamping / CNC / Grinding general linear fallback
    gen_tol = float(MATERIAL_PROCESSES.get(material_process, MATERIAL_PROCESSES["UNSPECIFIED"])["general_linear_tol"])
    if "OVERALL" in role and material_process == "GRINDING_SHAFT":
        return ({"mode": "CUSTOM_LIMITS", "upper_dev": 0.0, "lower_dev": -0.10}, "TIER_2_PROCESS_CONTEXT", "軸總長慣用負公差 (+0.000/-0.100)")
    if "WALL_THICKNESS" in role and material_process == "STAMPING_METAL":
        return ({"mode": "CUSTOM_SYMMETRIC", "dev": 0.03}, "TIER_2_PROCESS_CONTEXT", "金屬沖壓板厚慣用公差 (±0.03 mm)")
    return ({"mode": "CUSTOM_SYMMETRIC", "dev": gen_tol}, "TIER_3_GENERAL_FALLBACK", f"依製程通用公差 (±{gen_tol:.2f} mm)")


class V3ToleranceEngine:
    """5-layer personalized tolerance recommender operating directly on V3 DimensionIntents."""

    def __init__(
        self,
        store: V3PersonalizationStore,
        company_case_base: FeatureCaseBase | None = None,
        v3_historical_db_path: str | None = None,
    ):
        self.store = store
        self._company_cases = None
        self._unverified_company_cases = None
        self._injected_cb = company_case_base
        self._v3_hist_db_path = v3_historical_db_path
        self._v3_hist_store: HistoricalToleranceStoreV3 | None = None

    def _get_v3_hist_store(self) -> HistoricalToleranceStoreV3 | None:
        if self._injected_cb is not None:
            return None
        db_p = self._v3_hist_db_path or str(DEFAULT_V3_HIST_DB)
        import os
        if not os.path.exists(db_p):
            return None
        if self._v3_hist_store is None:
            self._v3_hist_store = HistoricalToleranceStoreV3(db_p)
        return self._v3_hist_store

    def get_historical_db_stats(self) -> dict[str, Any]:
        hstore = self._get_v3_hist_store()
        if hstore is not None:
            st = hstore.get_stats()
            st["available"] = st.get("eligible_cases", 0) > 0
            return st
        return {"available": False, "eligible_cases": 0, "total_cases": 0}

    def _load_company_pools(self) -> None:
        if self._company_cases is None:
            cb = self._injected_cb or FeatureCaseBase()
            self._company_cases = [c for c in cb.cases if c.is_retrieval_eligible()]
            self._unverified_company_cases = [c for c in cb.cases if not c.is_retrieval_eligible()]

    def _get_company_cases(self) -> list[Any]:
        self._load_company_pools()
        return self._company_cases or []

    def _get_unverified_company_cases(self) -> list[Any]:
        self._load_company_pools()
        return self._unverified_company_cases or []

    def _search_historical_clues(
        self,
        *,
        dim_type: str,
        nominal: float,
        part_family: str,
        display_format: str,
        limit: int = 3,
    ) -> list[dict[str, Any]]:
        """Search the 2,069 unverified historical company cases strictly as human-verifiable clues.

        NEVER auto-applied; shown with original drawing preview + 1-click Promote to GOLD.
        """
        clues: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()
        for cc in self._get_unverified_company_cases():
            c_dims = getattr(cc, "nominal_dimensions", {}) or {}
            c_nom = float(c_dims.get("diameter") or c_dims.get("length") or c_dims.get("width") or 0.0)
            if c_nom <= 0.0:
                continue
            c_is_diam = "diameter" in c_dims and c_dims.get("diameter") is not None
            if dim_type == "DIAMETER" and not c_is_diam:
                # Allow linear match only if exact nominal on REVIEW_CANDIDATE
                if getattr(cc, "verification_status", "") != "REVIEW_CANDIDATE":
                    continue
            elif dim_type == "LINEAR" and c_is_diam:
                continue
            nom_diff = abs(c_nom - nominal)
            nom_tol = max(0.25, nominal * 0.06)
            if nom_diff > nom_tol:
                continue
            c_tol = getattr(cc, "tolerance_config", None) or {"mode": "NONE"}
            if c_tol.get("mode") in (None, "NONE"):
                continue
            smeta = getattr(cc, "source_metadata", {}) or {}
            dref_raw = str(smeta.get("drawing_file") or getattr(cc, "evidence_source", "") or "").strip()
            if not dref_raw:
                continue
            dref = dref_raw.rsplit(".", 1)[0] if dref_raw.lower().endswith((".dxf", ".svg", ".pdf", ".png")) else dref_raw
            tol_str = format_tolerance_value(c_tol, display_format=display_format)
            dedup_key = (dref, tol_str)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            status = str(getattr(cc, "verification_status", "AUTO_EXTRACTED"))
            is_review = status == "REVIEW_CANDIDATE"
            is_explicit = c_tol.get("source") != "DXF_DIMSTYLE"
            nom_sim = max(0.0, 1.0 - nom_diff / nom_tol)
            fam_bonus = 0.08 if str(getattr(cc, "part_type", "")).upper() in part_family else 0.0
            score = round(0.40 + 0.30 * nom_sim + (0.15 if is_review else 0.0) + (0.10 if is_explicit else 0.0) + fam_bonus, 4)
            clues.append({
                "case_id": str(getattr(cc, "case_id", "")),
                "verification_status": status,
                "part_name": dref,
                "drawing_ref": dref,
                "raw_text": str(smeta.get("raw_text") or ""),
                "nominal_value": c_nom,
                "tolerance_config": c_tol,
                "tolerance_str": tol_str,
                "score": score,
                "is_explicit_tolerance": is_explicit,
            })
        clues.sort(key=lambda x: (-x["score"], x["drawing_ref"]))
        return clues[:limit]

    @staticmethod
    def _cat_to_v3_dim_type(cat: str) -> str:
        c_up = str(cat or "LINEAR").upper()
        if c_up in ("DIAMETER", "RADIUS", "CHAMFER", "ANGULAR"):
            return c_up
        return "LINEAR"

    @classmethod
    def _match_intent_to_ref_cases(
        cls,
        *,
        dim_type: str,
        role: str,
        nominal: float,
        target_roles: Sequence[str],
        ref_cases: Sequence[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Directly match a 3D DimensionIntent to an extracted dimension on the active/Top-1
        reference drawing (considering BOTH explicit tolerances AND general-tolerance mode='NONE').
        """
        if nominal <= 0.0 or not ref_cases:
            return None
        i_dt = str(dim_type or "LINEAR").upper()
        i_role = str(role or "").upper()
        i_is_inner = any(k in i_role for k in ("INNER", "HOLE", "BORE"))

        best_key: tuple[float, int, int] | None = None
        best_row: dict[str, Any] | None = None
        for c in ref_cases:
            if bool(c.get("is_reference")):
                continue
            c_nom = float(c.get("nominal_value") or 0.0)
            if c_nom <= 0.0:
                continue
            c_dt = cls._cat_to_v3_dim_type(str(c.get("dimension_category") or c.get("dim_type") or "LINEAR"))
            is_lin_chamfer = (c_dt == "LINEAR" and i_dt == "CHAMFER")
            if c_dt != i_dt and not is_lin_chamfer:
                continue
            c_role = str(c.get("feature_role") or "").lower()
            if c_role == "overall_height" and i_role == "DATUM_HOLE_COORD":
                continue

            nom_diff = abs(nominal - c_nom)
            if i_dt == "ANGULAR":
                tol_band = 0.6
            elif is_lin_chamfer:
                tol_band = min(0.15, max(0.05, 0.08 * c_nom))
            elif c_nom < 2.0:
                tol_band = min(0.20, max(0.05, 0.12 * c_nom))
            else:
                tol_band = max(0.20, 0.03 * c_nom)
            if nom_diff > tol_band:
                continue

            c_is_inner = any(k in c_role for k in ("bore", "hole"))
            if c_role in target_roles:
                role_rank = list(target_roles).index(c_role)
            elif i_dt == "DIAMETER":
                if i_is_inner == c_is_inner:
                    role_rank = 10
                elif nom_diff <= 0.05:
                    role_rank = 15
                else:
                    continue
            else:
                role_rank = 10

            rel_err = nom_diff / max(c_nom, 1.0)
            rel_bucket = round(rel_err, 3)
            has_explicit = bool(c.get("is_explicit_tol")) and str(c.get("tol_mode") or "NONE").upper() != "NONE"
            cand_key = (rel_bucket, role_rank, 0 if has_explicit else 1)
            if best_key is None or cand_key < best_key:
                best_key = cand_key
                best_row = c
        return best_row

    def recommend_for_intents(
        self,
        intents: Sequence[dict[str, Any]],
        *,
        part_family: str,
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
        material_process: str = "UNSPECIFIED",
        fit_functions: dict[str, str] | None = None,
        include_company_cases: bool = True,
        company_source: str = "auto",
        similar_drawing_scores: dict[str, float] | None = None,
        ranked_similar_drawings: Sequence[tuple[str, float, bool]] | None = None,
        reference_drawing_file: str | None = None,
        reference_source_mode: str | None = None,
    ) -> dict[str, Any]:
        profile = self.store.get_profile(profile_id)
        display_format = str(profile.get("tolerance_display_format") or "LIMITS")
        eff_ref_mode = str(reference_source_mode or profile.get("reference_source_mode") or "COMPANY_ONLY").strip().upper()
        if eff_ref_mode not in ("COMPANY_ONLY", "PERSONAL_ONLY", "BOTH"):
            eff_ref_mode = "COMPANY_ONLY"
        use_personal = eff_ref_mode in ("PERSONAL_ONLY", "BOTH")
        eff_include_company = bool(include_company_cases) and eff_ref_mode in ("COMPANY_ONLY", "BOTH")
        personal_cases = self.store.list_personal_cases(profile_id=profile_id, only_active=True) if use_personal else []
        customer_names = {c["customer_id"]: c["name"] for c in self.store.list_customers(profile_id=profile_id)}

        # Decide historical company source: prefer isolated V3 SQLite DB unless 'legacy' requested
        hstore = self._get_v3_hist_store() if eff_include_company else None
        hist_stats = hstore.get_stats() if hstore is not None else {"eligible_cases": 0}
        use_v3_hist = bool(
            eff_include_company
            and company_source in ("auto", "v3_historical")
            and hstore is not None
            and hist_stats.get("eligible_cases", 0) > 0
        )
        company_cases = [] if (not eff_include_company or use_v3_hist) else self._get_company_cases()
        fit_map = fit_functions or {}
        sim_scores = dict(similar_drawing_scores or {})

        # Normalize ordered similar drawings list (keep all with sim >= 0.35; locked reference drawing at rank 0)
        ranked_list: list[tuple[str, float, bool]] = []
        seen_stems: set[str] = set()
        if ranked_similar_drawings:
            for df_r, sim_r, locked_r in ranked_similar_drawings:
                df_clean = str(df_r or "").strip()
                sim_val = float(sim_r or 0.0)
                if not df_clean or (not locked_r and sim_val < 0.35):
                    continue
                st_l = Path(df_clean).stem.lower()
                if st_l in seen_stems:
                    continue
                seen_stems.add(st_l)
                ranked_list.append((df_clean, sim_val, bool(locked_r)))
        else:
            ref_clean = str(reference_drawing_file or "").strip()
            if ref_clean:
                ref_stem = Path(ref_clean).stem
                base_sim = max(float(sim_scores.get(ref_clean, 0.0)), float(sim_scores.get(ref_stem, 0.0)), 0.95)
                ranked_list.append((ref_clean, base_sim, True))
                seen_stems.add(ref_stem.lower())
            # Prefer .dxf entries over bare stems when reconstructing from sim_scores
            sorted_keys = sorted(
                sim_scores.items(),
                key=lambda kv: (-float(kv[1]), 0 if str(kv[0]).lower().endswith(".dxf") else 1, str(kv[0])),
            )
            for k_dwg, v_sim in sorted_keys:
                sv = float(v_sim or 0.0)
                if sv < 0.35:
                    continue
                st_l = Path(str(k_dwg)).stem.lower()
                if st_l in seen_stems:
                    continue
                seen_stems.add(st_l)
                ranked_list.append((str(k_dwg), sv, False))

        # Ensure sim_scores has both full filename and stem for every ranked drawing
        for df_r, sim_r, _locked_r in ranked_list:
            st_r = Path(df_r).stem
            sim_scores[df_r] = max(float(sim_scores.get(df_r, 0.0)), sim_r)
            sim_scores[st_r] = max(float(sim_scores.get(st_r, 0.0)), sim_r)

        # Preload ALL extracted dimensions (INCLUDING mode='NONE' general tolerance!) for Top-3 similar/locked drawings
        preloaded_top_drawings: list[dict[str, Any]] = []
        if use_v3_hist and hstore is not None and ranked_list:
            for df_r, sim_r, locked_r in ranked_list[:3]:
                try:
                    d_meta, d_cases = hstore.get_drawing_cases(
                        df_r, only_eligible=False, include_general_tol=True, include_reference=False
                    )
                except Exception:
                    d_meta, d_cases = None, []
                if d_meta is not None and d_cases:
                    actual_df = str(d_meta.get("drawing_file") or df_r)
                    actual_stem = Path(actual_df).stem
                    sim_scores[actual_df] = max(float(sim_scores.get(actual_df, 0.0)), sim_r)
                    sim_scores[actual_stem] = max(float(sim_scores.get(actual_stem, 0.0)), sim_r)
                    preloaded_top_drawings.append({
                        "drawing_file": actual_df,
                        "drawing_stem": actual_stem,
                        "similarity": sim_r,
                        "is_user_locked": locked_r,
                        "meta": d_meta,
                        "cases": d_cases,
                    })

        active_ref_drawing = (
            preloaded_top_drawings[0]
            if (
                preloaded_top_drawings
                and (preloaded_top_drawings[0]["is_user_locked"] or preloaded_top_drawings[0]["similarity"] >= 0.60)
            )
            else None
        )

        recommendations: dict[str, dict[str, Any]] = {}
        for intent in intents:
            iid = str(intent["intent_id"])
            fit_fn = str(fit_map.get(iid) or "AUTO")
            rec = self._recommend_one(
                intent=intent,
                part_family=part_family,
                customer_id=customer_id,
                customer_names=customer_names,
                material_process=material_process,
                fit_function=fit_fn,
                personal_cases=personal_cases,
                company_cases=company_cases,
                v3_hist_store=hstore if use_v3_hist else None,
                display_format=display_format,
                similar_drawing_scores=sim_scores,
                active_ref_drawing=active_ref_drawing,
                preloaded_top_drawings=preloaded_top_drawings,
            )
            recommendations[iid] = rec

        return {
            "engine_version": "v3_native_personalized_tolerance",
            "profile_id": profile_id,
            "customer_id": customer_id,
            "material_process": material_process,
            "tolerance_display_format": display_format,
            "personal_case_count": len(personal_cases),
            "company_source_used": "v3_historical" if use_v3_hist else ("legacy" if include_company_cases else "disabled"),
            "company_eligible_case_count": int(hist_stats.get("eligible_cases", 0)) if use_v3_hist else len(company_cases),
            "historical_db_stats": hist_stats if use_v3_hist else None,
            "twin_drawings_considered": len(ranked_list),
            "active_reference_drawing": active_ref_drawing["drawing_file"] if active_ref_drawing else None,
            "recommendations": recommendations,
        }

    def _recommend_one(
        self,
        *,
        intent: dict[str, Any],
        part_family: str,
        customer_id: str | None,
        customer_names: dict[str, str],
        material_process: str,
        fit_function: str,
        personal_cases: Sequence[dict[str, Any]],
        company_cases: Sequence[Any],
        v3_hist_store: HistoricalToleranceStoreV3 | None,
        display_format: str,
        similar_drawing_scores: dict[str, float] | None = None,
        active_ref_drawing: dict[str, Any] | None = None,
        preloaded_top_drawings: Sequence[dict[str, Any]] = (),
    ) -> dict[str, Any]:
        iid = str(intent["intent_id"])
        dim_type = str(intent.get("dim_type") or "").upper()
        role = str(intent.get("measurement_role") or "").upper()
        nominal = float(intent.get("nominal_value") or 0.0)
        ver = intent.get("verification") or {}

        # Guard: never emit tolerance on unverified geometry or unsupported angle/chamfer unless personal case exists
        if ver.get("status") != "AUTO_VERIFIED" or nominal <= 0.0:
            return {
                "intent_id": iid,
                "recommended_mode": "NONE",
                "tolerance_config": {"mode": "NONE"},
                "tolerance_str": "",
                "tier_level": "NOT_APPLICABLE",
                "decision_status": "BLOCKED_UNVERIFIED",
                "confidence": 0.0,
                "reasoning": "幾何驗證未通過，禁止自動建議公差",
                "alternatives": [],
                "reference_cases": [],
            }

        # Score all personal + company candidates using 5-layer priority ranking
        scored: list[dict[str, Any]] = []
        for pc in personal_cases:
            if str(pc["dim_type"]).upper() != dim_type:
                continue
            nom_diff = abs(float(pc["nominal_value"]) - nominal)
            nom_tol = max(0.5, nominal * 0.12)
            if nom_diff > nom_tol:
                continue
            nom_sim = max(0.0, 1.0 - nom_diff / nom_tol)
            role_match = 1.0 if str(pc["measurement_role"]).upper() == role else (0.55 if (dim_type == "DIAMETER" and ("INNER" in role) == ("INNER" in str(pc["measurement_role"]).upper())) else 0.0)
            if role_match <= 0.0:
                continue

            # Layer 1: Scope priority (same customer > other personal > company)
            same_customer = bool(customer_id and pc.get("customer_id") == customer_id)
            scope_score = 0.34 if same_customer else 0.20
            # Layer 2: Material/process & part family
            mat_score = 0.16 if (material_process != "UNSPECIFIED" and pc.get("material_process") == material_process) else (0.08 if pc.get("material_process") == "UNSPECIFIED" else 0.0)
            fam_score = 0.10 if pc.get("part_family") == part_family else 0.0
            # Layer 3: Geometry & role similarity
            geom_score = 0.28 * (0.5 * nom_sim + 0.5 * role_match)
            # Layer 4: Personal adoption frequency & recency
            adopt_cnt = int(pc.get("adopted_count") or 1)
            habit_score = min(0.08, 0.03 * math.log1p(adopt_cnt)) + _recency_bonus(pc.get("last_used_at"))

            total_score = min(1.0, scope_score + mat_score + fam_score + geom_score + habit_score)
            scored.append({
                "source": "PERSONAL_SAME_CUSTOMER" if same_customer else "PERSONAL_OTHER",
                "case_id": pc["case_id"],
                "part_name": pc["part_name"],
                "drawing_ref": pc.get("source_drawing") or pc["part_name"],
                "render_id": pc.get("render_id") or "",
                "customer_name": customer_names.get(pc.get("customer_id") or "", "個人通用"),
                "material_process": pc.get("material_process"),
                "fit_function": pc.get("fit_function"),
                "nominal_value": float(pc["nominal_value"]),
                "adopted_count": adopt_cnt,
                "score": round(total_score, 4),
                "tolerance_config": pc["tolerance_config"],
                "tolerance_str": format_tolerance_value(pc["tolerance_config"], display_format=display_format),
            })

        # Layer 5A: Isolated V3 Intelligent Historical SQLite Corpus (auto-judged 3D AAG + 2D Geometry)
        has_personal_same_cust = any(
            c["source"] == "PERSONAL_SAME_CUSTOMER" and float(c["score"]) >= 0.85 for c in scored
        )
        if v3_hist_store is not None:
            target_roles = _target_hist_roles(dim_type, role)

            # GAP-16 Direct Active / Top-1 Reference Drawing Match (Case A explicit tol & Case B general tol)
            if active_ref_drawing is not None and not has_personal_same_cust:
                ref_df = str(active_ref_drawing["drawing_file"])
                ref_stem = str(active_ref_drawing["drawing_stem"])
                ref_sim = float(active_ref_drawing["similarity"])
                ref_locked = bool(active_ref_drawing["is_user_locked"])
                ref_meta = active_ref_drawing.get("meta") or {}
                direct_row = self._match_intent_to_ref_cases(
                    dim_type=dim_type,
                    role=role,
                    nominal=nominal,
                    target_roles=target_roles,
                    ref_cases=active_ref_drawing.get("cases") or (),
                )
                if direct_row is not None:
                    c_nom_d = float(direct_row.get("nominal_value") or nominal)
                    c_tol_d = _hist_row_to_tol_config(direct_row)
                    is_explicit_d = (
                        bool(direct_row.get("is_explicit_tol"))
                        and str(direct_row.get("tol_mode") or "NONE").upper() != "NONE"
                        and c_tol_d.get("mode") not in (None, "NONE")
                    )
                    title_raw_d = str(ref_meta.get("title_raw") or direct_row.get("title_raw") or "")
                    title_suffix_d = f" ({title_raw_d})" if title_raw_d else ""
                    h_role_d = str(direct_row.get("feature_role") or "")
                    h_fam_d = str(direct_row.get("part_family") or ref_meta.get("part_family") or "GENERAL").upper()
                    h_mat_d = str(direct_row.get("material_process") or ref_meta.get("material_process") or "UNKNOWN").upper()
                    tier_code_d = str(direct_row.get("evidence_tier") or "AUTO_2D_HIGH")
                    lock_prefix = "已鎖定參考原圖" if ref_locked else f"Top-1 相似原圖 {int(round(ref_sim * 100))}%"

                    if not is_explicit_d:
                        # Case B: Reference drawing explicitly leaves this dimension as general tolerance (mode='NONE').
                        # Preserve general tolerance; NEVER let unrelated drawings overwrite it!
                        conf_gen = round(max(0.86, min(0.97, 0.85 + 0.11 * ref_sim)), 4)
                        ev_list_gen = [
                            f"{lock_prefix} {ref_df} 對應尺寸 {c_nom_d:.2f} 採一般公差（保留原圖一般公差）"
                        ]
                        gen_ref_case = {
                            "source": "V3_HIST_REF_GENERAL",
                            "case_id": str(direct_row.get("case_id") or ""),
                            "part_name": f"{ref_stem}{title_suffix_d}",
                            "drawing_ref": ref_stem,
                            "drawing_file": ref_df,
                            "source_drawing": ref_df,
                            "render_id": "",
                            "customer_name": f"{lock_prefix} · 確認一般公差",
                            "material_process": h_mat_d,
                            "fit_function": h_role_d,
                            "evidence_tier": tier_code_d,
                            "feature_role": h_role_d,
                            "part_family": h_fam_d,
                            "is_cross_family": False,
                            "is_similar_drawing_match": True,
                            "similar_drawing_score": round(ref_sim, 3),
                            "is_general_tolerance_confirmed": True,
                            "is_critical_cpk": False,
                            "cpk_marker": "",
                            "evidence": ev_list_gen,
                            "nominal_value": c_nom_d,
                            "adopted_count": 1,
                            "score": conf_gen,
                            "tolerance_config": {"mode": "NONE"},
                            "tolerance_str": "一般公差",
                        }
                        return {
                            "intent_id": iid,
                            "recommended_mode": "NONE",
                            "tolerance_config": {"mode": "NONE"},
                            "tolerance_str": "一般公差",
                            "source_drawing": ref_df,
                            "matched_reference_drawing": ref_df,
                            "is_general_tolerance_confirmed": True,
                            "tier_level": "TIER_1_REF_GENERAL_TOL",
                            "decision_status": "REFERENCE_GENERAL_TOLERANCE",
                            "confidence": conf_gen,
                            "reasoning": (
                                f"{lock_prefix}（{ref_stem}{title_suffix_d}）於對應尺寸 {c_nom_d:.2f} mm "
                                "未標註特殊公差，確認保留一般公差。"
                            ),
                            "evidence": ev_list_gen,
                            "alternatives": [],
                            "reference_cases": [gen_ref_case],
                            "historical_clues": [],
                        }

                    # Case A: Reference drawing has an EXPLICIT tolerance on this matched dimension!
                    conf_exp = round(max(0.89, min(0.98, 0.87 + 0.10 * ref_sim)), 4)
                    tol_str_d = format_tolerance_value(c_tol_d, display_format=display_format)
                    ev_list_exp = [
                        f"{lock_prefix} {ref_df} 直接命中對應特徵 {c_nom_d:.2f}（{tol_str_d}）"
                    ] + list(direct_row.get("evidence") or [])
                    direct_ref_case = {
                        "source": "V3_HIST_TWIN",
                        "case_id": str(direct_row.get("case_id") or ""),
                        "part_name": f"{ref_stem}{title_suffix_d}",
                        "drawing_ref": ref_stem,
                        "drawing_file": ref_df,
                        "source_drawing": ref_df,
                        "render_id": "",
                        "customer_name": f"{lock_prefix} 直接命中",
                        "material_process": h_mat_d,
                        "fit_function": h_role_d,
                        "evidence_tier": tier_code_d,
                        "feature_role": h_role_d,
                        "part_family": h_fam_d,
                        "is_cross_family": False,
                        "is_similar_drawing_match": True,
                        "similar_drawing_score": round(ref_sim, 3),
                        "is_general_tolerance_confirmed": False,
                        "is_critical_cpk": bool(direct_row.get("is_critical_cpk")),
                        "cpk_marker": str(direct_row.get("cpk_marker") or ""),
                        "evidence": ev_list_exp,
                        "nominal_value": c_nom_d,
                        "adopted_count": 1,
                        "score": conf_exp,
                        "tolerance_config": c_tol_d,
                        "tolerance_str": tol_str_d,
                    }
                    # Collect up to 2 secondary reference cases from remaining preloaded Top-3 similar drawings
                    sec_refs: list[dict[str, Any]] = [direct_ref_case]
                    for other_d in preloaded_top_drawings[1:]:
                        if len(sec_refs) >= 3:
                            break
                        o_row = self._match_intent_to_ref_cases(
                            dim_type=dim_type,
                            role=role,
                            nominal=nominal,
                            target_roles=target_roles,
                            ref_cases=other_d.get("cases") or (),
                        )
                        if o_row is None:
                            continue
                        o_tol = _hist_row_to_tol_config(o_row)
                        if o_tol.get("mode") in (None, "NONE"):
                            continue
                        o_df = str(other_d["drawing_file"])
                        o_stem = str(other_d["drawing_stem"])
                        o_sim = float(other_d["similarity"])
                        o_title = str((other_d.get("meta") or {}).get("title_raw") or "")
                        o_tstr = format_tolerance_value(o_tol, display_format=display_format)
                        sec_refs.append({
                            "source": "V3_HIST_TWIN",
                            "case_id": str(o_row.get("case_id") or ""),
                            "part_name": f"{o_stem}" + (f" ({o_title})" if o_title else ""),
                            "drawing_ref": o_stem,
                            "drawing_file": o_df,
                            "source_drawing": o_df,
                            "render_id": "",
                            "customer_name": f"相似原圖 {int(round(o_sim * 100))}% 佐證",
                            "material_process": str(o_row.get("material_process") or "UNKNOWN").upper(),
                            "fit_function": str(o_row.get("feature_role") or ""),
                            "evidence_tier": str(o_row.get("evidence_tier") or "AUTO_2D_HIGH"),
                            "feature_role": str(o_row.get("feature_role") or ""),
                            "part_family": str(o_row.get("part_family") or "GENERAL").upper(),
                            "is_cross_family": False,
                            "is_similar_drawing_match": True,
                            "similar_drawing_score": round(o_sim, 3),
                            "is_critical_cpk": bool(o_row.get("is_critical_cpk")),
                            "cpk_marker": str(o_row.get("cpk_marker") or ""),
                            "evidence": list(o_row.get("evidence") or []),
                            "nominal_value": float(o_row.get("nominal_value") or nominal),
                            "adopted_count": 1,
                            "score": round(min(0.92, 0.68 + 0.22 * o_sim), 4),
                            "tolerance_config": o_tol,
                            "tolerance_str": o_tstr,
                        })
                    alt_list = [
                        {
                            "tolerance_config": direct_ref_case["tolerance_config"],
                            "tolerance_str": direct_ref_case["tolerance_str"],
                            "top_score": direct_ref_case["score"],
                            "source": direct_ref_case["source"],
                            "customer_name": direct_ref_case["customer_name"],
                            "part_name": direct_ref_case["part_name"],
                            "drawing_ref": ref_stem,
                            "source_drawing": ref_df,
                            "render_id": "",
                            "adopted_count": 1,
                            "case_ids": [direct_ref_case["case_id"]],
                        }
                    ]
                    return {
                        "intent_id": iid,
                        "recommended_mode": c_tol_d["mode"],
                        "tolerance_config": c_tol_d,
                        "tolerance_str": tol_str_d,
                        "source_drawing": ref_df,
                        "matched_reference_drawing": ref_df,
                        "is_general_tolerance_confirmed": False,
                        "tier_level": "TIER_1_COMPANY_RAG",
                        "decision_status": "EVIDENCE_SUPPORTED",
                        "confidence": conf_exp,
                        "reasoning": (
                            f"直接命中{lock_prefix}（{ref_stem}{title_suffix_d}）對應尺寸 {c_nom_d:.2f} mm："
                            f"{tol_str_d}"
                        ),
                        "evidence": ev_list_exp,
                        "alternatives": alt_list,
                        "reference_cases": sec_refs,
                        "historical_clues": [],
                    }

            # Fallback / Non-Direct Match: continuous similarity weighting across Top-5 similar drawings (>= 0.35)
            target_mats = _UI_MAT_TO_HIST_MAT.get(material_process, set())
            pf_upper = str(part_family or "GENERAL").upper()
            compat_fams = _V3_FAMILY_TO_HIST_FAMILIES.get(pf_upper, set())
            exclude_fams = sorted(_ISOLATED_HIST_FAMILIES - compat_fams) if compat_fams else []
            sim_map = similar_drawing_scores or {}
            max_ctx_sim = max((float(v) for v in sim_map.values()), default=0.0)
            has_similar_context = max_ctx_sim >= 0.45
            prefer_dwgs = [
                k for k, v in sorted(sim_map.items(), key=lambda kv: -float(kv[1]))
                if k.lower().endswith(".dxf") and float(v) >= 0.35
            ]

            hist_rows = v3_hist_store.query_eligible_cases(
                roles=target_roles,
                nominal=nominal,
                nominal_ratio=0.22,
                part_families=sorted(compat_fams) if compat_fams else None,
                part_family=pf_upper,
                exclude_families=exclude_fams or None,
                prefer_drawings=prefer_dwgs or None,
                prefer_materials=sorted(target_mats) if target_mats else None,
                include_medium=True,
                limit=150,
            )
            # Also merge explicit-tolerance rows from preloaded Top-3 similar drawings so compatible
            # roles on similar drawings are never dropped by SQL role/limit filtering!
            if preloaded_top_drawings:
                existing_cids = {str(r.get("case_id") or "") for r in hist_rows}
                injected_rows: list[dict[str, Any]] = []
                for p_dwg in preloaded_top_drawings:
                    p_meta = p_dwg.get("meta") or {}
                    for pc_row in p_dwg.get("cases") or ():
                        cid_p = str(pc_row.get("case_id") or "")
                        if cid_p and cid_p in existing_cids:
                            continue
                        if bool(pc_row.get("is_reference")) or not bool(pc_row.get("is_explicit_tol")):
                            continue
                        if str(pc_row.get("tol_mode") or "NONE").upper() == "NONE":
                            continue
                        c_dt_p = self._cat_to_v3_dim_type(
                            str(pc_row.get("dimension_category") or pc_row.get("dim_type") or "LINEAR")
                        )
                        if c_dt_p != dim_type:
                            continue
                        c_nom_p = float(pc_row.get("nominal_value") or 0.0)
                        if c_nom_p <= 0.0 or abs(c_nom_p - nominal) > max(0.5, nominal * 0.16):
                            continue
                        merged_row = dict(pc_row)
                        merged_row.setdefault("drawing_file", p_dwg["drawing_file"])
                        merged_row.setdefault("title_raw", p_meta.get("title_raw") or "")
                        merged_row.setdefault("part_family", p_meta.get("part_family") or "GENERAL")
                        merged_row.setdefault("material_process", p_meta.get("material_process") or "UNKNOWN")
                        injected_rows.append(merged_row)
                        if cid_p:
                            existing_cids.add(cid_p)
                if injected_rows:
                    hist_rows = injected_rows + list(hist_rows)

            cur_bucket = _nominal_size_bucket(dim_type, nominal)
            seen_hist_keys: set[tuple[str, str]] = set()
            for hr in hist_rows:
                c_nom = float(hr.get("nominal_value") or 0.0)
                if c_nom <= 0.0:
                    continue
                nom_diff = abs(c_nom - nominal)
                nom_tol = max(0.5, nominal * 0.16)
                if nom_diff > nom_tol:
                    continue
                c_tol = _hist_row_to_tol_config(hr)
                if c_tol.get("mode") in (None, "NONE"):
                    continue
                dfile = str(hr.get("drawing_file") or "")
                dref = dfile.rsplit(".", 1)[0] if dfile.lower().endswith((".dxf", ".svg", ".pdf", ".png")) else dfile
                tol_str = format_tolerance_value(c_tol, display_format=display_format)
                dedup_k = (dref, tol_str)
                if dedup_k in seen_hist_keys:
                    continue
                seen_hist_keys.add(dedup_k)

                nom_sim = max(0.0, 1.0 - nom_diff / nom_tol)
                h_role = str(hr.get("feature_role") or "")
                role_rank = target_roles.index(h_role) if h_role in target_roles else len(target_roles)
                role_bonus = 0.08 if role_rank == 0 else (0.04 if role_rank == 1 else 0.01)

                h_fam = str(hr.get("part_family") or "GENERAL").upper()
                if compat_fams:
                    fam_match = h_fam in compat_fams
                else:
                    fam_match = (h_fam == pf_upper) or (h_fam in pf_upper and h_fam != "GENERAL")
                is_cross_family = bool(compat_fams and not fam_match)
                fam_bonus = 0.10 if fam_match else (-0.14 if is_cross_family else 0.0)

                h_mat = str(hr.get("material_process") or "UNKNOWN").upper()
                if target_mats:
                    if h_mat in target_mats:
                        mat_bonus = 0.08
                    elif h_mat != "UNKNOWN":
                        mat_bonus = -0.08
                    else:
                        mat_bonus = 0.0
                else:
                    mat_bonus = 0.0
                bucket_match = (_nominal_size_bucket(dim_type, c_nom) == cur_bucket)
                bucket_bonus = 0.03 if bucket_match else -0.04
                tier_code = str(hr.get("evidence_tier") or "AUTO_2D_MEDIUM")
                cpk_bonus = 0.03 if hr.get("is_critical_cpk") else 0.0

                # GAP-16 Continuous similarity weighting proportional to (sim ** 2):
                # Drawings appearing in the "相似歷史圖面" list (sim >= 0.35) strongly outrank
                # unrelated random drawings; VERIFIED_3D_AAG on an unrelated drawing can NEVER
                # outvote a Top-1..Top-5 similar drawing!
                sim_score = max(float(sim_map.get(dfile, 0.0)), float(sim_map.get(dref, 0.0)))
                is_similar_match = bool(sim_score >= 0.35 and not is_cross_family)
                exact_nom = nom_diff <= max(0.30, nominal * 0.025)
                if is_similar_match:
                    sim_bonus = 0.30 * (sim_score ** 2) + (0.06 if (exact_nom and sim_score >= 0.50) else 0.0)
                    tier_bonus = 0.06 if tier_code == "VERIFIED_3D_AAG" else (0.04 if tier_code == "AUTO_2D_HIGH" else 0.01)
                else:
                    sim_bonus = 0.0
                    # Dampen tier_bonus on unrelated drawings when similar drawings exist in context
                    if has_similar_context:
                        tier_bonus = 0.04 if tier_code == "VERIFIED_3D_AAG" else (0.02 if tier_code == "AUTO_2D_HIGH" else 0.0)
                    else:
                        tier_bonus = 0.10 if tier_code == "VERIFIED_3D_AAG" else (0.06 if tier_code == "AUTO_2D_HIGH" else 0.01)

                if is_similar_match:
                    cap = 0.95
                elif is_cross_family:
                    cap = 0.70
                elif has_similar_context:
                    cap = 0.78
                else:
                    cap = 0.85

                raw_score = 0.40 + 0.25 * nom_sim + role_bonus + fam_bonus + mat_bonus + bucket_bonus + tier_bonus + cpk_bonus + sim_bonus
                score = round(max(0.10, min(cap, raw_score)), 4)

                tier_label = (
                    "V3 3D-AAG 核實"
                    if tier_code == "VERIFIED_3D_AAG"
                    else ("V3 2D 智能高信度" if tier_code == "AUTO_2D_HIGH" else "V3 2D 幾何推論")
                )
                if is_similar_match:
                    display_label = f"相似原圖 {int(round(sim_score * 100))}% 命中 · {tier_label}"
                elif is_cross_family:
                    display_label = f"{tier_label} · 跨家族參考"
                else:
                    display_label = tier_label
                title_suffix = f" ({hr['title_raw']})" if hr.get("title_raw") else ""
                scored.append({
                    "source": "V3_HIST_TWIN" if is_similar_match else f"V3_HIST_{tier_code}",
                    "case_id": str(hr["case_id"]),
                    "part_name": f"{dref}{title_suffix}",
                    "drawing_ref": dref,
                    "drawing_file": dfile or dref,
                    "source_drawing": dfile or dref,
                    "render_id": "",
                    "customer_name": display_label,
                    "material_process": h_mat,
                    "fit_function": h_role,
                    "evidence_tier": tier_code,
                    "feature_role": h_role,
                    "part_family": h_fam,
                    "is_cross_family": is_cross_family,
                    "is_similar_drawing_match": is_similar_match,
                    "similar_drawing_score": round(sim_score, 3) if is_similar_match else 0.0,
                    "is_critical_cpk": bool(hr.get("is_critical_cpk")),
                    "cpk_marker": str(hr.get("cpk_marker") or ""),
                    "evidence": list(hr.get("evidence") or []),
                    "nominal_value": c_nom,
                    "adopted_count": 1,
                    "score": score,
                    "tolerance_config": c_tol,
                    "tolerance_str": tol_str,
                })
        else:
            # Layer 5B: Legacy Company read-only verified cases fallback (A/B mode or unit tests)
            for cc in company_cases:
                c_dims = getattr(cc, "nominal_dimensions", {}) or {}
                c_nom = float(c_dims.get("diameter") or c_dims.get("length") or c_dims.get("width") or 0.0)
                if c_nom <= 0.0:
                    continue
                c_is_diam = "diameter" in c_dims and c_dims.get("diameter") is not None
                if (dim_type == "DIAMETER") != c_is_diam:
                    continue
                nom_diff = abs(c_nom - nominal)
                nom_tol = max(0.5, nominal * 0.12)
                if nom_diff > nom_tol:
                    continue
                nom_sim = max(0.0, 1.0 - nom_diff / nom_tol)
                c_tol = getattr(cc, "tolerance_config", None) or {"mode": "NONE"}
                if c_tol.get("mode") in (None, "NONE"):
                    continue
                fam_match = 0.08 if str(getattr(cc, "part_type", "")).upper() in part_family else 0.0
                score = round(0.45 + 0.30 * nom_sim + fam_match, 4)
                smeta = getattr(cc, "source_metadata", {}) or {}
                raw_cid = str(getattr(cc, "case_id", ""))
                dref_raw = str(
                    smeta.get("drawing_file")
                    or getattr(cc, "evidence_source", "")
                    or smeta.get("source_drawing")
                    or smeta.get("drawing_no")
                    or smeta.get("part_id")
                    or ""
                ).strip()
                if dref_raw.lower().endswith((".dxf", ".svg", ".pdf", ".png")):
                    dref_raw = dref_raw.rsplit(".", 1)[0]
                if not dref_raw and raw_cid.startswith("HIST"):
                    parts = raw_cid.split("_")
                    if len(parts) >= 2:
                        dref_raw = parts[1]
                dref = dref_raw or raw_cid
                scored.append({
                    "source": "COMPANY_VERIFIED",
                    "case_id": raw_cid,
                    "part_name": dref,
                    "drawing_ref": dref,
                    "render_id": "",
                    "customer_name": "公司驗證庫 (Legacy)",
                    "material_process": "COMPANY_ARCHIVE",
                    "fit_function": "HISTORICAL",
                    "nominal_value": c_nom,
                    "adopted_count": 1,
                    "score": score,
                    "tolerance_config": c_tol,
                    "tolerance_str": format_tolerance_value(c_tol, display_format=display_format),
                })

        scored.sort(key=lambda item: (-item["score"], -item["adopted_count"]))
        reference_cases = scored[:3]
        # In V3 Historical Intelligence mode, historical drawings are automatically classified
        # by 3D AAG + 2D Geometry — no manual "Promote to GOLD" clues needed!
        historical_clues = (
            self._search_historical_clues(
                dim_type=dim_type, nominal=nominal, part_family=part_family, display_format=display_format, limit=3
            )
            if (v3_hist_store is None and company_cases)
            else []
        )

        # Evaluate top evidence candidates (score >= 0.72, or >= 0.66 for similar-drawing hits)
        strong = [
            c for c in scored
            if c["score"] >= 0.72 or (c.get("is_similar_drawing_match") and c["score"] >= 0.66)
        ]
        if strong:
            has_any_similar_strong = any(bool(c.get("is_similar_drawing_match")) for c in strong)
            # Group by tolerance signature to detect conflicts safely
            groups: dict[str, list[dict[str, Any]]] = {}
            for c in strong:
                sig = _tol_signature(c["tolerance_config"])
                groups.setdefault(sig, []).append(c)

            personal_style_pref: str | None = None
            cur_bucket_pref = _nominal_size_bucket(dim_type, nominal)
            style_votes: dict[str, int] = {}
            for pc in personal_cases:
                if str(pc.get("dim_type") or "").upper() != dim_type:
                    continue
                if str(pc.get("part_family") or "").upper() != str(part_family or "").upper():
                    continue
                if _nominal_size_bucket(dim_type, float(pc.get("nominal_value") or 0.0)) != cur_bucket_pref:
                    continue
                pc_mode = str((pc.get("tolerance_config") or {}).get("mode") or "").upper()
                if pc_mode in ("SYMMETRIC", "ASYMMETRIC", "CUSTOM_LIMITS"):
                    tc_p = pc.get("tolerance_config") or {}
                    u_p, l_p = tc_p.get("upper_dev"), tc_p.get("lower_dev")
                    st_tag = "SYM" if (u_p is not None and l_p is not None and abs(float(u_p) + float(l_p)) < 1e-6) else "ASYM"
                    w_p = 3 if (customer_id and pc.get("customer_id") == customer_id) else 1
                    style_votes[st_tag] = style_votes.get(st_tag, 0) + w_p * int(pc.get("adopted_count") or 1)
            if style_votes:
                personal_style_pref = max(style_votes.items(), key=lambda kv: kv[1])[0]

            def _group_rank_key(g: list[dict[str, Any]]) -> tuple[int, float, int]:
                best_x = max(g, key=lambda x: x["score"])
                best_s = float(best_x["score"])
                is_pers_cust = any(x["source"] == "PERSONAL_SAME_CUSTOMER" for x in g)
                is_pers_any = any(x["source"].startswith("PERSONAL") for x in g)
                tier_pri = 2 if is_pers_cust else (1 if is_pers_any else 0)
                if tier_pri > 0:
                    return (tier_pri, best_s, sum(int(x["adopted_count"]) for x in g))
                # Continuous similarity-weighted group ranking:
                # Groups supported by Top-1..Top-5 similar drawings outrank unrelated DB swarms!
                best_sim = max((float(x.get("similar_drawing_score") or 0.0) for x in g), default=0.0)
                sim_group_bonus = 0.16 * (best_sim ** 2)
                support_w = sum(
                    max(0.12, float(x["score"]) - 0.55)
                    * (
                        (2.5 * (float(x.get("similar_drawing_score") or 0.0) ** 2) + 0.5)
                        if x.get("is_similar_drawing_match")
                        else (0.35 if has_any_similar_strong else 1.0)
                    )
                    for x in g
                )
                consensus_bonus = min(0.12, 0.048 * math.log1p(max(0.0, support_w - 0.30)))
                style_bonus = 0.0
                if personal_style_pref:
                    tc0 = best_x.get("tolerance_config") or {}
                    u0, l0 = tc0.get("upper_dev"), tc0.get("lower_dev")
                    if u0 is not None and l0 is not None:
                        g_tag = "SYM" if abs(float(u0) + float(l0)) < 1e-6 else "ASYM"
                        if g_tag == personal_style_pref:
                            style_bonus = 0.04
                return (0, round(best_s + sim_group_bonus + consensus_bonus + style_bonus, 4), len(g))

            ranked_groups = sorted(groups.values(), key=_group_rank_key, reverse=True)
            top_group = ranked_groups[0]
            top_case = top_group[0]
            # Ensure reference_cases[0] aligns with the winning top_case
            top_cid = top_case.get("case_id")
            ordered_refs = [top_case] + [r for r in reference_cases if r.get("case_id") != top_cid]
            reference_cases = ordered_refs[:3]

            # Detect whether another distinct tolerance is competitive:
            if top_case["source"] == "PERSONAL_SAME_CUSTOMER":
                competing = [
                    g for g in ranked_groups[1:]
                    if g[0]["source"].startswith("PERSONAL") and (top_case["score"] - g[0]["score"]) <= 0.18
                ]
            elif top_case.get("is_similar_drawing_match") and float(top_case.get("similar_drawing_score") or 0.0) >= 0.60:
                competing = [
                    g for g in ranked_groups[1:]
                    if (g[0]["source"].startswith("PERSONAL") or g[0].get("is_similar_drawing_match"))
                    and (top_case["score"] - g[0]["score"]) <= 0.12
                ]
            else:
                competing = [g for g in ranked_groups[1:] if (top_case["score"] - g[0]["score"]) <= 0.18]
            alternatives = [
                {
                    "tolerance_config": g[0]["tolerance_config"],
                    "tolerance_str": g[0]["tolerance_str"],
                    "top_score": g[0]["score"],
                    "source": g[0]["source"],
                    "customer_name": g[0]["customer_name"],
                    "part_name": g[0]["part_name"],
                    "drawing_ref": g[0].get("drawing_ref") or g[0]["part_name"],
                    "source_drawing": g[0].get("source_drawing") or g[0].get("drawing_file") or g[0].get("drawing_ref") or g[0]["part_name"],
                    "render_id": g[0].get("render_id") or "",
                    "adopted_count": sum(x["adopted_count"] for x in g),
                    "case_ids": [x["case_id"] for x in g],
                }
                for g in ranked_groups
            ]
            top_src_dwg = str(
                top_case.get("source_drawing") or top_case.get("drawing_file") or top_case.get("drawing_ref") or ""
            )

            if competing:
                return {
                    "intent_id": iid,
                    "recommended_mode": top_case["tolerance_config"]["mode"],
                    "tolerance_config": top_case["tolerance_config"],
                    "tolerance_str": top_case["tolerance_str"],
                    "source_drawing": top_src_dwg,
                    "matched_reference_drawing": top_src_dwg if top_case.get("is_similar_drawing_match") else None,
                    "is_general_tolerance_confirmed": False,
                    "tier_level": "TIER_1_CONFLICT_RANKED",
                    "decision_status": "CONFLICT_REVIEW_SWITCHABLE",
                    "confidence": top_case["score"],
                    "reasoning": (
                        f"找到 {len(ranked_groups)} 組互斥歷史公差，已依個人化優先權（{top_case['customer_name']} · "
                        f"{top_case['part_name']} · 採用 {top_case['adopted_count']} 次）排第 1，請確認或一鍵切換。"
                    ),
                    "evidence": list(top_case.get("evidence") or []),
                    "alternatives": alternatives,
                    "reference_cases": reference_cases,
                    "historical_clues": historical_clues,
                }

            tier = "TIER_1_PERSONAL_EXACT" if top_case["source"].startswith("PERSONAL") else "TIER_1_COMPANY_RAG"
            return {
                "intent_id": iid,
                "recommended_mode": top_case["tolerance_config"]["mode"],
                "tolerance_config": top_case["tolerance_config"],
                "tolerance_str": top_case["tolerance_str"],
                "source_drawing": top_src_dwg,
                "matched_reference_drawing": top_src_dwg if top_case.get("is_similar_drawing_match") else None,
                "is_general_tolerance_confirmed": False,
                "tier_level": tier,
                "decision_status": "EVIDENCE_SUPPORTED",
                "confidence": top_case["score"],
                "reasoning": (
                    f"命中歷史一致依據（{top_case['customer_name']} · {top_case['part_name']} · "
                    f"已採用 {sum(x['adopted_count'] for x in top_group)} 次）"
                ),
                "evidence": list(top_case.get("evidence") or []),
                "alternatives": alternatives,
                "reference_cases": reference_cases,
                "historical_clues": historical_clues,
            }

        # Fallback to deterministic ISO 286 / material process context + always attach Top 3 references!
        iso_res = _iso_context_recommendation(intent, material_process, fit_function)
        if iso_res is not None:
            tol_cfg, tier, reason = iso_res
            return {
                "intent_id": iid,
                "recommended_mode": tol_cfg["mode"],
                "tolerance_config": tol_cfg,
                "tolerance_str": format_tolerance_value(tol_cfg, display_format=display_format),
                "tier_level": tier,
                "decision_status": "ISO_CONTEXT_RECOMMENDED" if tier.startswith("TIER_2") else "GENERAL_FALLBACK",
                "confidence": 0.75 if tier.startswith("TIER_2") else 0.40,
                "reasoning": reason + (f"（另附 {len(reference_cases)} 筆驗證舊圖 + {len(historical_clues)} 筆待確認線索）" if (reference_cases or historical_clues) else ""),
                "alternatives": [],
                "reference_cases": reference_cases,
                "historical_clues": historical_clues,
            }

        return {
            "intent_id": iid,
            "recommended_mode": "NONE",
            "tolerance_config": {"mode": "NONE"},
            "tolerance_str": "",
            "tier_level": "NOT_APPLICABLE",
            "decision_status": "MANUAL_REVIEW",
            "confidence": 0.0,
            "reasoning": "此特徵類型暫無對應自動公差，請人工設定",
            "alternatives": [],
            "reference_cases": reference_cases,
            "historical_clues": historical_clues,
        }
