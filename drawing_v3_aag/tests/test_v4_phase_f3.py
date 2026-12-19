"""Phase F3 (3D Geometry Feature Extraction & 6-Face Multi-View Anchors) tests.

Covers:
  - GAP-04: Circular angular deduplication, physical count guard (count <= round(360/pitch)),
            preservation of ALL radial bands (inner/intermediate/outer), phase offset angles,
            and 1-to-1 multi-band angular matching in V3EngineService.map_company_drawing_rules().
  - GAP-05: Universal extraction of shallow circular recesses/orbital PCDs and fine axial steps
            (0.50 <= step < 1.50 mm) with auto_selected=False on cold start.
  - GAP-17: Complete 6-face orthographic + section anchors_by_view, available_views,
            default_views, and recommended_view on rotational and prismatic multi-face shapes.
"""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt
from OCC.Core.STEPControl import STEPControl_AsIs, STEPControl_Writer

from drawing_v3_aag.engine.intent_builder import (
    CANONICAL_VIEWS,
    ORTHO_VIEWS,
    _view_basis_6,
    build_v3_analysis,
)
from drawing_v3_aag.engine.radial_band_pattern_features import (
    build_radial_band_candidate_rules,
    detect_radial_pattern_bands,
    enforce_physical_pattern_count,
)
from drawing_v3_aag.engine.v3_main import V3EngineService
from drawing_v3_aag.historical_v3.schema_store import HistoricalToleranceStoreV3


def _write_step(shape, path: Path) -> Path:
    writer = STEPControl_Writer()
    writer.Transfer(shape, STEPControl_AsIs)
    status = writer.Write(str(path))
    if status != 1:
        raise RuntimeError(f"Failed to write synthetic STEP: {path}")
    return path


def _make_radial_line(cx: float, cy: float, r_in: float, r_out: float, angle_deg: float) -> dict:
    rad = math.radians(angle_deg)
    return {
        "type": "line",
        "p1": (cx + r_in * math.cos(rad), cy + r_in * math.sin(rad)),
        "p2": (cx + r_out * math.cos(rad), cy + r_out * math.sin(rad)),
    }


def _make_synthetic_multiband_view(
    *,
    band_specs: list[tuple[float, float, list[float], float]],
    span: float = 100.0,
    noisy_duplicates: bool = False,
) -> dict:
    """Build a synthetic 2D projected view with concentric circles & radial slot boundary lines.

    Each entry in ``band_specs`` is ``(r_in, r_out, element_center_angles, element_half_width_deg)``.
    """
    cx, cy = 0.0, 0.0
    half = span * 0.5
    visible: list[dict] = [
        {"type": "circle", "center": (cx, cy), "radius": half, "is_arc": False},
        {"type": "circle", "center": (cx, cy), "radius": half * 0.4, "is_arc": False},
    ]
    for r_in, r_out, centers, half_w in band_specs:
        for c_ang in centers:
            for side in (-half_w, +half_w):
                a = (c_ang + side) % 360.0
                visible.append(_make_radial_line(cx, cy, r_in, r_out, a))
                if noisy_duplicates:
                    # Simulate duplicate chamfer/fillet side edge within 0.25 deg
                    visible.append(_make_radial_line(cx, cy, r_in, r_out, (a + 0.22) % 360.0))
    return {
        "bbox": (-half, -half, half, half),
        "visible": visible,
        "hidden": [],
    }


