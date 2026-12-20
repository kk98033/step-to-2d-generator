"""V5-M3A Unit & Real-STEP Integration Tests: Universal 3D Extractors.

Covers:
  1. Datum-Axis / Datum-Hole Orthogonal Coordinate & Z-Step Extractor (`datum_coordinate_extractor.py`)
  2. 3D Swept Tube / Heatpipe Centerline Spine Extractor (`tube_spine_extractor.py`)
  3. Cross-Solid Hole Pattern Merging + Coaxial Through-Hole Deduplication (`primitive_extractors.py`)
  4. Rectangular Slot Arrays & Periodic Fin Thickness/Pitch (`primitive_extractors.py` + `intent_builder.py`)
"""

from __future__ import annotations

import math
import os
import unittest
from pathlib import Path

from OCC.Core.BRep import BRep_Builder
from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeWire
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder, BRepPrimAPI_MakeRevol
from OCC.Core.TopoDS import TopoDS_Compound
from OCC.Core.gp import gp_Ax1, gp_Ax2, gp_Circ, gp_Dir, gp_Pnt

from drawing_v3_aag.engine.brep_aag import BRepAAG
from drawing_v3_aag.engine.datum_coordinate_extractor import extract_datum_coordinates
from drawing_v3_aag.engine.intent_builder import build_v3_analysis
from drawing_v3_aag.engine.primitive_extractors import (
    extract_hole_patterns,
    extract_rectangular_slot_arrays,
    merge_logical_cylinders,
)
from drawing_v3_aag.engine.tube_spine_extractor import extract_tube_spine
from drawing_v3_aag.engine.v3_main import load_step

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SANDBOX_DIR = _REPO_ROOT / "web_app" / "backend" / "data" / "exp_v4_sandbox"
_EXP_PARTS = _SANDBOX_DIR / "output"
_HEATPIPE_1010 = _EXP_PARTS / "macaw-n_95w-0dm390000h_861532b1_batch/_parts/HEATPIPE-2DM391010H_3_1_1.stp"
_FIN_1070 = _EXP_PARTS / "macaw-n_95w-0dm390000h_861532b1_batch/_parts/FIN-2DM391070H_3_1_1.stp"
_HOUSING_1FP3D = Path(os.environ.get("CAD_V5_HOUSING_1FP3D_STP", "")) if os.environ.get("CAD_V5_HOUSING_1FP3D_STP") else _SANDBOX_DIR / "_missing_1fp3d.stp"
_U06_COVER = Path(os.environ.get("CAD_V5_U06_COVER_STP", "")) if os.environ.get("CAD_V5_U06_COVER_STP") else _SANDBOX_DIR / "_missing_u06.step"


def _has_intent(intents, nominal: float, *, dim_types=None, roles=None, tol_abs: float = 0.25, tol_pct: float = 0.025):
    tol = max(tol_abs, nominal * tol_pct)
    for it in intents:
        if dim_types and it.get("dim_type") not in dim_types:
            continue
        if roles and it.get("measurement_role") not in roles:
            continue
        if abs(float(it.get("nominal_value") or 0.0) - nominal) <= tol:
            return it
    return None


def _make_multi_solid_cross_hole_assembly():
    """Two separate solids sharing 3 equal-diameter Ø5.50 holes + 1 coaxial shared through-hole."""
    # Solid 1: main plate with 2 Ø5.50 holes at (10, 10) and (80, 10) + Ø2.80 through-hole at (20, 40)
    s1 = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 100.0, 60.0, 4.0).Shape()
    for x, y, r in ((10.0, 10.0, 2.75), (80.0, 10.0, 2.75), (20.0, 40.0, 1.40), (70.0, 40.0, 1.40)):
        h = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x, y, -1.0), gp_Dir(0.0, 0.0, 1.0)), r, 6.0).Shape()
        s1 = BRepAlgoAPI_Cut(s1, h).Shape()

    # Solid 2: separate mounting lug solid with the 3rd Ø5.50 hole at (10, 50)
    # + coaxial Ø2.80 hole at (20, 40) (must dedup with s1!) + 3rd Ø2.80 hole at (90, 40)
    s2 = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 32.0, 4.0), 100.0, 28.0, 3.0).Shape()
    for x, y, r in ((10.0, 50.0, 2.75), (20.0, 40.0, 1.40), (90.0, 40.0, 1.40)):
        h = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x, y, 3.0), gp_Dir(0.0, 0.0, 1.0)), r, 5.0).Shape()
        s2 = BRepAlgoAPI_Cut(s2, h).Shape()

    builder = BRep_Builder()
    comp = TopoDS_Compound()
    builder.MakeCompound(comp)
    builder.Add(comp, s1)
    builder.Add(comp, s2)
    return comp


