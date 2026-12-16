"""Phase 1 verification tests for BRepAAG core (synthetic + real Forcecon STEP models)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

V3_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = V3_ROOT.parents[2]
for p in (REPO_ROOT, V3_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

from auto_2d_drawing.step_reader import load_step
from engine.brep_aag import BRepAAG


class TestPhase1BRepAAG(unittest.TestCase):
    def test_unit_box_all_convex_and_6_faces(self):
        box = BRepPrimAPI_MakeBox(20.0, 10.0, 5.0).Shape()
        aag = BRepAAG(box)
        summary = aag.summary()
        self.assertEqual(summary["solid_count"], 1)
        self.assertEqual(summary["face_count"], 6)
        self.assertEqual(summary["edge_count"], 12)
        self.assertEqual(summary["surface_types"], {"PLANE": 6})
        self.assertEqual(summary["edge_concavity"].get("CONVEX"), 12)
        # Verify deterministic face_id across rebuilds
        aag2 = BRepAAG(box)
        self.assertEqual(aag.face_order, aag2.face_order)

    def test_plate_with_through_hole_concavity(self):
        plate = BRepPrimAPI_MakeBox(40.0, 30.0, 6.0).Shape()
        hole_cyl = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(20.0, 15.0, -1.0), gp_Dir(0, 0, 1)), 4.0, 8.0).Shape()
        part = BRepAlgoAPI_Cut(plate, hole_cyl).Shape()
        aag = BRepAAG(part)
        cyls = aag.faces_by_type("CYLINDER")
        self.assertEqual(len(cyls), 1)
        self.assertTrue(cyls[0].is_concave, "Through-hole cylinder must be detected as concave")
        self.assertAlmostEqual(cyls[0].radius or 0.0, 4.0, places=3)
        self.assertAlmostEqual(cyls[0].axial_length or 0.0, 6.0, places=3)
        # Hole cylinder must be adjacent to both top and bottom planes
        nbrs = aag.get_neighbors(cyls[0].face_id)
        self.assertEqual(len(nbrs), 2)
        for face, edge in nbrs:
            self.assertEqual(face.surface_type, "PLANE")
            self.assertEqual(edge.concavity, "CONVEX")

    def test_stepped_shaft_outer_cylinders_and_concave_shoulder(self):
        c1 = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(1, 0, 0)), 5.0, 10.0).Shape()
        c2 = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(10, 0, 0), gp_Dir(1, 0, 0)), 3.0, 15.0).Shape()
        shaft = BRepAlgoAPI_Fuse(c1, c2).Shape()
        aag = BRepAAG(shaft)
        cyls = aag.faces_by_type("CYLINDER")
        self.assertEqual(len(cyls), 2)
        self.assertTrue(all(c.is_concave is False for c in cyls), "Shaft cylinders must be convex")
        # Shoulder edge where smaller cylinder meets step face must be CONCAVE
        concave_edges = [e for e in aag.edges if e.concavity == "CONCAVE"]
        self.assertGreaterEqual(len(concave_edges), 1, "Stepped shaft must have at least one CONCAVE shoulder edge")

        mesh = aag.export_face_indexed_mesh()
        self.assertGreater(mesh["triangle_count"], 20)
        self.assertEqual(len(mesh["face_ranges"]), len(aag.faces))

    def test_real_forcecon_models_aag_build(self):
        real_paths = [
            REPO_ROOT / "auto_2d_drawing/output/1AL0W5000H-R03_batch/_parts/2AL0W5010H-R01_1.stp",
            REPO_ROOT / "auto_2d_drawing/output/BLADE_ASSY-1AC085000H-R01_37f6697b_batch/_parts/MOTOR_CASING-2AC084010H_1.stp",
            REPO_ROOT / "auto_2d_drawing/output/1AL0W5000H-R03_batch/_parts/AL0W_BLADE_H-R01_1.stp",
            REPO_ROOT / "models/DISH-2FS0D3010H_A01.stp",
        ]
        for path in real_paths:
            if not path.is_file():
                continue
            shape = load_step(str(path))
            self.assertIsNotNone(shape, f"Failed to load {path}")
            aag = BRepAAG(shape)
            s = aag.summary()
            self.assertGreater(s["face_count"], 5, f"Too few faces for {path.name}")
            self.assertGreater(s["edge_count"], 5, f"Too few edges for {path.name}")
            print(f"[Phase1 Real] {path.name}: {s['face_count']} faces, {s['edge_count']} edges, "
                  f"cyl={s['cylinder_breakdown']}, concavity={s['edge_concavity']}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