def _make_shallow_recess_and_microstep_shape():
    """Synthetic rotational disk with:
    - Outer cylinder Ø60.0 × 10.0 mm
    - Main through bore Ø24.0
    - Coaxial blind counterbore Ø32.0 × 0.70 mm deep (fine axial step)
    - Coaxial shallow circular recess Ø16.0 × 0.12 mm deep (shallow recess on top face)
    - Off-axis shallow circular mark Ø4.0 × 0.10 mm deep at R=11.0 mm (orbital PCD Ø22.00)
    """
    ax_z = gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0))
    disk = BRepPrimAPI_MakeCylinder(ax_z, 30.0, 10.0).Shape()
    # Main bore Ø24.0 through
    bore = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0.0, 0.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 12.0, 12.0
    ).Shape()
    shape = BRepAlgoAPI_Cut(disk, bore).Shape()
    # Coaxial counterbore Ø32.0 × 0.70 mm deep from z=10.0 down to z=9.30
    cbore = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0.0, 0.0, 9.30), gp_Dir(0.0, 0.0, 1.0)), 16.0, 1.20
    ).Shape()
    shape = BRepAlgoAPI_Cut(shape, cbore).Shape()
    # Shallow coaxial boss/recess Ø16.0 × 0.12 mm raised on bottom face (z=-0.12..0.0)
    # Wait: use a shallow recess on an annular boss around Ø24 bore? Better: Ø40.0 × 0.12 mm shallow recess
    # on bottom face (z=0.0..0.12) PLUS a solid plate portion with Ø16.0 × 0.12 mm shallow recess!
    # Keep bore Ø10.0 so Ø16.0 × 0.12 mm recess sits cleanly on z=0.0..0.12!
    disk2 = BRepPrimAPI_MakeCylinder(ax_z, 30.0, 10.0).Shape()
    bore2 = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0.0, 0.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 5.0, 12.0
    ).Shape()
    shape = BRepAlgoAPI_Cut(disk2, bore2).Shape()
    # Coaxial counterbore Ø22.0 × 0.70 mm deep from z=9.30..10.00
    cbore2 = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0.0, 0.0, 9.30), gp_Dir(0.0, 0.0, 1.0)), 11.0, 1.20
    ).Shape()
    shape = BRepAlgoAPI_Cut(shape, cbore2).Shape()
    # Shallow coaxial recess Ø16.0 × 0.12 mm deep from z=0.0..0.12
    shallow_rec = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0.0, 0.0, -0.20), gp_Dir(0.0, 0.0, 1.0)), 8.0, 0.32
    ).Shape()
    shape = BRepAlgoAPI_Cut(shape, shallow_rec).Shape()
    # Off-axis shallow circular mark Ø4.0 × 0.10 mm deep at R=14.0 mm -> orbital PCD Ø28.00
    off_mark = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(14.0, 0.0, -0.20), gp_Dir(0.0, 0.0, 1.0)), 2.0, 0.30
    ).Shape()
    shape = BRepAlgoAPI_Cut(shape, off_mark).Shape()
    return shape


def _make_rotational_casing_shape():
    """Synthetic Z-axis rotational stepped sleeve (classified as CASING_RING, is_rotationally_symmetric=True)."""
    from OCC.Core.BRepFilletAPI import BRepFilletAPI_MakeFillet
    from OCC.Core.TopAbs import TopAbs_EDGE
    from OCC.Core.TopExp import TopExp_Explorer
    from OCC.Core.TopoDS import topods

    ax_z = gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0))
    outer = BRepPrimAPI_MakeCylinder(ax_z, 30.0, 26.0).Shape()
    bore = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0.0, 0.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 22.0, 28.0
    ).Shape()
    ring = BRepAlgoAPI_Cut(outer, bore).Shape()
    # Add outer edge fillet so cylinder+torus faces dominate (plane_ratio < 0.5 -> CASING_RING)
    fillet = BRepFilletAPI_MakeFillet(ring)
    exp = TopExp_Explorer(ring, TopAbs_EDGE)
    while exp.More():
        fillet.Add(1.0, topods.Edge(exp.Current()))
        exp.Next()
    return fillet.Shape()


def _make_multiface_prismatic_housing():
    """Synthetic 80 × 60 × 40 mm prismatic housing with blind holes on Z, Y, and X faces."""
    box = BRepPrimAPI_MakeBox(gp_Pnt(-40.0, -30.0, -20.0), 80.0, 60.0, 40.0).Shape()
    # Z-axis hole Ø12 on +Z face
    hz = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0.0, 0.0, 5.0), gp_Dir(0.0, 0.0, 1.0)), 6.0, 20.0
    ).Shape()
    shape = BRepAlgoAPI_Cut(box, hz).Shape()
    # Y-axis hole Ø10 on -Y (bottom) face
    hy = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(15.0, -32.0, 0.0), gp_Dir(0.0, 1.0, 0.0)), 5.0, 14.0
    ).Shape()
    shape = BRepAlgoAPI_Cut(shape, hy).Shape()
    # X-axis hole Ø8 on +X (left/right) face
    hx = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(28.0, 0.0, 0.0), gp_Dir(1.0, 0.0, 0.0)), 4.0, 15.0
    ).Shape()
    shape = BRepAlgoAPI_Cut(shape, hx).Shape()
    return shape


