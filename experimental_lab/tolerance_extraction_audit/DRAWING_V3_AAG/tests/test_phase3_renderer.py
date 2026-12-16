"""Phase 3 verification tests: V3 1:1 mm renderer + strict quality gates."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

V3_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = V3_ROOT.parents[2]
for p in (REPO_ROOT, V3_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from auto_2d_drawing.step_reader import load_step
from engine.brep_aag import BRepAAG
from engine.intent_builder import build_v3_analysis
from engine.v3_renderer import render_v3_drawing


OUT_ROOT = V3_ROOT / "runs/phase3_verify"


class TestPhase3Renderer(unittest.TestCase):
    def _assert_v3_gates(self, result: dict, expected_min_dims: int, label: str):
        audit = result["audit"]
        self.assertTrue(result["success"], f"{label} failed V3 audit: {audit}")
        self.assertTrue(audit["units_mm"], f"{label}: units_mm must be True")
        self.assertEqual(audit["audit_error_count"], 0)
        self.assertEqual(audit["audit_fix_count"], 0)
        self.assertEqual(audit["text_collision_pairs"], [], f"{label}: text collisions found")
        self.assertEqual(audit["leader_text_intersection_count"], 0, f"{label}: leader cut through text")
        self.assertEqual(audit["dimensions_inside_body_count"], 0, f"{label}: dimension inside part body")
        self.assertTrue(audit["is_standard_scale"], f"{label}: non-standard scale {audit['paper_scale']}")
        self.assertTrue(audit["dashed_hidden_linetype"])
        self.assertGreaterEqual(audit["dimension_count"], expected_min_dims)
        self.assertTrue(Path(result["files"]["dxf"]).is_file())
        self.assertTrue(Path(result["files"]["pdf"]).is_file())
        self.assertTrue(Path(result["files"]["png"]).is_file())
        print(
            f"[Phase3 OK] {label:18s} | scale={result['paper_scale_label']:4s} | dims={audit['dimension_count']:2d} | "
            f"centerlines={audit['centerline_count']:2d} | circles/arcs={audit['circle_arc_entity_count']:3d} | "
            f"inside_body=0 | leader_hits=0 | collisions=0"
        )

    def test_casing_ac_outside_side_diameters_and_section(self):
        step = REPO_ROOT / "auto_2d_drawing/output/BLADE_ASSY-1AC085000H-R01_37f6697b_batch/_parts/MOTOR_CASING-2AC084010H_1.stp"
        if not step.is_file():
            self.skipTest("casing_ac STEP not found")
        shape = load_step(str(step))
        aag = BRepAAG(shape)
        analysis = build_v3_analysis(shape, aag=aag)
        intents = analysis["intents"]
        # Pick OD 39.20, ID 37.60 (explicitly on front side view like V2 benchmark!), wall 0.80, height 14.90
        sels = []
        for it in intents:
            v = round(it["nominal_value"], 2)
            if it["dim_type"] == "DIAMETER" and v in (39.2, 37.6):
                sels.append({"intent_id": it["intent_id"], "view": "front", "side": "LEFT"})
            elif it["measurement_role"] == "ANNULAR_AXIAL_HEIGHT":
                sels.append({"intent_id": it["intent_id"], "view": "front", "side": "TOP"})
        res = render_v3_drawing(
            shape, aag, analysis, sels, OUT_ROOT / "casing_ac_section",
            part_name="MOTOR_CASING-2AC084010H", material_note="SECC t=0.8mm",
            include_section=True,
        )
        self._assert_v3_gates(res, 2, "casing_ac+section")
        self.assertIn("section", res["views"])
        self.assertGreater(res["audit"]["centerline_count"], 0)
        self.assertGreater(res["audit"]["circle_arc_entity_count"], 0)

    def test_shaft_al_with_tolerance_and_parallel_sides(self):
        step = REPO_ROOT / "auto_2d_drawing/output/1AL0W5000H-R03_batch/_parts/2AL0W5010H-R01_1.stp"
        if not step.is_file():
            self.skipTest("shaft_al STEP not found")
        shape = load_step(str(step))
        aag = BRepAAG(shape)
        analysis = build_v3_analysis(shape, aag=aag)
        intents = analysis["intents"]
        sels = []
        for it in intents:
            v = round(it["nominal_value"], 2)
            if it["measurement_role"] == "SHAFT_OVERALL_LENGTH":
                sels.append({
                    "intent_id": it["intent_id"], "view": "front", "side": "RIGHT",
                    "label": "22.10(+0.000/-0.100)",
                })
            elif it["measurement_role"] == "SHAFT_SEGMENT_LENGTH" and abs(v - 16.30) < 0.05:
                # Same stress test as V2: 4 directions on same 16.30 segment!
                for sd in ("TOP", "BOTTOM", "LEFT", "RIGHT"):
                    sels.append({"intent_id": it["intent_id"], "view": "front", "side": sd})
            elif it["measurement_role"] == "SHAFT_SEGMENT_LENGTH" and v in (0.9, 2.1):
                sels.append({"intent_id": it["intent_id"], "view": "front", "side": "BOTTOM"})
            elif it["measurement_role"] == "SHAFT_SEGMENT_DIAMETER" and abs(v - 3.0) < 0.05:
                sels.append({
                    "intent_id": it["intent_id"], "view": "front", "side": "LEFT",
                    "tolerance_config": {"mode": "CUSTOM_LIMITS", "upper_dev": -0.006, "lower_dev": -0.009},
                })
        res = render_v3_drawing(
            shape, aag, analysis, sels, OUT_ROOT / "shaft_al",
            part_name="SHAFT-2AL0W5010H-R01", material_note="SUS420J2 HRC52",
            simplified_views=True,
        )
        self._assert_v3_gates(res, 6, "shaft_al_2view")
        self.assertEqual(res["views"], ["front", "top"])
        self.assertGreater(res["audit"]["centerline_count"], 0)
        self.assertGreater(res["audit"]["circle_arc_entity_count"], 0)

    def test_blade_al_circular_diameters_and_angles(self):
        step = REPO_ROOT / "auto_2d_drawing/output/1AL0W5000H-R03_batch/_parts/AL0W_BLADE_H-R01_1.stp"
        if not step.is_file():
            self.skipTest("blade_al STEP not found")
        shape = load_step(str(step))
        aag = BRepAAG(shape)
        analysis = build_v3_analysis(shape, aag=aag)
        intents = analysis["intents"]
        sels = []
        picked_vals = set()
        for it in intents:
            v = round(it["nominal_value"], 2)
            if it["dim_type"] == "DIAMETER" and v in (32.0, 25.0) and v not in picked_vals:
                picked_vals.add(v)
                sels.append({"intent_id": it["intent_id"], "view": it["preferred_view"], "side": "TOP"})
            elif it["dim_type"] == "ANGULAR" and len([s for s in sels if "angle" in s["intent_id"]]) < 2:
                sels.append({"intent_id": it["intent_id"], "view": it["preferred_view"], "side": "TOP"})
        res = render_v3_drawing(
            shape, aag, analysis, sels, OUT_ROOT / "blade_al",
            part_name="AL0W_BLADE_H-R01", material_note="PBT+30%GF",
        )
        self._assert_v3_gates(res, 2, "blade_al")

    def test_non_fan_bracket_renders_cleanly(self):
        from tests.test_phase2_features import _make_general_mechanical_bracket
        shape = _make_general_mechanical_bracket()
        aag = BRepAAG(shape)
        analysis = build_v3_analysis(shape, aag=aag)
        sels = [{"intent_id": it["intent_id"]} for it in analysis["intents"][:6]]
        res = render_v3_drawing(
            shape, aag, analysis, sels, OUT_ROOT / "non_fan_bracket",
            part_name="GENERIC_BRACKET_01", material_note="AL6061-T6 CNC",
        )
        self._assert_v3_gates(res, 4, "non_fan_bracket")


if __name__ == "__main__":
    unittest.main(verbosity=2)