def _make_twin_datum_stepped_plate():
    """Stepped baseplate with twin concentric datum hubs A & B (dX=70.0, dY=4.0),
    mounting holes, Z-steps (0.80mm & 3.50mm), and 4 identical rectangular slots (3.20 x 1.20)."""
    base = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 140.0, 70.0, 2.0).Shape()
    # Raised ledge at Z=2.80 (0.80 above top / 2.80 above base) and boss ledge at Z=5.50 (3.50 above top / 5.50 above base)
    ledge = BRepPrimAPI_MakeBox(gp_Pnt(5.0, 5.0, 2.0), 30.0, 20.0, 0.8).Shape()
    body = BRepAlgoAPI_Fuse(base, ledge).Shape()
    boss = BRepPrimAPI_MakeBox(gp_Pnt(100.0, 5.0, 2.0), 30.0, 20.0, 3.5).Shape()
    body = BRepAlgoAPI_Fuse(body, boss).Shape()

    # Twin concentric datum hubs A=(35, 35) and B=(105, 39) -> dX=70.0, dY=4.0
    for hx, hy in ((35.0, 35.0), (105.0, 39.0)):
        ring = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hx, hy, 2.0), gp_Dir(0.0, 0.0, 1.0)), 14.0, 4.0).Shape()
        body = BRepAlgoAPI_Fuse(body, ring).Shape()
        inner_boss = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hx, hy, 2.0), gp_Dir(0.0, 0.0, 1.0)), 6.0, 5.0).Shape()
        body = BRepAlgoAPI_Fuse(body, inner_boss).Shape()
        bore = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hx, hy, -1.0), gp_Dir(0.0, 0.0, 1.0)), 3.0, 9.0).Shape()
        body = BRepAlgoAPI_Cut(body, bore).Shape()

    # Mounting holes relative to Datum A & B
    for mx, my in ((12.0, 12.0), (128.0, 12.0), (128.0, 58.0)):
        mh = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(mx, my, -1.0), gp_Dir(0.0, 0.0, 1.0)), 2.5, 9.0).Shape()
        body = BRepAlgoAPI_Cut(body, mh).Shape()

    # 4 identical rectangular slots (3.20 x 1.20 mm)
    for idx in range(4):
        sx = 48.0 + idx * 10.0
        slot = BRepPrimAPI_MakeBox(gp_Pnt(sx, 58.0, -1.0), 3.2, 1.2, 5.0).Shape()
        body = BRepAlgoAPI_Cut(body, slot).Shape()
    return body


def _make_synthetic_bent_tube():
    """Synthetic manifold 1-solid L-shaped Ø8mm copper tube (leg1=90mm, R16 bend, leg2=80mm)."""
    r_tube = 4.0
    r_bend = 16.0
    leg1 = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), r_tube, 90.0
    ).Shape()
    circ = gp_Circ(gp_Ax2(gp_Pnt(0.0, 0.0, 90.0), gp_Dir(0.0, 0.0, 1.0)), r_tube)
    sec_face = BRepBuilderAPI_MakeFace(
        BRepBuilderAPI_MakeWire(BRepBuilderAPI_MakeEdge(circ).Edge()).Wire()
    ).Face()
    bend = BRepPrimAPI_MakeRevol(
        sec_face, gp_Ax1(gp_Pnt(r_bend, 0.0, 90.0), gp_Dir(0.0, 1.0, 0.0)), math.pi / 2.0
    ).Shape()
    leg2 = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(r_bend, 0.0, 90.0 + r_bend), gp_Dir(1.0, 0.0, 0.0)), r_tube, 80.0
    ).Shape()
    return BRepAlgoAPI_Fuse(BRepAlgoAPI_Fuse(leg1, bend).Shape(), leg2).Shape()