class TestPhaseF3RadialBands(unittest.TestCase):
    """Task 1 (GAP-04): Radial band deduplication, physical count guard, multi-band & phase offsets."""

    def test_physical_count_guard_never_exceeds_360_over_pitch(self):
        self.assertEqual(enforce_physical_pattern_count(14, 30.0), 12)
        self.assertEqual(enforce_physical_pattern_count(12, 30.0), 12)
        self.assertEqual(enforce_physical_pattern_count(10, 30.0), 10)
        self.assertEqual(enforce_physical_pattern_count(13, 20.0), 13)
        self.assertEqual(enforce_physical_pattern_count(9, 60.0), 6)

    def test_multiband_dedup_intermediate_preservation_and_phase_offset(self):
        # Band 1 (inner): 14 non-uniform ribs (10 on 30° lattice + 4 at ±10° from 0°/180°) with duplicate noise edges
        inner_centers = [10, 30, 60, 90, 120, 150, 170, 190, 210, 240, 270, 300, 330, 350]
        # Band 2 (intermediate): 8 uniform slots at 45° pitch
        mid_centers = [i * 45.0 for i in range(8)]
        # Band 3 (outer): 12 uniform slots at 30° pitch (shifted 15° from 0°)
        outer_centers = [15.0 + i * 30.0 for i in range(12)]

        view = _make_synthetic_multiband_view(
            band_specs=[
                (11.0, 15.0, inner_centers, 1.2),
                (18.0, 21.0, mid_centers, 4.0),
                (24.0, 26.5, outer_centers, 3.0),
            ],
            span=100.0,
            noisy_duplicates=True,
        )
        res = detect_radial_pattern_bands(view)
        self.assertTrue(res["resolved"])
        self.assertEqual(res["pattern_count"], 3, "ALL 3 concentric bands (inner/intermediate/outer) must be preserved")

        roles = [p["radial_role"] for p in res["patterns"]]
        self.assertEqual(
            roles,
            ["INNER_HUB_SLOT_PATTERN", "INTERMEDIATE_RADIAL_PATTERN", "OUTER_ANNULAR_SLOT_PATTERN"],
        )

        # Physical guard: inner 30° band must report count=10 (NEVER 14!)
        p_inner, p_mid, p_outer = res["patterns"]
        self.assertAlmostEqual(p_inner["center_pitch_angle"], 30.0, delta=0.5)
        self.assertEqual(p_inner["pitch_pattern_count"], 10)
        self.assertLessEqual(
            p_inner["pitch_pattern_count"], int(round(360.0 / p_inner["center_pitch_angle"]))
        )

        # Intermediate 8-slot 45° band preserved
        self.assertAlmostEqual(p_mid["center_pitch_angle"], 45.0, delta=0.5)
        self.assertEqual(p_mid["pitch_pattern_count"], 8)

        # Outer 12-slot 30° band preserved
        self.assertAlmostEqual(p_outer["center_pitch_angle"], 30.0, delta=0.5)
        self.assertEqual(p_outer["pitch_pattern_count"], 12)

        # Candidate rules must include ALL 3 bands + phase offset 10.0°
        rules = build_radial_band_candidate_rules(res, "front")
        rule_by_id = {r["rule_id"]: r for r in rules}
        self.assertIn("inner_hub_slots.pitch_angle", rule_by_id)
        self.assertIn("radial_band_02.pitch_angle", rule_by_id)
        self.assertIn("outer_annular_slots.pitch_angle", rule_by_id)
        self.assertEqual(rule_by_id["inner_hub_slots.pitch_angle"]["pattern_count"], 10)
        self.assertEqual(rule_by_id["radial_band_02.pitch_angle"]["pattern_count"], 8)
        self.assertEqual(rule_by_id["outer_annular_slots.pitch_angle"]["pattern_count"], 12)

        # Phase offset 10.0° from datum axis detected & opted-out of cold start
        phase_rules = [r for r in rules if r.get("feature_type") == "RADIAL_BAND_PHASE_ANGLE"]
        self.assertTrue(
            any(abs(r["nominal_value"] - 10.0) <= 0.4 and r.get("cold_start_opt_out") for r in phase_rules),
            f"Expected 10.0° phase offset rule in {phase_rules}",
        )

    def test_uniform_odd_outer_band_preserves_full_and_half_gap(self):
        # Regression guard matching 13-20.0° and 10.0° half-angle geometry
        inner_centers = [i * 36.0 for i in range(10)]
        outer_centers = [i * (360.0 / 13.0) for i in range(13)]
        # Outer element width = 7.692° => gap = 20.0°, half-gap = 10.0°
        view = _make_synthetic_multiband_view(
            band_specs=[
                (10.0, 13.0, inner_centers, 3.0),
                (16.0, 18.0, outer_centers, (360.0 / 13.0 - 20.0) * 0.5),
            ],
            span=80.0,
        )
        res = detect_radial_pattern_bands(view)
        rules = {r["rule_id"]: r for r in build_radial_band_candidate_rules(res, "front")}
        self.assertIn("outer_annular_slots.full_angle", rules)
        self.assertIn("outer_annular_slots.half_angle", rules)
        self.assertAlmostEqual(rules["outer_annular_slots.full_angle"]["nominal_value"], 20.0, delta=0.25)
        self.assertEqual(rules["outer_annular_slots.full_angle"]["pattern_count"], 13)
        self.assertAlmostEqual(rules["outer_annular_slots.half_angle"]["nominal_value"], 10.0, delta=0.25)
        self.assertEqual(rules["outer_annular_slots.half_angle"]["pattern_count"], 1)


