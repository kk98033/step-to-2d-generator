"""Phase 2 verification tests: Layer 2A primitives + Layer 2B semantics + direct face measurement."""

from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

V3_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = V3_ROOT.parents[2]
for p in (REPO_ROOT, V3_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCC.Core.BRepFilletAPI import BRepFilletAPI_MakeChamfer, BRepFilletAPI_MakeFillet
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCC.Core.TopAbs import TopAbs_EDGE
from OCC.Core.TopExp import TopExp_Explorer
from OCC.Core.TopoDS import topods
from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

from auto_2d_drawing.step_reader import load_step
from engine.brep_aag import BRepAAG
from engine.face_measurement import measure_faces
from engine.intent_builder import build_v3_analysis


def _make_general_mechanical_bracket():
    """Non-fan synthetic mechanical bracket: stepped block + 4-hole PCD + counterbore + fillet."""
    base = BRepPrimAPI_MakeBox(60.0, 50.0, 8.0).Shape()
    riser = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 8.0), 20.0, 50.0, 12.0).Shape()
    body = BRepAlgoAPI_Fuse(base, riser).Shape()

    # 4 holes on a bolt circle (PCD = 24 mm centered at (40, 25))
    cx, cy, r_pcd = 40.0, 25.0, 12.0
    for k in range(4):
        ang = math.radians(45.0 + k * 90.0)
        hx = cx + r_pcd * math.cos(ang)
        hy = cy + r_pcd * math.sin(ang)
        hole = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hx, hy, -1.0), gp_Dir(0, 0, 1)), 2.5, 12.0).Shape()
        body = BRepAlgoAPI_Cut(body, hole).Shape()

    # Counterbored hole in the riser (minor R=3, major R=5 depth=5)
    h_small = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(10.0, 25.0, -1.0), gp_Dir(0, 0, 1)), 3.0, 24.0).Shape()
    h_big = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(10.0, 25.0, 15.0), gp_Dir(0, 0, 1)), 5.0, 6.0).Shape()
    body = BRepAlgoAPI_Cut(body, h_small).Shape()
    body = BRepAlgoAPI_Cut(body, h_big).Shape()

    # Add one 2mm fillet on an outer vertical edge
    fillet = BRepFilletAPI_MakeFillet(body)
    exp = TopExp_Explorer(body, TopAbs_EDGE)
    added = False
    while exp.More():
        edge = topods.Edge(exp.Current())
        from OCC.Core.BRepAdaptor import BRepAdaptor_Curve
        from OCC.Core.GeomAbs import GeomAbs_Line
        c = BRepAdaptor_Curve(edge)
        if c.GetType() == GeomAbs_Line:
            p0 = c.Value(c.FirstParameter())
            p1 = c.Value(c.LastParameter())
            if abs(p0.X() - 60.0) < 0.1 and abs(p0.Y() - 50.0) < 0.1 and abs(p0.Z() - p1.Z()) > 5.0:
                fillet.Add(2.0, edge)
                added = True
                break
        exp.Next()
    if added:
        fillet.Build()
        if fillet.IsDone():
            body = fillet.Shape()
    return body