class TestV5M3ExtractorsSynthetic(unittest.TestCase):
    """Self-contained synthetic B-Rep tests for all V5-M3A extractors."""

    def test_cross_solid_hole_pattern_merging_and_coaxial_dedup(self):
        aag = BRepAAG(_make_multi_solid_cross_hole_assembly())
        cyls = merge_logical_cylinders(aag)
        patterns = extract_hole_patterns(cyls)

        by_d = {round(p["hole_diameter"], 2): p for p in patterns}
        self.assertIn(5.50, by_d, f"Expected 3-Ø5.50 pattern, got {by_d.keys()}")
        self.assertEqual(by_d[5.50]["count"], 3)
        self.assertEqual(by_d[5.50]["solid_indices"], [1, 2])

        # Coaxial Ø2.80 at (20, 40) across solids 1 & 2 must NOT double-count -> exact count 3!
        self.assertIn(2.80, by_d, f"Expected 3-Ø2.80 pattern, got {by_d.keys()}")
        self.assertEqual(by_d[2.80]["count"], 3)

    def test_datum_coordinate_extractor_spans_zsteps_and_slot_arrays(self):
        shape = _make_twin_datum_stepped_plate()
        aag = BRepAAG(shape)
        cyls = merge_logical_cylinders(aag)
        pats = extract_hole_patterns(cyls)
        dc = extract_datum_coordinates(aag, cyls, pats)

        # Verify twin datum axes A & B detected with exact dX=70.0, dY=4.0 spans
        self.assertGreaterEqual(len(dc["datum_axes"]), 2)
        ax_spans = [c["nominal_mm"] for c in dc["coordinates"] if c["role"] == "DATUM_AXIS_SPAN"]
        self.assertTrue(any(abs(v - 70.0) <= 0.05 for v in ax_spans), ax_spans)
        self.assertTrue(any(abs(v - 4.0) <= 0.05 for v in ax_spans), ax_spans)

        # Verify Z-steps extracted with explicit is_chamfer=False and feature_role="DATUM_Z_STEP"
        self.assertGreaterEqual(len(dc["z_steps"]), 2)
        for zs in dc["z_steps"]:
            self.assertFalse(zs["is_chamfer"])
            self.assertEqual(zs["feature_role"], "DATUM_Z_STEP")
            self.assertEqual(zs["datum_id"], "DATUM_Z")
        z_vals = [zs["nominal_mm"] for zs in dc["z_steps"]]
        self.assertTrue(any(abs(v - 0.80) <= 0.05 for v in z_vals) or any(abs(v - 2.80) <= 0.05 for v in z_vals), z_vals)

        # Verify rectangular slot array (4-3.20 & 4-1.20)
        slot_arrays = extract_rectangular_slot_arrays(aag)
        slot_pairs = [(sa["count"], round(sa["span_mm"], 2)) for sa in slot_arrays]
        self.assertIn((4, 3.20), slot_pairs, slot_pairs)
        self.assertIn((4, 1.20), slot_pairs, slot_pairs)

    def test_synthetic_tube_spine_extractor(self):
        shape = _make_synthetic_bent_tube()
        aag = BRepAAG(shape)
        spine = extract_tube_spine(aag)

        self.assertEqual(len(spine["segments"]), 2)
        self.assertEqual(len(spine["bends"]), 1)
        self.assertGreaterEqual(len(spine["spine_polyline_3d"]), 4)
        self.assertAlmostEqual(spine["bends"][0]["interior_angle_deg"], 90.0, delta=0.5)
        self.assertAlmostEqual(spine["bends"][0]["bend_radius"], 16.0, delta=0.2)

        an = build_v3_analysis(shape, aag=aag)
        self.assertEqual(an["classification"]["part_family"], "HEATPIPE_TUBE")
        self.assertIn("tube_spine", an)
        self.assertIsNotNone(_has_intent(an["intents"], 8.0, dim_types={"DIAMETER"}, roles={"TUBE_OUTER_DIAMETER"}))
        self.assertIsNotNone(_has_intent(an["intents"], 90.0, dim_types={"LINEAR"}, roles={"TUBE_SEGMENT_LENGTH"}))
        self.assertIsNotNone(_has_intent(an["intents"], 80.0, dim_types={"LINEAR"}, roles={"TUBE_SEGMENT_LENGTH"}))
        self.assertIsNotNone(_has_intent(an["intents"], 16.0, dim_types={"RADIUS"}, roles={"TUBE_BEND_RADIUS"}))
        self.assertIsNotNone(_has_intent(an["intents"], 90.0, dim_types={"ANGULAR"}, roles={"TUBE_BEND_ANGLE"}))