class TestPhaseF3ShallowAndMicroSteps(unittest.TestCase):
    """Task 2 (GAP-05): Shallow circular recess, orbital PCD & micro-step extraction with cold-start opt-out."""

    def test_shallow_recess_orbital_pcd_and_microstep_extraction_opt_out(self):
        shape = _make_shallow_recess_and_microstep_shape()
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            stp_path = _write_step(shape, td_p / "synth_disk_micro.stp")
            hist_db = td_p / "hist.db"
            store = HistoricalToleranceStoreV3(hist_db)
            store.upsert_drawing({
                "drawing_file": "SYNTH-MICRO01.dxf",
                "dxf_path": "SYNTH-MICRO01.dxf",
                "part_family": "BLADE_IMPELLER",
                "title_raw": "Synthetic Disk",
                "material_process": "PLASTIC_INJECTION",
                "material_raw": "PBT",
                "drawing_domain": "CORE_MECHANICAL",
                "extracted_at": "2026-01-01T00:00:00Z",
            })
            store.upsert_cases_batch([
                {
                    "case_id": "C_SHALLOW_16",
                    "drawing_file": "SYNTH-MICRO01.dxf",
                    "drawing_domain": "CORE_MECHANICAL",
                    "part_family": "BLADE_IMPELLER",
                    "material_process": "PLASTIC_INJECTION",
                    "dimension_category": "DIAMETER",
                    "feature_role": "bore_id",
                    "nominal_value": 16.0,
                    "tol_mode": "NONE",
                    "is_explicit_tol": 0,
                    "is_reference": 0,
                    "evidence_tier": "AUTO_2D_HIGH",
                    "retrieval_eligible": 0,
                    "confidence": 0.90,
                },
                {
                    "case_id": "C_ORBITAL_28",
                    "drawing_file": "SYNTH-MICRO01.dxf",
                    "drawing_domain": "CORE_MECHANICAL",
                    "part_family": "BLADE_IMPELLER",
                    "material_process": "PLASTIC_INJECTION",
                    "dimension_category": "DIAMETER",
                    "feature_role": "bore_id",
                    "nominal_value": 28.0,
                    "tol_mode": "NONE",
                    "is_explicit_tol": 0,
                    "is_reference": 0,
                    "evidence_tier": "AUTO_2D_HIGH",
                    "retrieval_eligible": 0,
                    "confidence": 0.90,
                },
                {
                    "case_id": "C_MICRO_070",
                    "drawing_file": "SYNTH-MICRO01.dxf",
                    "drawing_domain": "CORE_MECHANICAL",
                    "part_family": "BLADE_IMPELLER",
                    "material_process": "PLASTIC_INJECTION",
                    "dimension_category": "LINEAR",
                    "feature_role": "hole_depth",
                    "nominal_value": 0.70,
                    "tol_mode": "NONE",
                    "is_explicit_tol": 0,
                    "is_reference": 0,
                    "evidence_tier": "AUTO_2D_HIGH",
                    "retrieval_eligible": 0,
                    "confidence": 0.90,
                },
            ])

            svc = V3EngineService(td_p / "runs", historical_db_path=hist_db)
            analysis = svc.load_and_analyse(stp_path)
            intents = analysis["intents"]

            # 1. Verify Ø16.00 (direct shallow recess), Ø28.00 (orbital PCD), and 0.70 (coaxial fine step) extracted
            shallow_16 = [
                i for i in intents
                if i.get("measurement_role") == "SHALLOW_CIRCULAR_DIAMETER" and abs(i["nominal_value"] - 16.0) < 0.05
            ]
            orbital_28 = [
                i for i in intents
                if i.get("measurement_role") == "SHALLOW_CIRCULAR_DIAMETER" and abs(i["nominal_value"] - 28.0) < 0.05
            ]
            step_070 = [
                i for i in intents
                if i.get("dim_type") == "LINEAR"
                and i.get("measurement_role") in ("COAXIAL_FINE_STEP", "DATUM_STEP_SPAN")
                and abs(i["nominal_value"] - 0.70) < 0.05
            ]
            self.assertTrue(shallow_16, "Direct shallow circular recess Ø16.00 must be extracted")
            self.assertTrue(orbital_28, "Off-axis shallow mark orbital PCD Ø28.00 must be extracted")
            self.assertTrue(step_070, "Fine coaxial axial step 0.70 mm must be extracted")

            # 2. Verify ALL of them are auto_selected=False on cold start
            for it in shallow_16 + orbital_28 + step_070:
                self.assertFalse(it["default_selected"], f"{it['intent_id']} must NOT auto-select on cold start")
                self.assertFalse(it["selection_reason"]["auto_selected"])

            # 3. Verify reference drawing matching picks up ALL 3 cleanly
            mapped = svc.map_company_drawing_rules(stp_path, "SYNTH-MICRO01.dxf")
            matched_noms = sorted(round(m["intent_nominal"], 2) for m in mapped["matched_items"])
            self.assertIn(16.0, matched_noms)
            self.assertIn(28.0, matched_noms)
            self.assertIn(0.7, matched_noms)


