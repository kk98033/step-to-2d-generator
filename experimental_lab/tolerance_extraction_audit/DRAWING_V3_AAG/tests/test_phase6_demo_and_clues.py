"""Verification tests for upgraded face picking, Learn-by-Demonstration, and historical clue promotion."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

V3_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = V3_ROOT.parents[2]
for p in (REPO_ROOT, V3_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Fuse
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

from engine.brep_aag import BRepAAG
from engine.demonstration_memory import compute_face_signature, match_demonstration_rules
from engine.face_measurement import measure_faces
from engine.personalization_store import V3PersonalizationStore
from engine.tolerance_engine import V3ToleranceEngine
from engine.v3_main import V3EngineService


class TestDemoAndClues(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v3_demo_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_upgraded_face_picking_coaxial_span_and_end_plane_to_cyl(self):
        c1 = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(1, 0, 0)), 5.0, 10.0).Shape()
        c2 = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(10, 0, 0), gp_Dir(1, 0, 0)), 3.0, 15.0).Shape()
        shaft = BRepAlgoAPI_Fuse(c1, c2).Shape()
        aag = BRepAAG(shaft)
        cyls = sorted(aag.faces_by_type("CYLINDER"), key=lambda f: f.center[0])
        # Coaxial 2-cylinder picking must produce BOTH radial step difference (2.0) AND combined axial span (25.0)!
        res_2cyl = measure_faces(aag, [cyls[0].face_id, cyls[1].face_id])
        roles = {r["measurement_role"]: round(r["nominal_value"], 2) for r in res_2cyl}
        self.assertEqual(roles.get("RADIAL_WALL_THICKNESS"), 2.0)
        self.assertEqual(roles.get("COAXIAL_AXIAL_SPAN"), 25.0)

        # Plane (x=0 end face) + perpendicular cylinder (c2) -> exact axial distance to far end (25.0)!
        end_plane = min(aag.faces_by_type("PLANE"), key=lambda f: f.center[0])
        res_pc = measure_faces(aag, [end_plane.face_id, cyls[1].face_id])
        self.assertTrue(any(r["measurement_role"] == "END_FACE_TO_STEP_DISTANCE" and abs(r["nominal_value"] - 25.0) < 0.05 for r in res_pc))

    def test_learn_by_demonstration_transfers_across_revised_part_dimensions(self):
        # Rev A bracket: 40x30x10 with top riser 15x30x12 (total height 22)
        rev_a = BRepAlgoAPI_Fuse(
            BRepPrimAPI_MakeBox(40.0, 30.0, 10.0).Shape(),
            BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 10.0), 15.0, 30.0, 12.0).Shape(),
        ).Shape()
        aag_a = BRepAAG(rev_a)
        # Engineer picks bottom face (z=0) and riser top face (z=22)
        z_planes_a = [f for f in aag_a.faces_by_type("PLANE") if f.outward_normal and abs(f.outward_normal[2]) > 0.99]
        bot_a = min(z_planes_a, key=lambda f: f.center[2])
        top_a = max(z_planes_a, key=lambda f: f.center[2])

        store = V3PersonalizationStore(self.tmp / "demo.db")
        cust = store.create_customer("Client_B_Brackets")
        rule = store.save_demonstration_rule(
            customer_id=cust["customer_id"],
            part_family="PLATE_HOUSING_BRACKET",
            source_part_name="BRACKET_REV_A",
            measurement_role="PLANE_TO_PLANE_DISTANCE",
            dim_type="LINEAR",
            face_signatures=[compute_face_signature(aag_a, bot_a.face_id), compute_face_signature(aag_a, top_a.face_id)],
            preferred_view="front",
            preferred_side="RIGHT",
            tolerance_config={"mode": "CUSTOM_SYMMETRIC", "dev": 0.05},
        )

        # Rev B revised bracket: DIFFERENT dimensions (48x34x12 + riser 18x34x15 => new total height 27.0 mm, all face_ids changed!)
        rev_b = BRepAlgoAPI_Fuse(
            BRepPrimAPI_MakeBox(48.0, 34.0, 12.0).Shape(),
            BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 12.0), 18.0, 34.0, 15.0).Shape(),
        ).Shape()
        aag_b = BRepAAG(rev_b)
        self.assertEqual(set(aag_a.face_order) & set(aag_b.face_order), set(), "Rev B must have completely different face_ids")

        transferred = match_demonstration_rules(aag_b, [rule])
        self.assertEqual(len(transferred), 1, "Demonstration rule must transfer to Rev B despite changed dimensions & face_ids")
        self.assertAlmostEqual(transferred[0]["nominal_value"], 27.0, places=2)
        self.assertEqual(transferred[0]["inherited_tolerance_config"]["dev"], 0.05)
        print(f"[Demo Transfer OK] Rev A (22.0mm) -> Rev B auto-measured {transferred[0]['nominal_value']:.2f}mm (sim={transferred[0]['demonstration_similarity']})")

    def test_unverified_historical_clues_and_promote_to_gold(self):
        store = V3PersonalizationStore(self.tmp / "clues.db")
        eng = V3ToleranceEngine(store)
        cust = store.create_customer("Forcecon_Test")
        # Query a nominal dimension (e.g. Ø3.0) with company cases enabled: must surface historical_clues
        intent = {
            "intent_id": "test.d3",
            "dim_type": "DIAMETER",
            "measurement_role": "SHAFT_SEGMENT_DIAMETER",
            "nominal_value": 3.0,
            "verification": {"status": "AUTO_VERIFIED", "checks": [{"name": "ok", "passed": True}]},
        }
        res = eng.recommend_for_intents(
            [intent], part_family="SHAFT", customer_id=cust["customer_id"],
            material_process="GRINDING_SHAFT", include_company_cases=True,
            company_source="legacy",
        )
        rec = res["recommendations"]["test.d3"]
        clues = rec.get("historical_clues") or []
        self.assertGreater(len(clues), 0, "Must surface unverified historical clues for human check")

        # Promote the top clue to personal/customer GOLD -> next query must hit TIER_1_PERSONAL_EXACT!
        top_clue = clues[0]
        store.archive_personal_case(
            customer_id=cust["customer_id"],
            part_name=top_clue["part_name"],
            part_family="SHAFT",
            material_process="GRINDING_SHAFT",
            fit_function="BEARING_SLIDING",
            measurement_role="SHAFT_SEGMENT_DIAMETER",
            dim_type="DIAMETER",
            nominal_value=3.0,
            tolerance_config=top_clue["tolerance_config"],
            source_drawing=top_clue["drawing_ref"],
        )
        res2 = eng.recommend_for_intents(
            [intent], part_family="SHAFT", customer_id=cust["customer_id"],
            material_process="GRINDING_SHAFT", include_company_cases=True,
        )
        rec2 = res2["recommendations"]["test.d3"]
        self.assertEqual(rec2["tier_level"], "TIER_1_PERSONAL_EXACT")
        print(f"[Clue Promote OK] Promoted {top_clue['drawing_ref']} ({top_clue['tolerance_str']}) -> TIER_1_PERSONAL_EXACT")


if __name__ == "__main__":
    unittest.main(verbosity=2)
