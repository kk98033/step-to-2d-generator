"""Unified public orchestrator for V3 AAG Drawing & Personalized Tolerance Engine."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from auto_2d_drawing.step_reader import load_step

from .brep_aag import BRepAAG
from .demonstration_memory import compute_face_signature, match_demonstration_rules
from .face_measurement import measure_faces
from .intent_builder import _make_verified_intent, build_v3_analysis
from .personalization_store import V3PersonalizationStore
from .tolerance_engine import FIT_FUNCTIONS, MATERIAL_PROCESSES, V3ToleranceEngine
from .v3_renderer import render_v3_drawing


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

        # Attach personalized selection habits & similar drawing clone suggestions
        fam = str(analysis["classification"].get("part_family") or "GENERAL")
        habits = self.store.get_habit_defaults(profile_id, fam)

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
                },
            )
            if dm.get("inherited_view") in (v_intent.get("supported_views") or []):
                v_intent["preferred_view"] = dm["inherited_view"]
            if dm.get("inherited_side"):
                v_intent["default_side"] = dm["inherited_side"]
            demo_intents.append(v_intent)

        enriched_intents = list(demo_intents)
        for idx, it in enumerate(analysis["intents"]):
            role = str(it.get("measurement_role") or "")
            h = habits.get(role)
            auto_checked = bool(h["auto_precheck"]) if h else (idx < 6 and int(it.get("priority", 0)) >= 80)
            enriched = dict(it)
            enriched["habit"] = h
            enriched["default_selected"] = auto_checked
            if h and h.get("preferred_view") in (it.get("supported_views") or []):
                enriched["preferred_view"] = h["preferred_view"]
            if h and h.get("preferred_side"):
                enriched["default_side"] = h["preferred_side"]
            enriched_intents.append(enriched)

        similar = self.store.find_similar_drawings(
            analysis["structural_signature"], profile_id=profile_id, min_similarity=0.72, limit=3
        )
        return {
            **analysis,
            "intents": enriched_intents,
            "demonstrated_rule_matches": len(demo_intents),
            "similar_drawings": similar,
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
        if key not in self._shape_cache:
            self.load_and_analyse(step_path, profile_id=profile_id)
        shape, aag, analysis = self._shape_cache[key]
        mat_entry = MATERIAL_PROCESSES.get(material_process, {})
        mat_label = mat_entry.get("dxf_label") or mat_entry.get("label") or material_process
        render_id = output_dir.name
        result = render_v3_drawing(
            shape,
            aag,
            analysis,
            selections,
            output_dir,
            part_name=part_name,
            material_note=mat_label,
            include_section=include_section,
            simplified_views=simplified_views,
        )

        archived_cases = []
        if result["success"] and archive_to_personal:
            fam = str(analysis["classification"].get("part_family") or "GENERAL")
            intents_by_id = {i["intent_id"]: i for i in analysis["intents"]}
            # Record feature selection habits
            self.store.record_selection_habits(
                profile_id=profile_id,
                part_family=fam,
                shown_intents=analysis["intents"],
                selected_items=selections,
            )
            # Save drawing snapshot for Clone-from-Similar-Drawing
            snap = self.store.save_drawing_snapshot(
                profile_id=profile_id,
                customer_id=customer_id,
                part_name=part_name,
                part_family=fam,
                material_process=material_process,
                structural_signature=analysis["structural_signature"],
                selections=selections,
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
