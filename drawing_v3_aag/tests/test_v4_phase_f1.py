"""Phase F1 (Backend) fidelity hardening tests.

Covers:
  - GAP-09: Tight analytical optimal B-Rep bounding box immune to mesh deflection inflation.
  - GAP-01: Full-assembly '__full_assembly__' STEP resolution & assembly_hint detection.
  - GAP-02: Elimination of TIER_S_SEMANTIC_CORE phantom noise & cross-size donor tolerance guard.
  - GAP-16: Unified smart tolerance recommendation aligned with Top-1/Top-5 similar drawings
            (including preservation of reference drawing general tolerance mode='NONE').
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCC.Core.BRepMesh import BRepMesh_IncrementalMesh
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeCylinder
from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt
from OCC.Core.STEPControl import STEPControl_AsIs, STEPControl_Writer

from drawing_v3_aag.engine.brep_aag import BRepAAG, _shape_bbox
from drawing_v3_aag.engine.personalization_store import V3PersonalizationStore
from drawing_v3_aag.engine.tolerance_engine import V3ToleranceEngine
from drawing_v3_aag.engine.v3_main import V3EngineService
from drawing_v3_aag.historical_v3.schema_store import HistoricalToleranceStoreV3


def _make_stepped_impeller_like_shape():
    """Create a synthetic rotational part with OD=111.40, H=22.40, bore=37.60,
    boss=24.00, and extra stepped features (OD=47.60, bore=2.95) for general tests.
    """
    ax_z = gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0))
    outer = BRepPrimAPI_MakeCylinder(ax_z, 55.70, 18.40).Shape()
    hub = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), 23.80, 22.40
    ).Shape()
    body = BRepAlgoAPI_Fuse(outer, hub).Shape()
    boss = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), 12.00, 22.40
    ).Shape()
    body = BRepAlgoAPI_Fuse(body, boss).Shape()
    # Main bore Ø37.60 through lower section
    bore = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0.0, 0.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 18.80, 12.00
    ).Shape()
    body = BRepAlgoAPI_Cut(body, bore).Shape()
    # Small offset hole Ø2.95
    pin_hole = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(35.0, 0.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 1.475, 25.00
    ).Shape()
    body = BRepAlgoAPI_Cut(body, pin_hole).Shape()
    return body


def _write_step(shape, path: Path) -> Path:
    writer = STEPControl_Writer()
    writer.Transfer(shape, STEPControl_AsIs)
    status = writer.Write(str(path))
    if status != 1:
        raise RuntimeError(f"Failed to write synthetic STEP: {path}")
    return path


def _seed_synthetic_hist_db(db_path: Path) -> HistoricalToleranceStoreV3:
    store = HistoricalToleranceStoreV3(db_path)
    store.upsert_drawing({
        "drawing_file": "SYNTH-REF01.dxf",
        "dxf_path": "SYNTH-REF01.dxf",
        "part_family": "BLADE_IMPELLER",
        "title_raw": "Impeller Assembly",
        "material_process": "PLASTIC_INJECTION",
        "material_raw": "PBT",
        "drawing_domain": "CORE_MECHANICAL",
        "extracted_at": "2026-01-01T00:00:00Z",
    })
    store.upsert_drawing({
        "drawing_file": "SYNTH-SIM02.dxf",
        "dxf_path": "SYNTH-SIM02.dxf",
        "part_family": "BLADE_IMPELLER",
        "title_raw": "Impeller Variant",
        "material_process": "PLASTIC_INJECTION",
        "material_raw": "PBT",
        "drawing_domain": "CORE_MECHANICAL",
        "extracted_at": "2026-01-01T00:00:00Z",
    })
    store.upsert_drawing({
        "drawing_file": "SYNTH-UNREL99.dxf",
        "dxf_path": "SYNTH-UNREL99.dxf",
        "part_family": "BLADE_IMPELLER",
        "title_raw": "Unrelated Part",
        "material_process": "PLASTIC_INJECTION",
        "material_raw": "PBT",
        "drawing_domain": "CORE_MECHANICAL",
        "extracted_at": "2026-01-01T00:00:00Z",
    })
    store.upsert_cases_batch([
        # Reference drawing SYNTH-REF01: explicit OD, bore, height; general tol on boss Ø24.0
        {
            "case_id": "C_REF_OD",
            "drawing_file": "SYNTH-REF01.dxf",
            "drawing_domain": "CORE_MECHANICAL",
            "part_family": "BLADE_IMPELLER",
            "material_process": "PLASTIC_INJECTION",
            "dimension_category": "DIAMETER",
            "feature_role": "outer_diameter",
            "nominal_value": 111.40,
            "tol_mode": "SYMMETRIC",
            "upper_dev": 0.10,
            "lower_dev": -0.10,
            "is_explicit_tol": 1,
            "is_reference": 0,
            "evidence_tier": "AUTO_2D_HIGH",
            "retrieval_eligible": 1,
            "confidence": 0.90,
        },
        {
            "case_id": "C_REF_BORE",
            "drawing_file": "SYNTH-REF01.dxf",
            "drawing_domain": "CORE_MECHANICAL",
            "part_family": "BLADE_IMPELLER",
            "material_process": "PLASTIC_INJECTION",
            "dimension_category": "DIAMETER",
            "feature_role": "bore_id",
            "nominal_value": 37.60,
            "tol_mode": "ASYMMETRIC",
            "upper_dev": 0.05,
            "lower_dev": 0.00,
            "is_explicit_tol": 1,
            "is_reference": 0,
            "evidence_tier": "AUTO_2D_HIGH",
            "retrieval_eligible": 1,
            "confidence": 0.90,
        },
        {
            "case_id": "C_REF_H",
            "drawing_file": "SYNTH-REF01.dxf",
            "drawing_domain": "CORE_MECHANICAL",
            "part_family": "BLADE_IMPELLER",
            "material_process": "PLASTIC_INJECTION",
            "dimension_category": "LINEAR",
            "feature_role": "overall_height",
            "nominal_value": 22.40,
            "tol_mode": "ASYMMETRIC",
            "upper_dev": 0.00,
            "lower_dev": -0.20,
            "is_explicit_tol": 1,
            "is_reference": 0,
            "evidence_tier": "AUTO_2D_HIGH",
            "retrieval_eligible": 1,
            "confidence": 0.90,
        },
        {
            "case_id": "C_REF_BOSS_GEN",
            "drawing_file": "SYNTH-REF01.dxf",
            "drawing_domain": "CORE_MECHANICAL",
            "part_family": "BLADE_IMPELLER",
            "material_process": "PLASTIC_INJECTION",
            "dimension_category": "DIAMETER",
            "feature_role": "boss_od",
            "nominal_value": 24.00,
            "tol_mode": "NONE",
            "upper_dev": None,
            "lower_dev": None,
            "is_explicit_tol": 0,
            "is_reference": 0,
            "evidence_tier": "VERIFIED_3D_AAG",
            "retrieval_eligible": 0,
            "confidence": 0.92,
        },
        {
            "case_id": "C_REF_STEP",
            "drawing_file": "SYNTH-REF01.dxf",
            "drawing_domain": "CORE_MECHANICAL",
            "part_family": "BLADE_IMPELLER",
            "material_process": "PLASTIC_INJECTION",
            "dimension_category": "LINEAR",
            "feature_role": "step_height",
            "nominal_value": 18.40,
            "tol_mode": "SYMMETRIC",
            "upper_dev": 0.05,
            "lower_dev": -0.05,
            "is_explicit_tol": 1,
            "is_reference": 0,
            "evidence_tier": "AUTO_2D_HIGH",
            "retrieval_eligible": 1,
            "confidence": 0.88,
        },
        # Medium-sim drawing SYNTH-SIM02: wall thickness 2.00 ±0.08
        {
            "case_id": "C_SIM2_WALL",
            "drawing_file": "SYNTH-SIM02.dxf",
            "drawing_domain": "CORE_MECHANICAL",
            "part_family": "BLADE_IMPELLER",
            "material_process": "PLASTIC_INJECTION",
            "dimension_category": "LINEAR",
            "feature_role": "wall_thickness",
            "nominal_value": 2.00,
            "tol_mode": "SYMMETRIC",
            "upper_dev": 0.08,
            "lower_dev": -0.08,
            "is_explicit_tol": 1,
            "is_reference": 0,
            "evidence_tier": "AUTO_2D_HIGH",
            "retrieval_eligible": 1,
            "confidence": 0.88,
        },
        {
            "case_id": "C_SIM2_OD",
            "drawing_file": "SYNTH-SIM02.dxf",
            "drawing_domain": "CORE_MECHANICAL",
            "part_family": "BLADE_IMPELLER",
            "material_process": "PLASTIC_INJECTION",
            "dimension_category": "DIAMETER",
            "feature_role": "outer_diameter",
            "nominal_value": 111.40,
            "tol_mode": "SYMMETRIC",
            "upper_dev": 0.15,
            "lower_dev": -0.15,
            "is_explicit_tol": 1,
            "is_reference": 0,
            "evidence_tier": "AUTO_2D_HIGH",
            "retrieval_eligible": 1,
            "confidence": 0.88,
        },
        # Unrelated VERIFIED_3D_AAG drawing trying to hijack OD, boss general tol, and wall thickness
        {
            "case_id": "C_UNREL_OD",
            "drawing_file": "SYNTH-UNREL99.dxf",
            "drawing_domain": "CORE_MECHANICAL",
            "part_family": "BLADE_IMPELLER",
            "material_process": "PLASTIC_INJECTION",
            "dimension_category": "DIAMETER",
            "feature_role": "outer_diameter",
            "nominal_value": 111.40,
            "tol_mode": "SYMMETRIC",
            "upper_dev": 0.25,
            "lower_dev": -0.25,
            "is_explicit_tol": 1,
            "is_reference": 0,
            "evidence_tier": "VERIFIED_3D_AAG",
            "retrieval_eligible": 1,
            "confidence": 0.95,
        },
        {
            "case_id": "C_UNREL_BOSS",
            "drawing_file": "SYNTH-UNREL99.dxf",
            "drawing_domain": "CORE_MECHANICAL",
            "part_family": "BLADE_IMPELLER",
            "material_process": "PLASTIC_INJECTION",
            "dimension_category": "DIAMETER",
            "feature_role": "boss_od",
            "nominal_value": 24.00,
            "tol_mode": "SYMMETRIC",
            "upper_dev": 0.03,
            "lower_dev": -0.03,
            "is_explicit_tol": 1,
            "is_reference": 0,
            "evidence_tier": "VERIFIED_3D_AAG",
            "retrieval_eligible": 1,
            "confidence": 0.95,
        },
        {
            "case_id": "C_UNREL_WALL",
            "drawing_file": "SYNTH-UNREL99.dxf",
            "drawing_domain": "CORE_MECHANICAL",
            "part_family": "BLADE_IMPELLER",
            "material_process": "PLASTIC_INJECTION",
            "dimension_category": "LINEAR",
            "feature_role": "wall_thickness",
            "nominal_value": 2.00,
            "tol_mode": "SYMMETRIC",
            "upper_dev": 0.02,
            "lower_dev": -0.02,
            "is_explicit_tol": 1,
            "is_reference": 0,
            "evidence_tier": "VERIFIED_3D_AAG",
            "retrieval_eligible": 1,
            "confidence": 0.95,
        },
    ])
    return store


class TestGap09BBoxPrecision(unittest.TestCase):
    def test_optimal_bbox_immune_to_coarse_triangulation_inflation(self):
        ax_z = gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0))
        cyl = BRepPrimAPI_MakeCylinder(ax_z, 55.70, 22.40).Shape()

        bmin_pre, bmax_pre = _shape_bbox(cyl)
        sz_pre = [bmax_pre[i] - bmin_pre[i] for i in range(3)]
        self.assertAlmostEqual(sz_pre[0], 111.40, delta=0.05)
        self.assertAlmostEqual(sz_pre[1], 111.40, delta=0.05)
        self.assertAlmostEqual(sz_pre[2], 22.40, delta=0.05)

        # Apply coarse triangulation (deflection=0.60mm); previously inflated bbox by >0.6mm!
        BRepMesh_IncrementalMesh(cyl, 0.60, False, 0.5, True)
        bmin_post, bmax_post = _shape_bbox(cyl)
        sz_post = [bmax_post[i] - bmin_post[i] for i in range(3)]
        self.assertAlmostEqual(sz_post[0], 111.40, delta=0.05)
        self.assertAlmostEqual(sz_post[1], 111.40, delta=0.05)
        self.assertAlmostEqual(sz_post[2], 22.40, delta=0.05)

        aag = BRepAAG(cyl)
        self.assertAlmostEqual(aag.size[0], 111.40, delta=0.05)
        self.assertAlmostEqual(aag.size[1], 111.40, delta=0.05)
        self.assertAlmostEqual(aag.size[2], 22.40, delta=0.05)


class TestGap01FullAssemblyResolutionAndHint(unittest.TestCase):
    def test_safe_segment_allows_full_assembly_token(self):
        from web_app.backend.v3_aag_api import _safe_segment

        self.assertEqual(_safe_segment("__full_assembly__", "part_id"), "__full_assembly__")

    def test_resolve_part_step_for_v3_full_assembly_priority(self):
        from web_app.backend import server

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models_dir = root / "models"
            output_dir = root / "output"
            models_dir.mkdir(parents=True)
            (output_dir / "ASSY_SAMPLE_abc123" / "_parts").mkdir(parents=True)

            # Create child part and root uploaded full assembly
            child_stp = output_dir / "ASSY_SAMPLE_abc123" / "_parts" / "CHILD_1.stp"
            child_stp.write_text("ISO-10303-21;", encoding="utf-8")
            root_stp = models_dir / "ASSY_SAMPLE_abc123.stp"
            root_stp.write_text("ISO-10303-21;", encoding="utf-8")

            with patch.object(server, "MODELS_DIR", str(models_dir)), patch.object(
                server, "OUTPUT_DIR", str(output_dir)
            ):
                resolved_full = server._resolve_part_step_for_v3("ASSY_SAMPLE_abc123", "__full_assembly__")
                self.assertEqual(resolved_full.resolve(), root_stp.resolve())
                resolved_child = server._resolve_part_step_for_v3("ASSY_SAMPLE_abc123", "CHILD_1")
                self.assertEqual(resolved_child.resolve(), child_stp.resolve())

            # Test hash-suffixed user-upload directory resolution under MODELS_DIR/_users/<uid>/<job_id>/
            root_stp.unlink()
            user_job_dir = models_dir / "_users" / "user-1" / "abc123-full-uuid"
            user_job_dir.mkdir(parents=True)
            uploaded_stp = user_job_dir / "ASSY_SAMPLE.stp"
            uploaded_stp.write_text("ISO-10303-21;", encoding="utf-8")
            with patch.object(server, "MODELS_DIR", str(models_dir)), patch.object(
                server, "OUTPUT_DIR", str(output_dir)
            ):
                resolved_user = server._resolve_part_step_for_v3("ASSY_SAMPLE_abc123", "__full_assembly__")
                self.assertEqual(resolved_user.resolve(), uploaded_stp.resolve())

    def test_assembly_hint_triggers_on_child_part_and_suppresses_on_full_assembly(self):
        from web_app.backend.v3_aag_api import _compute_assembly_hint

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "hist.db"
            _seed_synthetic_hist_db(db_path)
            svc = V3EngineService(runs_dir=root / "runs", historical_db_path=db_path)

            fake_analysis = {
                "aag_summary": {"size": [111.40, 111.40, 18.40]},
                "classification": {
                    "part_family": "IMPELLER_BLADE",
                    "is_rotationally_symmetric": True,
                    "primary_axis": [0.0, 0.0, 1.0],
                },
                "similar_drawings": [
                    {
                        "source_type": "COMPANY_HISTORICAL",
                        "drawing_file": "SYNTH-REF01.dxf",
                        "part_name": "SYNTH-REF01",
                        "title_raw": "Impeller Assembly",
                        "similarity": 0.65,
                        "selections": [],
                    }
                ],
            }
            hint_child = _compute_assembly_hint(fake_analysis, "CHILD_BLADE", svc)
            self.assertIsNotNone(hint_child)
            self.assertTrue(hint_child["recommended"])
            self.assertEqual(hint_child["ref_drawing"], "SYNTH-REF01.dxf")
            self.assertAlmostEqual(hint_child["ref_height_mm"], 22.40, delta=0.05)
            self.assertAlmostEqual(hint_child["part_height_mm"], 18.40, delta=0.05)

            # Full assembly must never show assembly_hint
            self.assertIsNone(_compute_assembly_hint(fake_analysis, "__full_assembly__", svc))

            # Matching height non-assembly single part must not show assembly_hint
            fake_single = {
                "aag_summary": {"size": [111.40, 111.40, 22.40]},
                "classification": {
                    "part_family": "IMPELLER_BLADE",
                    "is_rotationally_symmetric": True,
                    "primary_axis": [0.0, 0.0, 1.0],
                },
                "similar_drawings": [
                    {
                        "source_type": "COMPANY_HISTORICAL",
                        "drawing_file": "SYNTH-REF01.dxf",
                        "part_name": "SYNTH-REF01",
                        "title_raw": "Single Impeller",
                        "similarity": 0.92,
                        "selections": [],
                    }
                ],
            }
            self.assertIsNone(_compute_assembly_hint(fake_single, "CHILD_BLADE", svc))


class TestGap02NoPhantomNoiseAndCrossSizeGuard(unittest.TestCase):
    def test_high_fidelity_twin_and_medium_sim_suppress_phantom_tier_s_and_cross_size_transfer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "hist.db"
            _seed_synthetic_hist_db(db_path)
            svc = V3EngineService(runs_dir=root / "runs", historical_db_path=db_path)

            shape = _make_stepped_impeller_like_shape()
            stp_twin = _write_step(shape, root / "SYNTH-REF01.stp")
            res_twin = svc.map_company_drawing_rules(stp_twin, "SYNTH-REF01.dxf")
            tier_s_twin = [m for m in res_twin["matched_items"] if m["match_tier"] == "TIER_S_SEMANTIC_CORE"]
            # High-fidelity exact-stem twin: zero extra phantom diameters/heights injected!
            self.assertEqual(len(tier_s_twin), 0, f"Unexpected TIER_S phantoms in twin mode: {tier_s_twin}")

            # Cross-size guard check on every matched/supplemented item: never transfer Ø37.6 bore tol onto Ø2.95 hole!
            stp_child = _write_step(shape, root / "PART_CHILD_DIFFNAME.stp")
            res_med = svc.map_company_drawing_rules(stp_child, "SYNTH-REF01.dxf")
            for item in res_med["matched_items"]:
                if item["match_tier"] == "TIER_S_SEMANTIC_CORE" and item["has_explicit_tol"]:
                    in_nom = float(item["intent_nominal"])
                    src_nom = float(item["source_nominal"])
                    self.assertLessEqual(abs(in_nom - src_nom), 8.0)
                    self.assertLessEqual(abs(in_nom - src_nom) / max(src_nom, 1.0), 0.20)
                if abs(float(item["intent_nominal"]) - 2.95) < 0.2:
                    self.assertFalse(
                        item["has_explicit_tol"],
                        f"2.95mm hole must never inherit 37.6mm bore tolerance: {item}",
                    )


class TestGap16UnifiedSmartToleranceRecommendation(unittest.TestCase):
    def test_direct_ref_explicit_and_general_tol_preservation_and_continuous_sim_weighting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "hist.db"
            _seed_synthetic_hist_db(db_path)
            pstore = V3PersonalizationStore(root / "personal.db")
            engine = V3ToleranceEngine(pstore, v3_historical_db_path=str(db_path))

            intents = [
                {
                    "intent_id": "INT_OD",
                    "name": "Outer Diameter",
                    "dim_type": "DIAMETER",
                    "measurement_role": "REVOLVED_ENVELOPE_OD",
                    "nominal_value": 111.40,
                    "verification": {"status": "AUTO_VERIFIED"},
                },
                {
                    "intent_id": "INT_BOSS_GEN",
                    "name": "Boss OD",
                    "dim_type": "DIAMETER",
                    "measurement_role": "ANNULAR_OUTER_DIAMETER",
                    "nominal_value": 24.00,
                    "verification": {"status": "AUTO_VERIFIED"},
                },
                {
                    "intent_id": "INT_WALL_SIM2",
                    "name": "Wall Thickness",
                    "dim_type": "LINEAR",
                    "measurement_role": "PLANAR_WALL_THICKNESS",
                    "nominal_value": 2.00,
                    "verification": {"status": "AUTO_VERIFIED"},
                },
            ]

            # Top-1 at sim=0.64 (below old destructive 0.65 / 0.72 cutoffs!), Top-2 at sim=0.58
            res = engine.recommend_for_intents(
                intents,
                part_family="IMPELLER_BLADE",
                similar_drawing_scores={"SYNTH-REF01.dxf": 0.64, "SYNTH-SIM02.dxf": 0.58},
                ranked_similar_drawings=[
                    ("SYNTH-REF01.dxf", 0.64, False),
                    ("SYNTH-SIM02.dxf", 0.58, False),
                ],
            )
            recs = res["recommendations"]

            # Case A: Top-1 explicit tolerance (±0.10) beats unrelated VERIFIED_3D_AAG (±0.25)
            r_od = recs["INT_OD"]
            self.assertEqual(r_od["source_drawing"], "SYNTH-REF01.dxf")
            self.assertAlmostEqual(r_od["tolerance_config"]["upper_dev"], 0.10, places=4)
            self.assertGreaterEqual(r_od["confidence"], 0.85)

            # Case B: Top-1 general tolerance (mode='NONE' on Ø24.00) is PRESERVED — NOT overwritten by ±0.03!
            r_boss = recs["INT_BOSS_GEN"]
            self.assertEqual(r_boss["recommended_mode"], "NONE")
            self.assertTrue(r_boss["is_general_tolerance_confirmed"])
            self.assertEqual(r_boss["matched_reference_drawing"], "SYNTH-REF01.dxf")
            self.assertEqual(r_boss["reference_cases"][0]["drawing_ref"], "SYNTH-REF01")

            # Continuous sim weighting: Top-2 (sim=0.58, ±0.08) beats unrelated VERIFIED_3D_AAG (±0.02)!
            r_wall = recs["INT_WALL_SIM2"]
            self.assertEqual(r_wall["source_drawing"], "SYNTH-SIM02.dxf")
            self.assertAlmostEqual(r_wall["tolerance_config"]["upper_dev"], 0.08, places=4)

            # Explicit user lock via reference_drawing_file promotes SYNTH-SIM02.dxf to rank 0!
            res_locked = engine.recommend_for_intents(
                intents,
                part_family="IMPELLER_BLADE",
                similar_drawing_scores={"SYNTH-REF01.dxf": 0.64, "SYNTH-SIM02.dxf": 0.58},
                reference_drawing_file="SYNTH-SIM02.dxf",
            )
            r_od_locked = res_locked["recommendations"]["INT_OD"]
            self.assertEqual(r_od_locked["source_drawing"], "SYNTH-SIM02.dxf")
            self.assertAlmostEqual(r_od_locked["tolerance_config"]["upper_dev"], 0.15, places=4)

    def test_api_recommend_tolerances_forwards_reference_drawing_file(self):
        from web_app.backend import v3_aag_api

        captured: dict = {}

        class _StubSvc:
            def recommend_tolerances(self, stp_path, **kwargs):
                captured.update(kwargs)
                return {"ok": True, "recommendations": {}}

        class _StubUser:
            id = "u-test"

        with patch.object(v3_aag_api, "_resolve_model_step", return_value=Path("fake.stp")), patch.object(
            v3_aag_api, "get_v3_service", return_value=_StubSvc()
        ):
            v3_aag_api.recommend_tolerances_v3(
                body={
                    "model_id": "M1",
                    "part_id": "__full_assembly__",
                    "reference_drawing_file": "SYNTH-REF01.dxf",
                },
                current_user=_StubUser(),
            )
        self.assertEqual(captured.get("reference_drawing_file"), "SYNTH-REF01.dxf")


if __name__ == "__main__":
    unittest.main()
