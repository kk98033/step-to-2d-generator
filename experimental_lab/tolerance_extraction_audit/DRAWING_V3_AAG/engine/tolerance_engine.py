"""Phase 4B: Native V3 Tolerance & 5-Tier Personalized Recommendation Engine.

Zero legacy FeatureRelationGraph / experimental_feature_bridge dependency.
Operates directly on V3 AAG DimensionIntents + Material/Process + Fit Function +
Engineer Personal/Customer Curated Cases + Read-Only Company CaseBase + ISO 286.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from typing import Any, Sequence

from auto_2d_drawing.tolerance.case_base import FeatureCaseBase
from auto_2d_drawing.tolerance.iso_tolerance_table import lookup_iso_fit_deviation

from .personalization_store import V3PersonalizationStore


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

    def __init__(self, store: V3PersonalizationStore, company_case_base: FeatureCaseBase | None = None):
        self.store = store
        self._company_cases = None
        self._unverified_company_cases = None
        self._injected_cb = company_case_base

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
    ) -> dict[str, Any]:
        profile = self.store.get_profile(profile_id)
        display_format = str(profile.get("tolerance_display_format") or "LIMITS")
        personal_cases = self.store.list_personal_cases(profile_id=profile_id)
        customer_names = {c["customer_id"]: c["name"] for c in self.store.list_customers(profile_id=profile_id)}
        company_cases = self._get_company_cases() if include_company_cases else []
        fit_map = fit_functions or {}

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
                display_format=display_format,
            )
            recommendations[iid] = rec

        return {
            "engine_version": "v3_native_personalized_tolerance",
            "profile_id": profile_id,
            "customer_id": customer_id,
            "material_process": material_process,
            "tolerance_display_format": display_format,
            "personal_case_count": len(personal_cases),
            "company_eligible_case_count": len(company_cases),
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
        display_format: str,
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

        # Company read-only verified cases (Layer 5 baseline)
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
            # Read exact Forcecon drawing filename from source_metadata["drawing_file"] or evidence_source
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
                "customer_name": "公司驗證庫",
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
        historical_clues = (
            self._search_historical_clues(
                dim_type=dim_type, nominal=nominal, part_family=part_family, display_format=display_format, limit=3
            )
            if company_cases
            else []
        )

        # Evaluate top evidence candidates (score >= 0.72)
        strong = [c for c in scored if c["score"] >= 0.72]
        if strong:
            # Group by tolerance signature to detect conflicts safely
            groups: dict[str, list[dict[str, Any]]] = {}
            for c in strong:
                sig = _tol_signature(c["tolerance_config"])
                groups.setdefault(sig, []).append(c)

            # Rank groups by best candidate score (preserving 5-layer priority!)
            ranked_groups = sorted(
                groups.values(),
                key=lambda g: (-max(x["score"] for x in g), -sum(x["adopted_count"] for x in g)),
            )
            top_group = ranked_groups[0]
            top_case = top_group[0]

            # Detect whether another distinct tolerance is competitive:
            # - If top group is PERSONAL_SAME_CUSTOMER, only other PERSONAL cases trigger a conflict banner
            #   (company archive diffs still stay visible in alternatives/reference_cases for transparency).
            if top_case["source"] == "PERSONAL_SAME_CUSTOMER":
                competing = [
                    g for g in ranked_groups[1:]
                    if g[0]["source"].startswith("PERSONAL") and (top_case["score"] - g[0]["score"]) <= 0.18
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
                    "render_id": g[0].get("render_id") or "",
                    "adopted_count": sum(x["adopted_count"] for x in g),
                    "case_ids": [x["case_id"] for x in g],
                }
                for g in ranked_groups
            ]

            if competing:
                return {
                    "intent_id": iid,
                    "recommended_mode": top_case["tolerance_config"]["mode"],
                    "tolerance_config": top_case["tolerance_config"],
                    "tolerance_str": top_case["tolerance_str"],
                    "tier_level": "TIER_1_CONFLICT_RANKED",
                    "decision_status": "CONFLICT_REVIEW_SWITCHABLE",
                    "confidence": top_case["score"],
                    "reasoning": (
                        f"找到 {len(ranked_groups)} 組互斥歷史公差，已依個人化優先權（{top_case['customer_name']} · "
                        f"{top_case['part_name']} · 採用 {top_case['adopted_count']} 次）排第 1，請確認或一鍵切換。"
                    ),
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
                "tier_level": tier,
                "decision_status": "EVIDENCE_SUPPORTED",
                "confidence": top_case["score"],
                "reasoning": (
                    f"命中歷史一致依據（{top_case['customer_name']} · {top_case['part_name']} · "
                    f"已採用 {sum(x['adopted_count'] for x in top_group)} 次）"
                ),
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