class TestPhaseF3MultiBandMatching(unittest.TestCase):
    """Task 3 (GAP-04): 1-to-1 matching of multiple same-angle different-count radial bands."""

    def test_two_same_angle_different_count_bands_match_1_to_1(self):
        shape = _make_rotational_casing_shape()
        inner_centers = [10, 30, 60, 90, 120, 150, 170, 190, 210, 240, 270, 300, 330, 350]
        outer_centers = [15.0 + i * 30.0 for i in range(12)]
        synth_view = _make_synthetic_multiband_view(
            band_specs=[
                (11.0, 15.0, inner_centers, 1.2),
                (21.0, 23.0, outer_centers, 3.0),
            ],
            span=60.0,
        )

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            stp_path = _write_step(shape, td_p / "synth_multiband.stp")
            hist_db = td_p / "hist.db"
            store = HistoricalToleranceStoreV3(hist_db)
            store.upsert_drawing({
                "drawing_file": "SYNTH-ANG01.dxf",
                "dxf_path": "SYNTH-ANG01.dxf",
                "part_family": "BLADE_IMPELLER",
                "title_raw": "Synthetic Multi-Band",
                "material_process": "PLASTIC_INJECTION",
                "material_raw": "PBT",
                "drawing_domain": "CORE_MECHANICAL",
                "extracted_at": "2026-01-01T00:00:00Z",
            })
            store.upsert_cases_batch([
                {
                    "case_id": "C_ANG_12_30",
                    "drawing_file": "SYNTH-ANG01.dxf",
                    "drawing_domain": "CORE_MECHANICAL",
                    "part_family": "BLADE_IMPELLER",
                    "material_process": "PLASTIC_INJECTION",
                    "dimension_category": "ANGULAR",
                    "feature_role": "radial_slot_width_angle",
                    "nominal_value": 30.0,
                    "pattern_count": 12,
                    "tol_mode": "NONE",
                    "is_explicit_tol": 0,
                    "is_reference": 0,
                    "evidence_tier": "AUTO_2D_HIGH",
                    "retrieval_eligible": 0,
                    "confidence": 0.90,
                },
                {
                    "case_id": "C_ANG_10_30",
                    "drawing_file": "SYNTH-ANG01.dxf",
                    "drawing_domain": "CORE_MECHANICAL",
                    "part_family": "BLADE_IMPELLER",
                    "material_process": "PLASTIC_INJECTION",
                    "dimension_category": "ANGULAR",
                    "feature_role": "radial_slot_width_angle",
                    "nominal_value": 30.0,
                    "pattern_count": 10,
                    "tol_mode": "NONE",
                    "is_explicit_tol": 0,
                    "is_reference": 0,
                    "evidence_tier": "AUTO_2D_HIGH",
                    "retrieval_eligible": 0,
                    "confidence": 0.90,
                },
                {
                    "case_id": "C_ANG_PHASE_10",
                    "drawing_file": "SYNTH-ANG01.dxf",
                    "drawing_domain": "CORE_MECHANICAL",
                    "part_family": "BLADE_IMPELLER",
                    "material_process": "PLASTIC_INJECTION",
                    "dimension_category": "ANGULAR",
                    "feature_role": "angular_feature",
                    "nominal_value": 10.0,
                    "pattern_count": 1,
                    "tol_mode": "NONE",
                    "is_explicit_tol": 0,
                    "is_reference": 0,
                    "evidence_tier": "AUTO_2D_HIGH",
                    "retrieval_eligible": 0,
                    "confidence": 0.90,
                },
            ])

            svc = V3EngineService(td_p / "runs", historical_db_path=hist_db)
            with patch(
                "auto_2d_drawing.view_projector.ViewProjector.project_all_views",
                return_value={"front": synth_view, "top": {"bbox": (0, 0, 1, 1), "visible": [], "hidden": []}, "right": {"bbox": (0, 0, 1, 1), "visible": [], "hidden": []}},
            ):
                mapped = svc.map_company_drawing_rules(stp_path, "SYNTH-ANG01.dxf")

            ang_hits = [m for m in mapped["matched_items"] if m["dim_type"] == "ANGULAR"]
            self.assertEqual(len(ang_hits), 3, f"Expected all 3 angular cases matched 1-to-1, got {ang_hits}")
            by_case = {m["source_case_id"]: m for m in ang_hits}
            self.assertEqual(by_case["C_ANG_12_30"]["intent_id"], "outer_annular_slots.pitch_angle")
            self.assertEqual(by_case["C_ANG_12_30"]["pattern_count"], 12)
            self.assertEqual(by_case["C_ANG_10_30"]["intent_id"], "inner_hub_slots.pitch_angle")
            self.assertEqual(by_case["C_ANG_10_30"]["pattern_count"], 10)
            self.assertEqual(by_case["C_ANG_PHASE_10"]["pattern_count"], 1)
            self.assertAlmostEqual(by_case["C_ANG_PHASE_10"]["intent_nominal"], 10.0, delta=0.3)


