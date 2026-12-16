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
from .tolerance_engine import FIT_FUNCTIONS, MATERIAL_PROCESSES, V3ToleranceEngine, _target_hist_roles
from .v3_renderer import render_v3_drawing


_AAG_TO_HIST_FAMILIES: dict[str, list[str]] = {
    "SHAFT": ["SHAFT"],
    "CASING_RING": ["CASING", "BUSHING"],
    "IMPELLER_BLADE": ["BLADE_IMPELLER"],
    "PLATE_HOUSING_BRACKET": ["COVER", "CASING"],
}


class V3EngineService:
    """Stateful lightweight facade used by the V3 workbench API and CLI scripts."""

    def __init__(self, runs_dir: Path):
        self.runs_dir = Path(runs_dir)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.store = V3PersonalizationStore(self.runs_dir / "v3_personal.db")
        self.tolerance = V3ToleranceEngine(self.store)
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
                    nom_anchors["overall_height"] = bbox_sorted[0]
                    nom_anchors["overall_length"] = bbox_sorted[2]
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
                    if "OUTER_DIAMETER" in mr or "SHAFT_SEGMENT_DIAMETER" in mr:
                        nom_anchors["outer_diameter"] = max(nom_anchors.get("outer_diameter", 0.0), nv)
                    elif "INNER_DIAMETER" in mr or "BORE" in mr:
                        nom_anchors["inner_diameter"] = max(nom_anchors.get("inner_diameter", 0.0), nv)
                hist_fams = _AAG_TO_HIST_FAMILIES.get(fam)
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
        analysis = self.load_and_analyse(step_path, profile_id=profile_id)
        all_intents = list(analysis["intents"]) + list(extra_intents)
        return self.tolerance.recommend_for_intents(
            all_intents,
            part_family=str(analysis["classification"].get("part_family") or "GENERAL"),
            profile_id=profile_id,
            customer_id=customer_id,
            material_process=material_process,
            fit_functions=fit_functions,
            include_company_cases=include_company_cases,
            company_source=company_source,
        )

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
