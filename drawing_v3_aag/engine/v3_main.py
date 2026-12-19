"""Unified public orchestrator for V3 AAG Drawing & Personalized Tolerance Engine."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Sequence

from auto_2d_drawing.step_reader import load_step

from .brep_aag import BRepAAG
from .demonstration_memory import compute_face_signature, match_demonstration_rules
from .face_measurement import measure_faces
from .intent_builder import _make_verified_intent, build_v3_analysis
from .personalization_store import V3PersonalizationStore
from .tolerance_engine import (
    FIT_FUNCTIONS,
    MATERIAL_PROCESSES,
    V3ToleranceEngine,
    _HIST_MAT_TO_UI_MAT,
    _hist_row_to_tol_config,
    _nominal_size_bucket,
    _target_hist_roles,
    _tol_signature,
    format_tolerance_value,
)
from .v3_renderer import render_v3_drawing


_AAG_TO_HIST_FAMILIES: dict[str, list[str]] = {
    "SHAFT": ["SHAFT"],
    "CASING_RING": ["CASING", "BUSHING"],
    "IMPELLER_BLADE": ["BLADE_IMPELLER"],
    "PLATE_HOUSING_BRACKET": ["COVER", "CASING"],
}


class V3EngineService:
    """Stateful lightweight facade used by the V3 workbench API and CLI scripts."""

    def __init__(
        self,
        runs_dir: Path,
        *,
        personal_db_path: Path | None = None,
        historical_db_path: Path | None = None,
    ):
        self.runs_dir = Path(runs_dir)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        p_db = Path(personal_db_path) if personal_db_path else (self.runs_dir / "v3_personal.db")
        p_db.parent.mkdir(parents=True, exist_ok=True)
        self.store = V3PersonalizationStore(p_db)
        self.tolerance = V3ToleranceEngine(
            self.store,
            v3_historical_db_path=str(historical_db_path) if historical_db_path else None,
        )
        self._shape_cache: dict[str, tuple[Any, BRepAAG, dict[str, Any]]] = {}

    def load_and_analyse(
        self,
        step_path: Path,
        *,
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
    ) -> dict[str, Any]:
        key = str(Path(step_path).resolve())
        if key not in self._shape_cache:
            shape = load_step(key)
            if shape is None or shape.IsNull():
                raise ValueError(f"無法解析 STEP 模型：{Path(step_path).name}")
            aag = BRepAAG(shape)
            analysis = build_v3_analysis(shape, aag=aag)
            self._shape_cache[key] = (shape, aag, analysis)
        _, aag, analysis = self._shape_cache[key]

        # Attach personalized/customer selection habits + empirical company historical priors
        fam = str(analysis["classification"].get("part_family") or "GENERAL")
        habits = self.store.get_habit_defaults(profile_id, fam, customer_id=customer_id)
        hist_priors: dict[str, dict[str, Any]] = {}
        hstore = self.tolerance._get_v3_hist_store()
        if hstore is not None:
            try:
                hist_fams = _AAG_TO_HIST_FAMILIES.get(fam)
                hist_priors = hstore.get_selection_priors(hist_fams)
                if not hist_priors and hist_fams:
                    hist_priors = hstore.get_selection_priors(None)
            except Exception:
                hist_priors = {}

        # Transfer saved engineer/customer Learn-by-Demonstration rules via AAG face signatures
        demo_rules = self.store.list_demonstration_rules(
            profile_id=profile_id, customer_id=customer_id, part_family=fam
        )
        matched_demos = match_demonstration_rules(aag, demo_rules)
        demo_intents: list[dict[str, Any]] = []
        for dm in matched_demos:
            v_intent = _make_verified_intent(
                intent_id=dm["intent_id"],
                name=dm["name"],
                category="demonstrated",
                source_layer="DEMONSTRATED_RULE",
                feature_family=dm["feature_family"],
                measurement_role=dm["measurement_role"],
                dim_type=dm["dim_type"],
                nominal_value=dm["nominal_value"],
                unit=dm["unit"],
                prefix=dm.get("prefix", ""),
                face_ids=dm["face_ids"],
                p1_3d=dm["p1_3d"],
                p2_3d=dm["p2_3d"],
                display_geometry=dm["display_geometry"],
                axis_dir=dm.get("axis_dir"),
                center_3d=dm.get("axis_origin"),
                radius=dm.get("radius"),
                priority=99,
                extra={
                    "default_selected": True,
                    "demonstration_rule_id": dm["demonstration_rule_id"],
                    "demonstration_similarity": dm["demonstration_similarity"],
                    "demonstration_source_part": dm["demonstration_source_part"],
                    "inherited_tolerance_config": dm.get("inherited_tolerance_config"),
                    "inherited_fit_function": dm.get("inherited_fit_function", "AUTO"),
                    "selection_reason": {
                        "auto_selected": True,
                        "score": round(float(dm.get("demonstration_similarity") or 0.95), 3),
                        "source": "DEMONSTRATED_RULE",
                        "badge": f"示範學習 ({dm.get('demonstration_source_part') or '已記憶'})",
                        "detail": "依工程師先前 3D 點面示範的 AAG 拓樸指紋自動匹配並勾選",
                    },
                },
            )
            if dm.get("inherited_view") in (v_intent.get("supported_views") or []):
                v_intent["preferred_view"] = dm["inherited_view"]
            if dm.get("inherited_side"):
                v_intent["default_side"] = dm["inherited_side"]
            demo_intents.append(v_intent)

        # Bayesian Historical-Prior + Engineer/Customer Habit Auto-Selection
        # Track per-role selected count so multi-instance models (e.g. 54-intent blades)
        # stay clean and respect learned typical counts per drawing.
        enriched_intents = list(demo_intents)
        role_picked_counts: dict[str, int] = {}
        total_auto_picked = 0
        for it in analysis["intents"]:
            role = str(it.get("measurement_role") or "")
            dim_type = str(it.get("dim_type") or "LINEAR").upper()
            priority = int(it.get("priority", 0))
            h = habits.get(role)

            # 1. Empirical company historical prior from CORE_MECHANICAL drawings
            matched_prior: dict[str, Any] | None = None
            matched_prior_role = ""
            if hist_priors:
                for hr in _target_hist_roles(dim_type, role):
                    pr = hist_priors.get(hr)
                    if pr and (matched_prior is None or pr["presence_rate"] > matched_prior["presence_rate"]):
                        matched_prior = pr
                        matched_prior_role = hr

            if matched_prior is not None:
                p_hist = float(matched_prior["presence_rate"])
                cpk_boost = 0.08 if int(matched_prior.get("cpk_count", 0)) > 0 else 0.0
                # Core envelope features (priority >= 88, e.g. outer diameter / inner bore / overall height)
                # get a modest cold-start prior floor so assembly-heavy families like blades still precheck core dims
                base_p = max(p_hist, 0.56) if priority >= 88 else p_hist
                p0 = min(0.95, base_p + cpk_boost)
                hist_cap = max(1, min(4, int(math.ceil(float(matched_prior.get("avg_per_dwg", 1.5))))))
            else:
                # Fallback prior for geometry roles not yet present in 2D archive (e.g. radial slot angles)
                p_hist = 0.65 if priority >= 84 else 0.25
                cpk_boost = 0.0
                p0 = p_hist
                hist_cap = 2 if priority >= 84 else 1

            # 2. Engineer personal + customer-scoped habit counts
            u_sel = int(h["selected_count"]) if h else 0
            u_shown = int(h["shown_count"]) if h else 0
            c_sel = int(h.get("customer_selected_count", 0)) if h else 0
            c_shown = int(h.get("customer_shown_count", 0)) if h else 0

            # 3. Bayesian smooth posterior blending:
            #    Company historical prior (w=2.0) + Personal history (w=1.0/dwg) + Customer history (w=1.5/dwg)
            w_hist = 2.0
            posterior = (w_hist * p0 + float(u_sel) + 1.5 * float(c_sel)) / (
                w_hist + float(u_shown) + 1.5 * float(c_shown)
            )
            posterior = round(min(1.0, max(0.0, posterior)), 3)

            # Learned instance cap per role
            if h and (c_sel > 0 or u_sel > 0):
                role_cap = max(1, min(6, int(math.ceil(float(h.get("avg_instances", 1.0))))))
            else:
                role_cap = hist_cap

            used_in_role = role_picked_counts.get(role, 0)
            has_personal_signal = (u_shown > 0 or c_shown > 0)
            # On cold start without personal history, keep drawing clean (<= 8 auto-selected);
            # once engineer/customer habits exist, trust their learned preferences!
            max_total_cap = 14 if has_personal_signal else 8
            auto_checked = (
                posterior >= 0.52
                and used_in_role < role_cap
                and total_auto_picked < max_total_cap
            )
            if auto_checked:
                role_picked_counts[role] = used_in_role + 1
                total_auto_picked += 1

            # Build transparent human-readable selection_reason badge
            if c_shown > 0:
                src_tag = "CUSTOMER_HABIT"
                badge = f"客戶習慣 {c_sel}/{c_shown}"
            elif u_shown > 0:
                src_tag = "PERSONAL_HABIT"
                badge = f"個人習慣 {u_sel}/{u_shown}"
            elif matched_prior is not None:
                src_tag = "COMPANY_HISTORY"
                pct = int(round(p_hist * 100))
                cpk_txt = " · CPK" if int(matched_prior.get("cpk_count", 0)) > 0 else ""
                badge = f"歷史圖常標 {pct}%{cpk_txt}"
            else:
                src_tag = "CORE_FALLBACK"
                badge = "核心特徵"

            detail_parts: list[str] = []
            if matched_prior is not None:
                detail_parts.append(
                    f"力致歷史 {matched_prior['drawing_count']}/{matched_prior['total_drawings']} 張 "
                    f"({int(round(p_hist * 100))}%, {matched_prior_role})"
                )
            if u_shown > 0:
                detail_parts.append(f"個人出圖 {u_sel}/{u_shown}")
            if c_shown > 0:
                detail_parts.append(f"該客戶 {c_sel}/{c_shown}")

            enriched = dict(it)
            enriched["habit"] = h
            enriched["default_selected"] = auto_checked
            enriched["selection_reason"] = {
                "auto_selected": auto_checked,
                "score": posterior,
                "source": src_tag,
                "badge": badge,
                "detail": " · ".join(detail_parts) or "核心幾何優先度兜底",
                "historical_presence_rate": round(p_hist, 3) if matched_prior else None,
            }
            if h and h.get("preferred_view") in (it.get("supported_views") or []):
                enriched["preferred_view"] = h["preferred_view"]
            if h and h.get("preferred_side"):
                enriched["default_side"] = h["preferred_side"]
            enriched_intents.append(enriched)

        personal_similar = self.store.find_similar_drawings(
            analysis["structural_signature"], profile_id=profile_id, min_similarity=0.72, limit=5
        )
        tagged_similar: list[dict[str, Any]] = []
        cust_sim_cnt = 0
        pers_sim_cnt = 0
        for ps in personal_similar:
            is_cust_match = bool(customer_id and ps.get("customer_id") == customer_id)
            if is_cust_match:
                cust_sim_cnt += 1
            pers_sim_cnt += 1
            tagged_similar.append({
                **ps,
                "source_type": "CUSTOMER_SNAPSHOT" if is_cust_match else "PERSONAL_SNAPSHOT",
                "source_label": "同客戶 V3 歸檔" if is_cust_match else "個人 V3 歸檔",
                "can_apply_clone": True,
            })

        # Also query Company Historical Official Drawings (v3_historical_tolerances.db) for cold-start & original-drawing traceability!
        company_similar: list[dict[str, Any]] = []
        if hstore is not None:
            try:
                sig = analysis.get("structural_signature") or {}
                bbox_raw = sig.get("sorted_bbox_mm") or sig.get("bbox_sorted") or (analysis.get("aag_summary") or {}).get("size") or []
                bbox_sorted = sorted(float(v) for v in bbox_raw)
                nom_anchors: dict[str, Any] = {
                    "diameters_mm": list(sig.get("diameters_mm") or []),
                    "linears_mm": [],
                }
                if len(bbox_sorted) == 3:
                    d_min, d_mid, d_max = bbox_sorted[0], bbox_sorted[1], bbox_sorted[2]
                    nom_anchors["overall_height"] = d_min
                    nom_anchors["overall_width"] = d_mid
                    nom_anchors["overall_length"] = d_max
                    nom_anchors["aspect_min_max"] = round(d_min / max(d_max, 1e-6), 4)
                    nom_anchors["aspect_mid_max"] = round(d_mid / max(d_max, 1e-6), 4)
                    # Pure 3D geometric structural subtype detection (ZERO filenames!)
                    is_thin_sheet_3d = (
                        fam == "PLATE_HOUSING_BRACKET"
                        and d_min <= 4.8
                        and (d_min / max(d_max, 1e-6)) <= 0.068
                    )
                    is_axial_frame_3d = (
                        fam == "PLATE_HOUSING_BRACKET"
                        and (d_mid / max(d_max, 1e-6)) >= 0.88
                        and d_min >= 14.0
                        and (d_min / max(d_max, 1e-6)) >= 0.16
                    )
                    is_open_inlet_cover_3d = False
                    if fam == "PLATE_HOUSING_BRACKET" and not is_axial_frame_3d:
                        try:
                            from .primitive_extractors import merge_logical_cylinders
                            cyls_cur = merge_logical_cylinders(aag)
                            sz_cur = aag.size
                            thin_ax = min(range(3), key=lambda k: sz_cur[k])
                            u_axes = [k for k in range(3) if k != thin_ax]
                            big_holes = [
                                c for c in cyls_cur
                                if c.is_concave
                                and abs(c.axis_dir[thin_ax]) >= 0.90
                                and 0.35 * d_max <= c.diameter <= 0.92 * d_max
                            ]
                            if big_holes:
                                bh = max(big_holes, key=lambda c: c.diameter)
                                small_conc = [
                                    c for c in cyls_cur
                                    if abs(c.axis_dir[thin_ax]) >= 0.85
                                    and c.diameter <= 0.35 * bh.diameter
                                    and math.hypot(
                                        c.axis_origin[u_axes[0]] - bh.axis_origin[u_axes[0]],
                                        c.axis_origin[u_axes[1]] - bh.axis_origin[u_axes[1]],
                                    ) <= 0.30 * bh.radius
                                ]
                                inner_faces = [
                                    f for f in aag.faces.values()
                                    if math.hypot(
                                        f.center[u_axes[0]] - bh.axis_origin[u_axes[0]],
                                        f.center[u_axes[1]] - bh.axis_origin[u_axes[1]],
                                    ) <= 0.35 * bh.radius
                                ]
                                is_open_inlet_cover_3d = (len(small_conc) == 0 and len(inner_faces) <= 4)
                        except Exception:
                            is_open_inlet_cover_3d = False
                    nom_anchors["is_thin_sheet_3d"] = is_thin_sheet_3d
                    nom_anchors["is_axial_frame_3d"] = is_axial_frame_3d
                    nom_anchors["is_open_inlet_cover_3d"] = is_open_inlet_cover_3d
                nom_anchors["part_family_3d"] = fam
                nom_anchors["is_rotationally_symmetric"] = bool(
                    (analysis.get("classification") or {}).get("is_rotationally_symmetric")
                )
                for it in analysis["intents"]:
                    mr = str(it.get("measurement_role") or "").upper()
                    dt = str(it.get("dim_type") or "").upper()
                    nv = float(it.get("nominal_value") or 0.0)
                    if nv <= 0:
                        continue
                    if dt == "DIAMETER":
                        nom_anchors["diameters_mm"].append(nv)
                    elif dt == "LINEAR":
                        nom_anchors["linears_mm"].append(nv)
                    if "OUTER_DIAMETER" in mr or "SHAFT_SEGMENT_DIAMETER" in mr or mr == "REVOLVED_ENVELOPE_OD":
                        nom_anchors["outer_diameter"] = max(nom_anchors.get("outer_diameter", 0.0), nv)
                    elif "INNER_DIAMETER" in mr or "BORE" in mr:
                        nom_anchors["inner_diameter"] = max(nom_anchors.get("inner_diameter", 0.0), nv)
                hist_fams = _AAG_TO_HIST_FAMILIES.get(fam)
                if fam == "PLATE_HOUSING_BRACKET":
                    if nom_anchors.get("is_axial_frame_3d"):
                        hist_fams = ["CASING", "PLATE", "BRACKET"]
                    elif nom_anchors.get("is_open_inlet_cover_3d"):
                        hist_fams = ["COVER", "PLATE", "BRACKET"]
                    else:
                        hist_fams = ["CASING", "PLATE", "BRACKET"]
                company_similar = hstore.find_similar_company_drawings(
                    part_families=hist_fams,
                    nominal_anchors=nom_anchors,
                    limit=5,
                )
            except Exception:
                company_similar = []

        # Smart-ranked merged list: Customer V3 > Personal V3 > Company Historical Official Drawings
        source_rank = {"CUSTOMER_SNAPSHOT": 0, "PERSONAL_SNAPSHOT": 1, "COMPANY_HISTORICAL": 2}
        all_similar = sorted(
            tagged_similar + company_similar,
            key=lambda m: (source_rank.get(m.get("source_type", ""), 9), -float(m.get("similarity", 0.0))),
        )

        return {
            **analysis,
            "intents": enriched_intents,
            "demonstrated_rule_matches": len(demo_intents),
            "historical_prior_roles": len(hist_priors),
            "similar_drawings": all_similar,
            "similar_drawing_counts": {
                "all": len(all_similar),
                "customer": cust_sim_cnt,
                "personal": pers_sim_cnt,
                "company": len(company_similar),
            },
            "material_options": MATERIAL_PROCESSES,
            "fit_options": FIT_FUNCTIONS,
        }

    def get_face_mesh(self, step_path: Path) -> dict[str, Any]:
        key = str(Path(step_path).resolve())
        if key not in self._shape_cache:
            self.load_and_analyse(step_path)
        _, aag, _ = self._shape_cache[key]
        return aag.export_face_indexed_mesh()

    def measure_picked_faces(self, step_path: Path, face_ids: Sequence[str]) -> list[dict[str, Any]]:
        key = str(Path(step_path).resolve())
        if key not in self._shape_cache:
            self.load_and_analyse(step_path)
        _, aag, _ = self._shape_cache[key]
        from .intent_builder import _make_verified_intent
        raw_list = measure_faces(aag, face_ids)
        intents = []
        for item in raw_list:
            intents.append(_make_verified_intent(
                intent_id=item["intent_id"],
                name=item["name"],
                category="picked",
                source_layer=item["source_layer"],
                feature_family=item["feature_family"],
                measurement_role=item["measurement_role"],
                dim_type=item["dim_type"],
                nominal_value=item["nominal_value"],
                unit=item["unit"],
                prefix=item.get("prefix", ""),
                face_ids=item["face_ids"],
                p1_3d=item["p1_3d"],
                p2_3d=item["p2_3d"],
                display_geometry=item["display_geometry"],
                axis_dir=item.get("axis_dir"),
                center_3d=item.get("axis_origin"),
                radius=item.get("radius"),
                priority=99,
            ))
        return intents

    def recommend_tolerances(
        self,
        step_path: Path,
        *,
        extra_intents: Sequence[dict[str, Any]] = (),
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
        material_process: str = "UNSPECIFIED",
        fit_functions: dict[str, str] | None = None,
        include_company_cases: bool = True,
        company_source: str = "auto",
    ) -> dict[str, Any]:
        analysis = self.load_and_analyse(step_path, profile_id=profile_id, customer_id=customer_id)
        all_intents = list(analysis["intents"]) + list(extra_intents)

        # Feed whole-model similar company drawings directly into tolerance precision scoring!
        similar_drawing_scores: dict[str, float] = {}
        for m in analysis.get("similar_drawings") or []:
            if m.get("source_type") != "COMPANY_HISTORICAL":
                continue
            sim_v = float(m.get("similarity") or 0.0)
            if sim_v < 0.65:
                continue
            df = str(m.get("drawing_file") or "").strip()
            pn = str(m.get("part_name") or "").strip()
            if df:
                similar_drawing_scores[df] = max(similar_drawing_scores.get(df, 0.0), sim_v)
            if pn:
                similar_drawing_scores[pn] = max(similar_drawing_scores.get(pn, 0.0), sim_v)

        return self.tolerance.recommend_for_intents(
            all_intents,
            part_family=str(analysis["classification"].get("part_family") or "GENERAL"),
            profile_id=profile_id,
            customer_id=customer_id,
            material_process=material_process,
            fit_functions=fit_functions,
            include_company_cases=include_company_cases,
            company_source=company_source,
            similar_drawing_scores=similar_drawing_scores,
        )

    def map_company_drawing_rules(
        self,
        step_path: Path,
        drawing_ref: str,
        *,
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
    ) -> dict[str, Any]:
        """Safely map a Forcecon official historical drawing's extracted features & tolerances
        onto the current 3D model's verified V3 DimensionIntents (Tier A / B / C, 1-to-1 greedy).
        """
        hstore = self.tolerance._get_v3_hist_store()
        if hstore is None:
            raise ValueError("V3 智能歷史公差資料庫尚未建立")
        d_meta, raw_cases = hstore.get_drawing_cases(
            drawing_ref, only_eligible=False, include_general_tol=True, include_reference=True
        )
        if d_meta is None:
            raise ValueError(f"找不到公司原圖紀錄：{drawing_ref}")

        analysis = self.load_and_analyse(step_path, profile_id=profile_id, customer_id=customer_id)
        raw_key = str(Path(step_path).resolve())
        raw_intents_by_id = {
            str(it["intent_id"]): it
            for it in (self._shape_cache.get(raw_key, (None, None, {}))[2].get("intents") or [])
        }
        profile = self.store.get_profile(profile_id)
        display_format = str(profile.get("tolerance_display_format") or "LIMITS")

        verified_intents = [
            it for it in analysis["intents"]
            if (it.get("verification") or {}).get("status") == "AUTO_VERIFIED"
            and float(it.get("nominal_value") or 0.0) > 0.0
        ]

        # Normalize historical category -> V3 dim_type
        def _cat_to_dim_type(cat: str) -> str:
            c_up = cat.upper()
            if c_up in ("DIAMETER", "RADIUS", "CHAMFER", "ANGULAR"):
                return c_up
            return "LINEAR"

        # Check whole-model similarity of this company drawing to distinguish:
        #   - High-similarity Twin (>= 0.80): tight 1-to-1 exact reproduction (no sloppy TIER_C drift)
        #   - Cross-model Sibling (< 0.80): semantic style + tolerance transfer PLUS retain new model's own core features!
        df_match = str(d_meta.get("drawing_file") or "")
        stem_match = Path(df_match).stem.upper()
        drawing_sim = 0.0
        for sd in analysis.get("similar_drawings") or []:
            if sd.get("source_type") == "COMPANY_HISTORICAL":
                if str(sd.get("drawing_file") or "").upper() == df_match.upper() or str(sd.get("part_name") or "").upper() == stem_match:
                    drawing_sim = max(drawing_sim, float(sd.get("similarity") or 0.0))

        # Deduplicate company cases by (dim_type, rounded nominal, tol_sig, is_reference):
        # - Exact duplicate callouts across two views collapse cleanly.
        # - Distinct tolerances on the same nominal BOTH survive so they bind 1-to-1 onto distinct 3D segments!
        # - Orthogonal twin-axis dimensions (e.g. square housing X & Y both 120.00 or 105.08) keep up to 2 instances!
        dedup_cases: list[dict[str, Any]] = []
        seen_ck_counts: dict[tuple[str, float, str, bool], int] = {}
        for c in raw_cases:
            c_dt = _cat_to_dim_type(str(c.get("dimension_category") or c.get("dim_type") or "LINEAR"))
            nom = float(c.get("nominal_value") or 0.0)
            if nom <= 0.0:
                continue
            is_ref = bool(c.get("is_reference"))
            has_tol = (not is_ref) and bool(c.get("is_explicit_tol")) and str(c.get("tol_mode") or "NONE") != "NONE"
            if has_tol:
                u = c.get("upper_dev")
                l = c.get("lower_dev")
                tol_sig = f"{c.get('fit_class') or ''}:{round(float(u),4) if u is not None else ''}/{round(float(l),4) if l is not None else ''}"
            else:
                tol_sig = "REF" if is_ref else "GEN"
            ck = (c_dt, round(nom, 2), tol_sig, is_ref)
            prev_n = seen_ck_counts.get(ck, 0)
            # Allow 2 copies for large orthogonal linear spans (e.g. square housing W=H=120 or pitch X=Y=105.08)
            max_allowed = 2 if (c_dt == "LINEAR" and nom >= 25.0 and str(c.get("feature_role") or "") in ("overall_length", "overall_width", "hole_pitch", "planar_span")) else 1
            if prev_n >= max_allowed:
                continue
            seen_ck_counts[ck] = prev_n + 1
            dedup_cases.append(c)

        # Build candidate (case, intent) pairs across 3 safe tiers (exact-nominal-first!)
        _TIER_C_ROLES = {
            "overall_length", "overall_height", "overall_width",
            "outer_diameter", "shaft_journal", "shaft_od", "boss_od",
            "bore_id", "bearing_bore", "mounting_hole", "pin_hole",
            "step_length", "step_height", "wall_thickness", "plate_thickness",
            "hole_pcd", "hole_pitch",
        }
        tier_c_rel_cap = 0.08 if drawing_sim >= 0.80 else 0.22

        part_fam_cur = str((analysis.get("classification") or {}).get("part_family") or "").upper()
        p_ax_raw = (analysis.get("classification") or {}).get("primary_axis")
        p_ax_vec = (
            (float(p_ax_raw[0]), float(p_ax_raw[1]), float(p_ax_raw[2]))
            if (p_ax_raw and len(p_ax_raw) == 3)
            else None
        )
        _is_rot_family = part_fam_cur in ("IMPELLER_BLADE", "CASING_RING", "SHAFT")

        candidates: list[tuple[int, float, int, int, int, int, str, str]] = []
        for ci, c in enumerate(dedup_cases):
            c_dt = _cat_to_dim_type(str(c.get("dimension_category") or c.get("dim_type") or "LINEAR"))
            c_role = str(c.get("feature_role") or "")
            c_nom = float(c.get("nominal_value") or 0.0)
            c_is_inner = any(k in c_role for k in ("bore", "hole"))
            for ii, it in enumerate(verified_intents):
                i_dt = str(it.get("dim_type") or "LINEAR").upper()
                is_linear_chamfer_pair = (c_dt == "LINEAR" and i_dt == "CHAMFER")
                if c_dt != i_dt and not is_linear_chamfer_pair:
                    continue
                i_role = str(it.get("measurement_role") or "").upper()
                i_nom = float(it.get("nominal_value") or 0.0)
                i_prio = int(it.get("priority") or 50)
                target_roles = _target_hist_roles(i_dt, i_role)
                role_compat = (not is_linear_chamfer_pair) and (c_role in target_roles)
                role_rank = target_roles.index(c_role) if role_compat else 99
                nom_err = abs(c_nom - i_nom)
                rel_err = nom_err / max(1.0, i_nom)

                # Guard: never map axial overall_height to a radial hole coordinate (e.g. 4.35 height -> 4.33 radial hole!)
                if c_role == "overall_height" and i_role == "DATUM_HOLE_COORD":
                    continue
                # Guard: on circular rotational parts (impellers/casings/shafts), never map axial height/depth
                # roles onto radial/oblique in-plane planar spans or redundant rectangular X/Y envelopes.
                if _is_rot_family:
                    if part_fam_cur in ("IMPELLER_BLADE", "SHAFT") and i_role in ("OVERALL_WIDTH_X", "OVERALL_HEIGHT_Y"):
                        continue
                    if c_role in ("hole_depth", "step_height", "overall_height") and i_role == "PLANAR_WALL_THICKNESS":
                        raw_it_g = raw_intents_by_id.get(str(it["intent_id"]), it)
                        it_ax = raw_it_g.get("axis_dir") or it.get("axis_dir")
                        if p_ax_vec and it_ax and len(it_ax) == 3:
                            dot_pa = abs(
                                float(it_ax[0]) * p_ax_vec[0]
                                + float(it_ax[1]) * p_ax_vec[1]
                                + float(it_ax[2]) * p_ax_vec[2]
                            )
                            if dot_pa < 0.65:
                                continue
                        elif str(raw_it_g.get("preferred_view") or it.get("preferred_view") or "").lower() in ("front", "back"):
                            continue
                # Tier 0: ultra-tight compatible role + exact nominal (<= 0.04mm or 1.0%, or <= 0.5° for angular)
                ang_exact = (c_dt == "ANGULAR" and nom_err <= 0.6)
                if (role_compat and nom_err <= max(0.04, i_nom * 0.01)) or ang_exact:
                    candidates.append((0, rel_err + 0.004 * role_rank, role_rank, -i_prio, ci, ii, "TIER_A_EXACT", "精準角色+尺寸"))
                # Tier 1: exact nominal match (<= 0.12mm or 1.5%) on same dim_type (or linear->chamfer <= 0.08mm)
                elif (not is_linear_chamfer_pair and nom_err <= max(0.12, i_nom * 0.015)) or (
                    is_linear_chamfer_pair and nom_err <= 0.08
                ):
                    i_is_inner = any(k in i_role for k in ("INNER", "HOLE", "BORE"))
                    side_pen = 0.0 if (c_dt != "DIAMETER" or c_is_inner == i_is_inner) else 0.04
                    candidates.append((1, rel_err + side_pen, role_rank, -i_prio, ci, ii, "TIER_B_NOMINAL", "精準尺寸對應"))
                # Tier 2: near-exact compatible role + nominal (<= 0.35mm or 2.5%)
                elif role_compat and nom_err <= max(0.35, i_nom * 0.025):
                    candidates.append((2, rel_err + 0.005 * role_rank, role_rank, -i_prio, ci, ii, "TIER_A_EXACT", "精準角色+尺寸"))
                # Tier 3: proportional role transfer for scaled/variant drawings (strictly guarded on high-sim twins)
                elif role_compat and role_rank <= 1 and c_role in _TIER_C_ROLES and nom_err <= max(0.25, i_nom * tier_c_rel_cap):
                    candidates.append((3, rel_err + 0.02 * role_rank, role_rank, -i_prio, ci, ii, "TIER_C_ROLE_TRANSFER", "同類特徵遷移"))

        candidates.sort(key=lambda x: (x[0], x[1], x[2], x[3]))

        used_cases: set[int] = set()
        used_intents: set[int] = set()
        used_diam_nominals: set[float] = set()
        used_linear_axis_noms: list[tuple[tuple[float, float, float] | None, float]] = []
        matched_items: list[dict[str, Any]] = []
        for _t_ord, _err, _rr, _np, ci, ii, tier_code, tier_label in candidates:
            if ci in used_cases or ii in used_intents:
                continue
            it = verified_intents[ii]
            i_dt_u = str(it.get("dim_type") or "").upper()
            i_nom_r = round(float(it.get("nominal_value") or 0.0), 2)
            # Never duplicate identical coaxial diameter nominals (e.g. two Ø21.60 / Ø51.40 / Ø57.80 rings)
            if i_dt_u == "DIAMETER" and any(abs(i_nom_r - ud) <= 0.05 for ud in used_diam_nominals):
                continue
            # Never duplicate identical same-axis linear spans (e.g. 5.00×2, 1.20×2, 2.00×2 or triple 79.2/79.3/79.8)
            raw_it_chk = raw_intents_by_id.get(str(it["intent_id"]), it)
            ax_chk = raw_it_chk.get("axis_dir") or it.get("axis_dir")
            ax_tup = (float(ax_chk[0]), float(ax_chk[1]), float(ax_chk[2])) if (ax_chk and len(ax_chk) == 3) else None
            if i_dt_u == "LINEAR" and ax_tup is not None:
                is_same_ax_dup = False
                for prev_ax, prev_nom in used_linear_axis_noms:
                    if prev_ax is not None:
                        dot_p = abs(ax_tup[0] * prev_ax[0] + ax_tup[1] * prev_ax[1] + ax_tup[2] * prev_ax[2])
                        if dot_p >= 0.94 and abs(i_nom_r - prev_nom) <= max(0.06, i_nom_r * 0.01):
                            is_same_ax_dup = True
                            break
                if is_same_ax_dup:
                    continue
            used_cases.add(ci)
            used_intents.add(ii)
            if i_dt_u == "DIAMETER":
                used_diam_nominals.add(i_nom_r)
            elif i_dt_u == "LINEAR":
                used_linear_axis_noms.append((ax_tup, i_nom_r))
            c = dedup_cases[ci]
            is_ref = bool(c.get("is_reference"))
            has_tol = (not is_ref) and bool(c.get("is_explicit_tol")) and str(c.get("tol_mode") or "NONE") != "NONE"
            if is_ref:
                tol_cfg = {"mode": "REFERENCE"}
                tol_str = "參考尺寸 ( )"
            elif has_tol:
                tol_cfg = _hist_row_to_tol_config(c)
                tol_str = format_tolerance_value(tol_cfg, display_format=display_format)
            else:
                tol_cfg = {"mode": "NONE"}
                tol_str = "一般公差"
            raw_it = raw_intents_by_id.get(str(it["intent_id"]), it)
            src_pat = int(c.get("pattern_count") or 1)
            it_pat = int(raw_it.get("pattern_count") or it.get("pattern_count") or 1)
            eff_pat = max(src_pat, it_pat) if (src_pat >= 2 or it_pat >= 2) else 1
            matched_items.append({
                "intent_id": str(it["intent_id"]),
                "intent_name": str(it["name"]),
                "intent_role": str(it.get("measurement_role") or ""),
                "intent_nominal": float(it["nominal_value"]),
                "dim_type": str(it.get("dim_type") or ""),
                "prefix": str(it.get("default_prefix") or ""),
                "pattern_count": eff_pat,
                "view": str(raw_it.get("preferred_view") or it.get("preferred_view") or "front"),
                "side": str(raw_it.get("default_side") or it.get("default_side") or "TOP"),
                "source_case_id": str(c.get("case_id") or ""),
                "source_role": str(c.get("feature_role") or ""),
                "source_nominal": float(c.get("nominal_value") or 0.0),
                "source_prefix": str(c.get("prefix") or ""),
                "source_pattern_count": src_pat,
                "match_tier": tier_code,
                "match_label": tier_label,
                "has_explicit_tol": has_tol,
                "is_reference": is_ref,
                "is_critical_cpk": bool(c.get("is_critical_cpk")),
                "cpk_marker": str(c.get("cpk_marker") or ""),
                "evidence_tier": str(c.get("evidence_tier") or ""),
                "tolerance_config": tol_cfg,
                "tolerance_str": tol_str,
            })

        # Build Top-5 Similar-Drawing Size-Bucketed Consensus Bank (prevents single-drawing None gaps
        # and prevents tiny bearing-hole tolerances from leaking onto large structural bores / hole pitches!)
        primary_fam_u = str(d_meta.get("part_family") or "").upper()
        primary_mat_u = str(d_meta.get("material_process") or "UNKNOWN").upper()
        sibling_sources: list[tuple[float, list[dict[str, Any]]]] = [(2.0, list(dedup_cases))]
        for sd in (analysis.get("similar_drawings") or []):
            if sd.get("source_type") != "COMPANY_HISTORICAL":
                continue
            sdf = str(sd.get("drawing_file") or "")
            if not sdf or sdf.upper() == df_match.upper():
                continue
            ssim = float(sd.get("similarity") or 0.0)
            if ssim < 0.72:
                continue
            sfam = str(sd.get("part_family") or "").upper()
            smat = str(sd.get("material_process") or "UNKNOWN").upper()
            if primary_fam_u and sfam and sfam != primary_fam_u:
                continue
            if primary_mat_u != "UNKNOWN" and smat != "UNKNOWN" and smat != primary_mat_u:
                continue
            try:
                _sm, s_cases = hstore.get_drawing_cases(
                    sdf, only_eligible=False, include_general_tol=False, include_reference=False
                )
                if s_cases:
                    sibling_sources.append((ssim * ssim, s_cases))
            except Exception:
                continue
            if len(sibling_sources) >= 5:
                break

        # Accumulate weighted majority votes by (feature_role, size_bucket) and by feature_role
        bucket_role_votes: dict[tuple[str, str], dict[str, list[Any]]] = {}
        role_votes: dict[str, dict[str, list[Any]]] = {}
        sibling_exact_pool: list[tuple[float, dict[str, Any]]] = []
        for src_w, s_list in sibling_sources:
            for c_row in s_list:
                if bool(c_row.get("is_reference")) or not bool(c_row.get("is_explicit_tol")):
                    continue
                if str(c_row.get("tol_mode") or "NONE") == "NONE":
                    continue
                tc_row = _hist_row_to_tol_config(c_row)
                if tc_row.get("mode") in (None, "NONE"):
                    continue
                tsig = _tol_signature(tc_row)
                c_dt_r = _cat_to_dim_type(str(c_row.get("dimension_category") or c_row.get("dim_type") or "LINEAR"))
                c_nom_r = float(c_row.get("nominal_value") or 0.0)
                if c_nom_r <= 0.0:
                    continue
                cbkt = _nominal_size_bucket(c_dt_r, c_nom_r)
                cr = str(c_row.get("feature_role") or "")
                sibling_exact_pool.append((src_w, c_row))
                if cr:
                    bk = (cr, cbkt)
                    bm = bucket_role_votes.setdefault(bk, {})
                    if tsig not in bm:
                        bm[tsig] = [0.0, 0, c_row]
                    bm[tsig][0] += src_w
                    bm[tsig][1] += 1
                    rm = role_votes.setdefault(cr, {})
                    if tsig not in rm:
                        rm[tsig] = [0.0, 0, c_row]
                    rm[tsig][0] += src_w
                    rm[tsig][1] += 1

        def _pick_consensus_case(
            dim_t: str,
            target_roles_q: Sequence[str],
            nom_q: float,
            *,
            min_votes: int = 1,
            min_share: float = 0.0,
            allow_role_fallback: bool = True,
        ) -> dict[str, Any] | None:
            bkt_q = _nominal_size_bucket(dim_t, nom_q)
            for tr in target_roles_q:
                bm = bucket_role_votes.get((tr, bkt_q))
                if bm:
                    tot_w = sum(v[0] for v in bm.values())
                    best_entry = max(bm.values(), key=lambda v: (v[0], v[1]))
                    if best_entry[1] >= min_votes and (best_entry[0] / max(tot_w, 1e-6)) >= min_share:
                        return best_entry[2]
            if allow_role_fallback:
                for tr in target_roles_q:
                    rm = role_votes.get(tr)
                    if rm:
                        tot_w = sum(v[0] for v in rm.values())
                        best_entry = max(rm.values(), key=lambda v: (v[0], v[1]))
                        if best_entry[1] >= min_votes and (best_entry[0] / max(tot_w, 1e-6)) >= min_share:
                            return best_entry[2]
            return None

        def _pick_sibling_exact_tol(dim_t: str, target_roles_q: Sequence[str], nom_q: float) -> dict[str, Any] | None:
            votes: dict[str, list[Any]] = {}
            for src_w, c_row in sibling_exact_pool:
                c_dt_r = _cat_to_dim_type(str(c_row.get("dimension_category") or c_row.get("dim_type") or "LINEAR"))
                if c_dt_r != dim_t:
                    continue
                c_nom_r = float(c_row.get("nominal_value") or 0.0)
                if abs(c_nom_r - nom_q) > max(0.28, nom_q * 0.022):
                    continue
                cr = str(c_row.get("feature_role") or "")
                role_mult = 1.6 if cr in target_roles_q else 0.75
                tc_row = _hist_row_to_tol_config(c_row)
                tsig = _tol_signature(tc_row)
                if tsig not in votes:
                    votes[tsig] = [0.0, 0, c_row]
                votes[tsig][0] += src_w * role_mult
                votes[tsig][1] += 1
            if not votes:
                return None
            best_entry = max(votes.values(), key=lambda v: (v[0], v[1]))
            return best_entry[2] if best_entry[0] >= 0.75 else None

        def _pick_global_db_consensus(
            dim_t: str,
            target_roles_q: Sequence[str],
            nom_q: float,
            *,
            min_votes: int = 3,
            min_share: float = 0.50,
        ) -> dict[str, Any] | None:
            """Query the full 10,479-case V3 historical DB for a same-family, same-process, same-bucket mode."""
            try:
                rows = hstore.query_eligible_cases(
                    roles=list(target_roles_q),
                    nominal=nom_q,
                    nominal_ratio=0.30,
                    part_family=primary_fam_u or None,
                    prefer_materials=[primary_mat_u] if primary_mat_u != "UNKNOWN" else None,
                    include_medium=True,
                    limit=120,
                )
            except Exception:
                return None
            bkt_q = _nominal_size_bucket(dim_t, nom_q)
            votes: dict[str, list[Any]] = {}
            for r in rows:
                if primary_fam_u and str(r.get("part_family") or "").upper() != primary_fam_u:
                    continue
                rmat = str(r.get("material_process") or "UNKNOWN").upper()
                if primary_mat_u != "UNKNOWN" and rmat != "UNKNOWN" and rmat != primary_mat_u:
                    continue
                rn = float(r.get("nominal_value") or 0.0)
                if rn <= 0.0 or _nominal_size_bucket(dim_t, rn) != bkt_q:
                    continue
                tc_r = _hist_row_to_tol_config(r)
                if tc_r.get("mode") in (None, "NONE"):
                    continue
                tsig = _tol_signature(tc_r)
                w = 1.5 if str(r.get("feature_role") or "") == target_roles_q[0] else 1.0
                if tsig not in votes:
                    votes[tsig] = [0.0, 0, r]
                votes[tsig][0] += w
                votes[tsig][1] += 1
            if not votes:
                return None
            tot_w = sum(v[0] for v in votes.values())
            best_e = max(votes.values(), key=lambda v: (v[0], v[1]))
            if best_e[1] >= min_votes and (best_e[0] / max(tot_w, 1e-6)) >= min_share:
                return best_e[2]
            return None

        # Refine matched_items cleanly:
        # - NEVER overwrite explicit tolerances on TIER_A_EXACT or TIER_B_NOMINAL (preserves exact Twin/Sibling hits!)
        # - Fill single-drawing NONE gaps from Top-5 siblings first, then full 10,479-case same-family DB consensus!
        # - Refine TIER_C_ROLE_TRANSFER using size-bucketed consensus so tiny-hole fits don't leak onto large spans!
        for item in matched_items:
            if item["is_reference"]:
                continue
            i_dt_m = str(item.get("dim_type") or "LINEAR").upper()
            i_mr_m = str(item.get("intent_role") or "").upper()
            i_nom_m = float(item.get("intent_nominal") or 0.0)
            t_roles_m = _target_hist_roles(i_dt_m, i_mr_m)
            donor_override = None

            if not item["has_explicit_tol"]:
                donor_override = _pick_sibling_exact_tol(i_dt_m, t_roles_m, i_nom_m)
                if donor_override is None:
                    donor_override = _pick_consensus_case(
                        i_dt_m, t_roles_m, i_nom_m, min_votes=2, min_share=0.55, allow_role_fallback=False
                    )
                if donor_override is None:
                    donor_override = _pick_global_db_consensus(
                        i_dt_m, t_roles_m, i_nom_m, min_votes=3, min_share=0.50
                    )
            elif item["match_tier"] == "TIER_C_ROLE_TRANSFER":
                donor_override = _pick_consensus_case(
                    i_dt_m, t_roles_m, i_nom_m, min_votes=2, min_share=0.60, allow_role_fallback=False
                )
                if donor_override is None:
                    donor_override = _pick_global_db_consensus(
                        i_dt_m, t_roles_m, i_nom_m, min_votes=4, min_share=0.55
                    )

            if donor_override is not None:
                tc_ov = _hist_row_to_tol_config(donor_override)
                if tc_ov.get("mode") not in (None, "NONE"):
                    item["tolerance_config"] = tc_ov
                    item["tolerance_str"] = format_tolerance_value(tc_ov, display_format=display_format)
                    item["has_explicit_tol"] = True

        def _append_core_supplement(ii_idx: int, it_obj: dict[str, Any], tier_lbl: str = "核心包絡保底") -> bool:
            mr_s = str(it_obj.get("measurement_role") or "").upper()
            i_dt_s = str(it_obj.get("dim_type") or "LINEAR").upper()
            i_nom_s = round(float(it_obj.get("nominal_value") or 0.0), 2)
            if i_dt_s == "DIAMETER" and any(abs(i_nom_s - ud) <= max(0.08, i_nom_s * 0.015) for ud in used_diam_nominals):
                return False
            raw_it_s = raw_intents_by_id.get(str(it_obj["intent_id"]), it_obj)
            ax_s = raw_it_s.get("axis_dir") or it_obj.get("axis_dir")
            ax_t = (float(ax_s[0]), float(ax_s[1]), float(ax_s[2])) if (ax_s and len(ax_s) == 3) else None
            if i_dt_s == "LINEAR" and ax_t is not None:
                for prev_ax, prev_nom in used_linear_axis_noms:
                    if prev_ax is not None:
                        dot_p = abs(ax_t[0] * prev_ax[0] + ax_t[1] * prev_ax[1] + ax_t[2] * prev_ax[2])
                        if dot_p >= 0.92 and abs(i_nom_s - prev_nom) <= max(0.25, i_nom_s * 0.025):
                            return False
            target_roles_s = _target_hist_roles(i_dt_s, mr_s)
            donor_case = _pick_sibling_exact_tol(i_dt_s, target_roles_s, i_nom_s)
            if donor_case is None:
                donor_case = _pick_consensus_case(
                    i_dt_s, target_roles_s, i_nom_s, min_votes=2, min_share=0.50, allow_role_fallback=False
                )
            if donor_case is None:
                donor_case = _pick_global_db_consensus(
                    i_dt_s, target_roles_s, i_nom_s, min_votes=3, min_share=0.45
                )
            if donor_case is None:
                donor_case = _pick_consensus_case(
                    i_dt_s, target_roles_s, i_nom_s, min_votes=1, min_share=0.0, allow_role_fallback=True
                )
            if donor_case is not None:
                tol_cfg_s = _hist_row_to_tol_config(donor_case)
                tol_str_s = format_tolerance_value(tol_cfg_s, display_format=display_format)
                has_tol_s = True
            else:
                tol_cfg_s = {"mode": "NONE"}
                tol_str_s = "一般公差"
                has_tol_s = False
            it_pat_s = int(raw_it_s.get("pattern_count") or it_obj.get("pattern_count") or 1)
            matched_items.append({
                "intent_id": str(it_obj["intent_id"]),
                "intent_name": str(it_obj["name"]),
                "intent_role": mr_s,
                "intent_nominal": float(it_obj["nominal_value"]),
                "dim_type": i_dt_s,
                "prefix": str(it_obj.get("default_prefix") or ""),
                "pattern_count": it_pat_s,
                "view": str(raw_it_s.get("preferred_view") or it_obj.get("preferred_view") or "front"),
                "side": str(raw_it_s.get("default_side") or it_obj.get("default_side") or "TOP"),
                "source_case_id": str(donor_case.get("case_id") or "") if donor_case else "",
                "source_role": str(donor_case.get("feature_role") or mr_s) if donor_case else mr_s,
                "source_nominal": float(donor_case.get("nominal_value") or it_obj["nominal_value"]) if donor_case else float(it_obj["nominal_value"]),
                "source_prefix": str(it_obj.get("default_prefix") or ""),
                "source_pattern_count": it_pat_s,
                "match_tier": "TIER_S_SEMANTIC_CORE",
                "match_label": tier_lbl,
                "has_explicit_tol": has_tol_s,
                "is_reference": False,
                "is_critical_cpk": False,
                "cpk_marker": "",
                "evidence_tier": str(donor_case.get("evidence_tier") or "SEMANTIC_CORE") if donor_case else "SEMANTIC_CORE",
                "tolerance_config": tol_cfg_s,
                "tolerance_str": tol_str_s,
            })
            used_intents.add(ii_idx)
            if i_dt_s == "DIAMETER":
                used_diam_nominals.add(i_nom_s)
            elif i_dt_s == "LINEAR":
                used_linear_axis_noms.append((ax_t, i_nom_s))
            return True

        # Universal Mandatory Envelope Guarantee (runs for EVERY blind/variant model regardless of drawing_sim!):
        # Ensures primary W x H x D (for plates/housings) or true blade-tip OD + axial height (for impellers)
        # are NEVER silently dropped just because the matched sibling had a slightly different outer size!
        part_fam_cur = str((analysis.get("classification") or {}).get("part_family") or "").upper()
        if part_fam_cur == "IMPELLER_BLADE":
            mandatory_roles = {"REVOLVED_ENVELOPE_OD", "OVERALL_DEPTH_Z", "ANNULAR_OVERALL_HEIGHT"}
        elif part_fam_cur == "SHAFT":
            mandatory_roles = {"SHAFT_OVERALL_LENGTH"}
        else:
            mandatory_roles = {"OVERALL_WIDTH_X", "OVERALL_HEIGHT_Y", "OVERALL_DEPTH_Z"}

        for ii, it in enumerate(verified_intents):
            if ii in used_intents:
                continue
            mr = str(it.get("measurement_role") or "").upper()
            if mr in mandatory_roles:
                _append_core_supplement(ii, it, tier_lbl="主包絡保底")

        # Cross-Model Semantic Core Supplement (S2):
        # When applying a sibling (sim < 0.80) OR a sparse source drawing (< 12 matched items, e.g. 10-dim cover),
        # supplement the new 3D part's OWN primary structural features (mounting holes, main bore, plate thickness)!
        if drawing_sim < 0.80 or len(matched_items) < 12:
            core_roles = {
                "OVERALL_WIDTH_X", "OVERALL_HEIGHT_Y", "OVERALL_DEPTH_Z",
                "PLANAR_WALL_THICKNESS", "ANNULAR_OUTER_DIAMETER", "ANNULAR_INNER_DIAMETER",
                "REVOLVED_ENVELOPE_OD", "HOLE_PATTERN_DIAMETER", "HOLE_PATTERN_PITCH",
                "HOLE_PATTERN_PCD", "HOLE_PATTERN_ANGLE",
            }
            if part_fam_cur in ("IMPELLER_BLADE", "SHAFT"):
                core_roles.discard("OVERALL_WIDTH_X")
                core_roles.discard("OVERALL_HEIGHT_Y")
            supp_added = 0
            supp_wall_added = 0
            supp_cap = 8 if drawing_sim < 0.80 else 6
            for ii, it in enumerate(verified_intents):
                if ii in used_intents or supp_added >= supp_cap:
                    continue
                mr = str(it.get("measurement_role") or "").upper()
                if mr not in core_roles:
                    continue
                if mr == "PLANAR_WALL_THICKNESS":
                    if _is_rot_family:
                        raw_it_w = raw_intents_by_id.get(str(it["intent_id"]), it)
                        w_ax = raw_it_w.get("axis_dir") or it.get("axis_dir")
                        if p_ax_vec and w_ax and len(w_ax) == 3:
                            if abs(float(w_ax[0]) * p_ax_vec[0] + float(w_ax[1]) * p_ax_vec[1] + float(w_ax[2]) * p_ax_vec[2]) < 0.65:
                                continue
                    if supp_wall_added >= 1:
                        continue
                    supp_wall_added += 1
                if _append_core_supplement(ii, it, tier_lbl="跨型號核心特徵補齊"):
                    supp_added += 1

        # Sort matched items cleanly: explicit-tolerance critical items first, then general-tol, then reference dims
        matched_items.sort(
            key=lambda x: (
                0 if x["has_explicit_tol"] else (2 if x["is_reference"] else 1),
                0 if x["is_critical_cpk"] else 1,
                x["match_tier"],
            )
        )

        unmatched_cases: list[dict[str, Any]] = []
        for ci, c in enumerate(dedup_cases):
            if ci in used_cases:
                continue
            is_ref = bool(c.get("is_reference"))
            has_tol = (not is_ref) and bool(c.get("is_explicit_tol")) and str(c.get("tol_mode") or "NONE") != "NONE"
            tol_cfg = _hist_row_to_tol_config(c) if has_tol else ({"mode": "REFERENCE"} if is_ref else {"mode": "NONE"})
            unmatched_cases.append({
                "source_case_id": str(c.get("case_id") or ""),
                "source_role": str(c.get("feature_role") or ""),
                "dimension_category": str(c.get("dimension_category") or ""),
                "source_nominal": float(c.get("nominal_value") or 0.0),
                "source_prefix": str(c.get("prefix") or ""),
                "has_explicit_tol": has_tol,
                "is_reference": is_ref,
                "tolerance_str": (
                    "參考尺寸 ( )" if is_ref else (format_tolerance_value(tol_cfg, display_format=display_format) if has_tol else "一般公差")
                ),
                "is_critical_cpk": bool(c.get("is_critical_cpk")),
                "reason": "本 3D 模型未自動提取出對應此原圖尺寸的驗證特徵（可透過自由點面補選）",
            })

        hist_mat = str(d_meta.get("material_process") or "UNKNOWN").upper()
        ui_mat = _HIST_MAT_TO_UI_MAT.get(hist_mat, "")
        df = str(d_meta.get("drawing_file") or drawing_ref)
        stem = Path(df).stem
        return {
            "drawing_file": df,
            "part_name": stem,
            "title_raw": str(d_meta.get("title_raw") or ""),
            "part_family": str(d_meta.get("part_family") or "GENERAL"),
            "material_process": hist_mat,
            "material_raw": str(d_meta.get("material_raw") or ""),
            "material_process_ui": ui_mat,
            "drawn_by": str(d_meta.get("drawn_by") or ""),
            "process_callouts": list(d_meta.get("process_callouts") or []),
            "matched_count": len(matched_items),
            "unmatched_count": len(unmatched_cases),
            "matched_items": matched_items,
            "unmatched_cases": unmatched_cases,
        }

    def render_and_optionally_archive(
        self,
        step_path: Path,
        selections: Sequence[dict[str, Any]],
        output_dir: Path,
        *,
        part_name: str = "PART",
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
        material_process: str = "UNSPECIFIED",
        drawing_notes: Sequence[str] = (),
        include_section: bool = False,
        simplified_views: bool = False,
        archive_to_personal: bool = False,
    ) -> dict[str, Any]:
        key = str(Path(step_path).resolve())
        enriched_analysis = self.load_and_analyse(
            step_path, profile_id=profile_id, customer_id=customer_id
        )
        shape, aag, _raw_analysis = self._shape_cache[key]
        mat_entry = MATERIAL_PROCESSES.get(material_process, {})
        mat_label = mat_entry.get("dxf_label") or mat_entry.get("label") or material_process
        render_id = output_dir.name
        result = render_v3_drawing(
            shape,
            aag,
            enriched_analysis,
            selections,
            output_dir,
            part_name=part_name,
            material_note=mat_label,
            drawing_notes=drawing_notes,
            include_section=include_section,
            simplified_views=simplified_views,
        )

        archived_cases = []
        if result["success"] and archive_to_personal:
            fam = str(enriched_analysis["classification"].get("part_family") or "GENERAL")
            intents_by_id = {i["intent_id"]: i for i in enriched_analysis["intents"]}
            # Record feature selection habits (both personal + customer-scoped!)
            self.store.record_selection_habits(
                profile_id=profile_id,
                customer_id=customer_id,
                part_family=fam,
                shown_intents=enriched_analysis["intents"],
                selected_items=selections,
            )
            # Enrich selections with readable metadata for snapshot traceability (name/nominal/role/tol)
            from .tolerance_engine import format_tolerance_value
            enriched_snapshot_sels: list[dict[str, Any]] = []
            for sel in selections:
                it_meta = intents_by_id.get(sel.get("intent_id")) or sel.get("intent") or {}
                tcfg = sel.get("tolerance_config")
                tstr = format_tolerance_value(tcfg) if isinstance(tcfg, dict) and tcfg.get("mode") not in (None, "NONE") else ""
                enriched_snapshot_sels.append({
                    **sel,
                    "name": sel.get("name") or it_meta.get("name") or sel.get("intent_id"),
                    "measurement_role": sel.get("measurement_role") or it_meta.get("measurement_role") or "",
                    "nominal_value": sel.get("nominal_value") or it_meta.get("nominal_value"),
                    "tolerance_str": sel.get("tolerance_str") or tstr,
                })
            # Save drawing snapshot for Clone-from-Similar-Drawing with full render traceability
            snap = self.store.save_drawing_snapshot(
                profile_id=profile_id,
                customer_id=customer_id,
                part_name=part_name,
                part_family=fam,
                material_process=material_process,
                structural_signature=enriched_analysis["structural_signature"],
                selections=enriched_snapshot_sels,
                render_id=render_id,
            )
            # Archive each selected feature that has an explicit tolerance AND learn user-picked face demonstrations!
            saved_demos = 0
            for sel in selections:
                intent = intents_by_id.get(sel.get("intent_id")) or sel.get("intent")
                if not intent:
                    continue
                tol_cfg = sel.get("tolerance_config")
                # Save Learn-by-Demonstration topological rule whenever the user picked custom faces!
                if intent.get("source_layer") in ("USER_FACE_PICK", "DEMONSTRATED_RULE"):
                    valid_fids = [fid for fid in (intent.get("face_ids") or []) if fid in aag.faces][:2]
                    if valid_fids:
                        face_sigs = [compute_face_signature(aag, fid) for fid in valid_fids]
                        self.store.save_demonstration_rule(
                            profile_id=profile_id,
                            customer_id=customer_id,
                            part_family=fam,
                            source_part_name=part_name,
                            measurement_role=str(intent.get("measurement_role") or "GENERAL_FACE_DISTANCE"),
                            dim_type=str(intent.get("dim_type") or "LINEAR"),
                            face_signatures=face_sigs,
                            preferred_view=sel.get("view") or intent.get("preferred_view"),
                            preferred_side=sel.get("side") or intent.get("default_side"),
                            fit_function=str(sel.get("fit_function") or "AUTO"),
                            tolerance_config=tol_cfg if (tol_cfg and tol_cfg.get("mode") not in (None, "NONE")) else None,
                        )
                        saved_demos += 1
                if not tol_cfg or tol_cfg.get("mode") in (None, "NONE"):
                    continue
                case = self.store.archive_personal_case(
                    profile_id=profile_id,
                    customer_id=customer_id,
                    part_name=part_name,
                    part_family=fam,
                    material_process=material_process,
                    fit_function=str(sel.get("fit_function") or "AUTO"),
                    measurement_role=str(intent.get("measurement_role") or "UNKNOWN"),
                    dim_type=str(intent.get("dim_type") or "LINEAR"),
                    nominal_value=float(intent.get("nominal_value") or 0.0),
                    tolerance_config=tol_cfg,
                    face_signature=",".join(intent.get("face_ids") or []),
                    source_drawing=part_name,
                    render_id=render_id,
                )
                archived_cases.append(case)
            result["archived"] = {
                "snapshot_id": snap["snapshot_id"],
                "archived_case_count": len(archived_cases),
                "saved_demonstration_rules": saved_demos,
            }

        return result