class TestPhase2Features(unittest.TestCase):
    def test_non_fan_general_bracket_and_face_picking(self):
        shape = _make_general_mechanical_bracket()
        aag = BRepAAG(shape)
        report = build_v3_analysis(shape, aag=aag)
        self.assertEqual(report["classification"]["part_family"], "PLATE_HOUSING_BRACKET")
        intents = report["intents"]
        self.assertGreaterEqual(len(intents), 8)
        # Check thickness (8.0 mm base plate), hole pattern (4x Ø5.0), fillet R2.0
        vals = [round(i["nominal_value"], 2) for i in intents]
        self.assertIn(8.0, vals, f"Expected 8.0mm plate thickness in {vals}")
        self.assertIn(5.0, vals, f"Expected Ø5.0 hole pattern in {vals}")
        self.assertIn(2.0, vals, f"Expected R2.0 fillet in {vals}")

        # Test direct 2-face measurement between two parallel opposing Z planes (top z=20 and bottom z=0)
        z_planes = [
            f for f in aag.faces_by_type("PLANE")
            if f.outward_normal and abs(f.outward_normal[2]) > 0.99
        ]
        bottom = min(z_planes, key=lambda f: f.center[2])
        top = max(z_planes, key=lambda f: f.center[2])
        picked = measure_faces(aag, [bottom.face_id, top.face_id])
        self.assertEqual(len(picked), 1)
        self.assertAlmostEqual(picked[0]["nominal_value"], 20.0, places=2)
        self.assertEqual(picked[0]["measurement_role"], "PLANE_TO_PLANE_DISTANCE")

        # Test direct 1-face measurement on a hole cylinder
        hole_face = next(f for f in aag.faces_by_type("CYLINDER") if f.is_concave and abs((f.radius or 0) - 2.5) < 0.05)
        picked_hole = measure_faces(aag, [hole_face.face_id])
        self.assertTrue(any(p["dim_type"] == "DIAMETER" and abs(p["nominal_value"] - 5.0) < 0.05 for p in picked_hole))

    def test_real_forcecon_models_full_tier_verification(self):
        models = {
            "shaft_al": REPO_ROOT / "auto_2d_drawing/output/1AL0W5000H-R03_batch/_parts/2AL0W5010H-R01_1.stp",
            "shaft_ac": REPO_ROOT / "auto_2d_drawing/output/BLADE_ASSY-1AC085000H-R01_37f6697b_batch/_parts/SHAFT-2AC085010H_1.stp",
            "casing_ac": REPO_ROOT / "auto_2d_drawing/output/BLADE_ASSY-1AC085000H-R01_37f6697b_batch/_parts/MOTOR_CASING-2AC084010H_1.stp",
            "blade_al": REPO_ROOT / "auto_2d_drawing/output/1AL0W5000H-R03_batch/_parts/AL0W_BLADE_H-R01_1.stp",
            "dish": REPO_ROOT / "models/DISH-2FS0D3010H_A01.stp",
            "cover": REPO_ROOT / "models/COVER_ASSY_1FS1D8000H-R00.stp",
        }
        for name, path in models.items():
            if not path.is_file():
                continue
            shape = load_step(str(path))
            report = build_v3_analysis(shape)
            intents = report["intents"]
            fam = report["classification"]["part_family"]
            verified = report["counts"]["verified_intents"]
            self.assertGreater(verified, 3, f"{name} produced too few verified intents")
            print(f"[Phase2 Real] {name:10s} | family={fam:22s} | total={len(intents):2d} | verified={verified:2d} | "
                  f"L2A={report['counts']['layer_2a']:2d} L2B={report['counts']['layer_2b']:2d}")

            if name == "shaft_al":
                self.assertEqual(fam, "SHAFT")
                vals = [round(i["nominal_value"], 2) for i in intents]
                self.assertTrue(any(abs(v - 22.10) < 0.05 for v in vals), f"Missing 22.10 overall length: {vals}")
                self.assertTrue(any(abs(v - 3.00) < 0.05 and i["dim_type"] == "DIAMETER" for i, v in zip(intents, vals)),
                                f"Missing Ø3.00 shaft diameter: {vals}")
                self.assertTrue(any(abs(v - 16.30) < 0.05 for v in vals), f"Missing 16.30 segment length: {vals}")
            elif name == "casing_ac":
                self.assertEqual(fam, "CASING_RING")
                vals = [round(i["nominal_value"], 2) for i in intents]
                self.assertTrue(any(abs(v - 39.20) < 0.05 for v in vals), f"Missing Ø39.20 OD: {vals}")
                self.assertTrue(any(abs(v - 37.60) < 0.05 for v in vals), f"Missing Ø37.60 ID: {vals}")
                self.assertTrue(any(abs(v - 0.80) < 0.05 for v in vals), f"Missing 0.80 wall thickness: {vals}")
            elif name == "blade_al":
                self.assertEqual(fam, "IMPELLER_BLADE")
                vals = [round(i["nominal_value"], 2) for i in intents]
                self.assertTrue(any(abs(v - 32.00) < 0.05 for v in vals), f"Missing Ø32.00 hub diam: {vals}")
                self.assertTrue(any(abs(v - 25.00) < 0.05 for v in vals), f"Missing Ø25.00 hub diam: {vals}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