class TestV5M3ExtractorsRealModels(unittest.TestCase):
    """Real STEP verification for V5-M3A extractors."""

    @unittest.skipUnless(_HEATPIPE_1010.exists(), "Real HEATPIPE STEP not present")
    def test_real_heatpipe_2dm391010h_spine_extraction(self):
        an = build_v3_analysis(load_step(str(_HEATPIPE_1010)))
        self.assertEqual(an["classification"]["part_family"], "HEATPIPE_TUBE")
        self.assertIn("tube_spine", an)
        self.assertEqual(an["tube_spine"]["segment_count"], 3)
        self.assertGreaterEqual(len(an["tube_spine"]["spine_polyline_3d"]), 6)

        intents = an["intents"]
        self.assertIsNotNone(_has_intent(intents, 8.00, dim_types={"DIAMETER"}, roles={"TUBE_OUTER_DIAMETER"}))
        self.assertIsNotNone(_has_intent(intents, 6.00, dim_types={"LINEAR"}, roles={"TUBE_FLAT_THICKNESS"}))
        self.assertIsNotNone(_has_intent(intents, 9.50, dim_types={"LINEAR"}, roles={"TUBE_FLAT_WIDTH"}))
        self.assertIsNotNone(_has_intent(intents, 65.51, dim_types={"LINEAR"}, roles={"TUBE_FLAT_LENGTH"}))
        self.assertIsNotNone(_has_intent(intents, 104.40, dim_types={"LINEAR"}, roles={"TUBE_SEGMENT_LENGTH"}))
        self.assertIsNotNone(_has_intent(intents, 28.31, dim_types={"LINEAR"}, roles={"TUBE_SEGMENT_LENGTH"}))
        self.assertIsNotNone(_has_intent(intents, 16.36, dim_types={"RADIUS"}, roles={"TUBE_BEND_RADIUS"}))
        self.assertIsNotNone(_has_intent(intents, 17.93, dim_types={"RADIUS"}, roles={"TUBE_BEND_RADIUS"}))
        self.assertIsNotNone(_has_intent(intents, 153.2, dim_types={"ANGULAR"}, roles={"TUBE_BEND_ANGLE"}))
        self.assertIsNotNone(_has_intent(intents, 63.2, dim_types={"ANGULAR"}, roles={"TUBE_BEND_ANGLE"}))
        self.assertIsNotNone(_has_intent(intents, 177.1, dim_types={"ANGULAR"}, roles={"TUBE_BEND_ANGLE"}))
        self.assertIsNotNone(_has_intent(intents, 4.91, dim_types={"LINEAR"}, roles={"TUBE_STEP_OFFSET"}))

    @unittest.skipUnless(_FIN_1070.exists(), "Real FIN STEP not present")
    def test_real_fin_2dm391070h_coords_and_thickness(self):
        an = build_v3_analysis(load_step(str(_FIN_1070)))
        self.assertEqual(an["classification"]["part_family"], "FIN_STACK")
        intents = an["intents"]
        self.assertIsNotNone(_has_intent(intents, 0.30, dim_types={"LINEAR"}, roles={"FIN_THICKNESS"}, tol_abs=0.03))
        self.assertIsNotNone(_has_intent(intents, 2.30, dim_types={"LINEAR"}, roles={"FIN_PITCH"}, tol_abs=0.05))
        for target in (19.53, 18.60, 1.76, 23.60, 48.06, 65.42, 22.03, 14.48):
            self.assertIsNotNone(
                _has_intent(intents, target, dim_types={"LINEAR"}),
                f"Missing FIN coordinate {target}",
            )

    @unittest.skipUnless(_HOUSING_1FP3D.exists(), "Real 1FP3D6000H STEP not present")
    def test_real_1fp3d6000h_cross_solid_holes_and_datum_coords(self):
        an = build_v3_analysis(load_step(str(_HOUSING_1FP3D)))
        self.assertEqual(an["classification"]["part_subfamily"], "HOUSING_BLOWER")
        intents = an["intents"]

        # Cross-solid hole pattern counts MUST all be 3 (NOT 2!)
        pat_by_d = {
            round(float(it["nominal_value"]), 2): int(it["pattern_count"])
            for it in intents
            if it.get("measurement_role") == "PATTERN_HOLE_DIAMETER"
        }
        self.assertEqual(pat_by_d.get(5.50), 3, pat_by_d)
        self.assertEqual(pat_by_d.get(3.70), 3, pat_by_d)
        self.assertEqual(pat_by_d.get(2.50), 3, pat_by_d)

        # Primary datum coordinates
        for target in (74.22, 2.90, 41.46, 26.75, 27.06, 28.64, 28.54, 66.00, 36.54, 12.50, 61.02, 27.18, 67.00, 71.80, 146.00):
            self.assertIsNotNone(
                _has_intent(intents, target, dim_types={"LINEAR"}),
                f"Missing 1FP3D datum coordinate {target}",
            )

        # Z-steps with explicit is_chamfer=False
        z_intents = [it for it in intents if it.get("measurement_role") == "DATUM_Z_STEP"]
        self.assertGreaterEqual(len(z_intents), 8)
        self.assertTrue(all(it.get("is_chamfer") is False for it in z_intents))

    @unittest.skipUnless(_U06_COVER.exists(), "Real U06_COVER STEP not present")
    def test_real_u06_cover_cross_solid_3x_2p80_hole_pattern(self):
        an = build_v3_analysis(load_step(str(_U06_COVER)))
        self.assertEqual(an["classification"]["part_subfamily"], "COVER_SHELL")
        pat_by_d = {
            round(float(it["nominal_value"]), 2): int(it["pattern_count"])
            for it in an["intents"]
            if it.get("measurement_role") == "PATTERN_HOLE_DIAMETER"
        }
        self.assertEqual(pat_by_d.get(2.80), 3, pat_by_d)


if __name__ == "__main__":
    unittest.main()