class TestPhaseF3SixFaceAnchors(unittest.TestCase):
    """Task 4 (GAP-17): Complete 6-face + section anchors_by_view & available_views."""

    def test_bottom_view_basis_is_right_handed_orthonormal(self):
        for vn in ORTHO_VIEWS:
            b = _view_basis_6(vn)
            r, u, n = b["right"], b["up"], b["normal"]
            self.assertAlmostEqual(sum(x * x for x in r), 1.0, places=6)
            self.assertAlmostEqual(sum(x * x for x in u), 1.0, places=6)
            self.assertAlmostEqual(sum(x * x for x in n), 1.0, places=6)
            self.assertAlmostEqual(sum(r[i] * u[i] for i in range(3)), 0.0, places=6)
            self.assertAlmostEqual(sum(r[i] * n[i] for i in range(3)), 0.0, places=6)
            self.assertAlmostEqual(sum(u[i] * n[i] for i in range(3)), 0.0, places=6)
            # Right-handedness: (normal x right) == up (matching gp_Ax2)
            cx = n[1] * r[2] - n[2] * r[1]
            cy = n[2] * r[0] - n[0] * r[2]
            cz = n[0] * r[1] - n[1] * r[0]
            self.assertAlmostEqual(cx, u[0], places=6)
            self.assertAlmostEqual(cy, u[1], places=6)
            self.assertAlmostEqual(cz, u[2], places=6)

    def test_rotational_part_6face_and_section_anchors(self):
        shape = _make_shallow_recess_and_microstep_shape()
        analysis = build_v3_analysis(shape)
        intents = analysis["intents"]
        self.assertTrue(intents)

        for it in intents:
            self.assertIn("available_views", it)
            self.assertIn("default_views", it)
            self.assertIn("recommended_view", it)
            self.assertEqual(it["recommended_view"], it["preferred_view"])
            self.assertEqual(it["default_views"], [it["preferred_view"]])
            self.assertTrue(set(it["available_views"]).issubset(set(CANONICAL_VIEWS)))
            self.assertEqual(set(it["available_views"]), set(it["anchors_by_view"].keys()))

        # Coaxial OD Ø60 must have circular anchors on front/back and side-linear on top/bottom/left/right/section
        od_intents = [i for i in intents if i["dim_type"] == "DIAMETER" and abs(i["nominal_value"] - 60.0) < 0.1]
        self.assertTrue(od_intents)
        od = od_intents[0]
        self.assertEqual(set(od["available_views"]), set(CANONICAL_VIEWS))
        self.assertEqual(od["anchors_by_view"]["front"]["mode"], "CIRCULAR_DIAMETER")
        self.assertEqual(od["anchors_by_view"]["back"]["mode"], "CIRCULAR_DIAMETER")
        for sv in ("top", "bottom", "left", "right", "section"):
            self.assertEqual(od["anchors_by_view"][sv]["mode"], "SIDE_LINEAR_DIAMETER")

        # Overall axial depth Z (10.0 mm) must skip foreshortened front/back and include top/bottom/left/right/section
        depth_z = [i for i in intents if i["measurement_role"] == "OVERALL_DEPTH_Z"][0]
        self.assertNotIn("front", depth_z["available_views"])
        self.assertNotIn("back", depth_z["available_views"])
        self.assertEqual(set(depth_z["available_views"]), {"top", "bottom", "left", "right", "section"})

    def test_prismatic_multiface_housing_6face_anchors(self):
        shape = _make_multiface_prismatic_housing()
        analysis = build_v3_analysis(shape)
        intents = analysis["intents"]

        all_views = {v for it in intents for v in it["available_views"]}
        for vn in ORTHO_VIEWS:
            self.assertIn(vn, all_views, f"Prismatic housing must expose {vn} in available_views")

        # Check Z-hole (Ø12), Y-hole (Ø10), and X-hole (Ø8) circular views match exact faces
        holes_by_d = {
            round(i["nominal_value"]): i
            for i in intents
            if i["dim_type"] == "DIAMETER" and round(i["nominal_value"]) in (8, 10, 12)
        }
        self.assertEqual(set(holes_by_d.keys()), {8, 10, 12})
        self.assertEqual(holes_by_d[12]["anchors_by_view"]["front"]["mode"], "CIRCULAR_DIAMETER")
        self.assertEqual(holes_by_d[12]["anchors_by_view"]["back"]["mode"], "CIRCULAR_DIAMETER")
        self.assertEqual(holes_by_d[10]["anchors_by_view"]["top"]["mode"], "CIRCULAR_DIAMETER")
        self.assertEqual(holes_by_d[10]["anchors_by_view"]["bottom"]["mode"], "CIRCULAR_DIAMETER")
        self.assertEqual(holes_by_d[8]["anchors_by_view"]["left"]["mode"], "CIRCULAR_DIAMETER")
        self.assertEqual(holes_by_d[8]["anchors_by_view"]["right"]["mode"], "CIRCULAR_DIAMETER")

        # Overall spans must exclude degenerate views perpendicular to their span axis
        ov_x = [i for i in intents if i["measurement_role"] == "OVERALL_WIDTH_X"][0]
        ov_y = [i for i in intents if i["measurement_role"] == "OVERALL_HEIGHT_Y"][0]
        ov_z = [i for i in intents if i["measurement_role"] == "OVERALL_DEPTH_Z"][0]
        self.assertNotIn("left", ov_x["available_views"])
        self.assertNotIn("right", ov_x["available_views"])
        self.assertNotIn("top", ov_y["available_views"])
        self.assertNotIn("bottom", ov_y["available_views"])
        self.assertNotIn("front", ov_z["available_views"])
        self.assertNotIn("back", ov_z["available_views"])


if __name__ == "__main__":
    unittest.main()
