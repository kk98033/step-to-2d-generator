"""Stage 1 (P0-1 ~ P0-5) Generality Hardening Unit & Geometry Regression Tests."""

from __future__ import annotations

import math
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from drawing_v3_aag import DEFAULT_V3_HIST_DB, V3EngineService
from drawing_v3_aag.engine.radial_band_pattern_features import (
    build_radial_band_candidate_rules,
    detect_radial_pattern_bands,
)
from drawing_v3_aag.engine.v3_main import (
    _axial_overall_role_for_axis,
    _is_oblique_planar_span,
    _is_rotational_redundant_rect_envelope,
)


def _make_synthetic_radial_view() -> dict:
    """Create a 2D projected view with concentric inner (10x 36deg pitch) and outer (13x 20deg gap) radial slots."""
    edges = [
        {"type": "circle", "center": [0.0, 0.0], "radius": 38.0},
        {"type": "circle", "center": [0.0, 0.0], "radius": 20.0},
    ]

    def _add_band(count: int, elem_deg: float, r_in: float, r_out: float) -> None:
        pitch = 360.0 / count
        for k in range(count):
            for ang in (k * pitch, k * pitch + elem_deg):
                rad = math.radians(ang)
                edges.append({
                    "type": "line",
                    "p1": [r_in * math.cos(rad), r_in * math.sin(rad)],
                    "p2": [r_out * math.cos(rad), r_out * math.sin(rad)],
                })

    # Inner hub band: 10 ribs of 6 deg each (30 deg gap, 36 deg pitch)
    _add_band(10, 6.0, 7.0, 11.0)
    # Outer annular band: 13 ribs of 7.69 deg, gaps ~20 deg
    _add_band(13, 360.0 / 13.0 - 20.0, 18.0, 24.0)
    return {"bbox": [-38.0, -38.0, 38.0, 38.0], "visible": edges, "hidden": []}


class TestStage1P0Hardening(unittest.TestCase):
    def test_p0_5_radial_band_builtin_zero_experimental_dependency(self):
        leaked = [m for m in sys.modules if "experimental_lab" in m]
        self.assertEqual(leaked, [], f"experimental_lab leaked into sys.modules: {leaked}")

        view = _make_synthetic_radial_view()
        res = detect_radial_pattern_bands(view)
        self.assertTrue(res["resolved"])
        self.assertEqual(res["pattern_count"], 2)
        rules = build_radial_band_candidate_rules(res, "front")
        by_id = {r["rule_id"]: r for r in rules}
        self.assertIn("outer_annular_slots.full_angle", by_id)
        self.assertIn("outer_annular_slots.half_angle", by_id)
        self.assertAlmostEqual(float(by_id["outer_annular_slots.full_angle"]["nominal_value"]), 20.0, places=1)
        self.assertAlmostEqual(float(by_id["outer_annular_slots.half_angle"]["nominal_value"]), 10.0, places=1)
        self.assertEqual(int(by_id["outer_annular_slots.full_angle"]["pattern_count"]), 13)

    def test_p0_1_oblique_planar_span_guard(self):
        self.assertTrue(
            _is_oblique_planar_span({
                "dim_type": "LINEAR",
                "measurement_role": "PLANAR_WALL_THICKNESS",
                "axis_dir": [0.707, 0.707, 0.0],
            })
        )
        self.assertTrue(
            _is_oblique_planar_span({
                "dim_type": "LINEAR",
                "measurement_role": "PLANAR_SPAN_DISTANCE",
                "axis_dir": [0.83, 0.55, 0.0],
            })
        )
        self.assertFalse(
            _is_oblique_planar_span({
                "dim_type": "LINEAR",
                "measurement_role": "PLANAR_WALL_THICKNESS",
                "axis_dir": [0.0, 0.0, 1.0],
            })
        )

    def test_p0_3_axis_agnostic_rotational_envelope_guards(self):
        # Y-axis impeller: X and Z rectangular envelopes are redundant; Y is axial height
        y_ax = (0.0, 1.0, 0.0)
        self.assertEqual(_axial_overall_role_for_axis(y_ax), "OVERALL_HEIGHT_Y")
        self.assertTrue(_is_rotational_redundant_rect_envelope({"measurement_role": "OVERALL_WIDTH_X"}, None, y_ax))
        self.assertTrue(_is_rotational_redundant_rect_envelope({"measurement_role": "OVERALL_DEPTH_Z"}, None, y_ax))
        self.assertFalse(_is_rotational_redundant_rect_envelope({"measurement_role": "OVERALL_HEIGHT_Y"}, None, y_ax))

        # X-axis rotor: Y and Z rectangular envelopes are redundant; X is axial height
        x_ax = (1.0, 0.0, 0.0)
        self.assertEqual(_axial_overall_role_for_axis(x_ax), "OVERALL_WIDTH_X")
        self.assertFalse(_is_rotational_redundant_rect_envelope({"measurement_role": "OVERALL_WIDTH_X"}, None, x_ax))
        self.assertTrue(_is_rotational_redundant_rect_envelope({"measurement_role": "OVERALL_HEIGHT_Y"}, None, x_ax))
        self.assertTrue(_is_rotational_redundant_rect_envelope({"measurement_role": "OVERALL_DEPTH_Z"}, None, x_ax))

    def test_p0_2_cold_start_nonfan_flange_and_bracket(self):
        from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
        from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
        from OCC.Core.STEPControl import STEPControl_AsIs, STEPControl_Writer
        from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

        def _write_stp(shape, path: Path) -> Path:
            w = STEPControl_Writer()
            w.Transfer(shape, STEPControl_AsIs)
            w.Write(str(path))
            return path

        with tempfile.TemporaryDirectory(prefix="v3_p0_2_", ignore_cleanup_errors=True) as td:
            tdir = Path(td)
            # 1) Stepped circular flange: Ø80 base, Ø44 boss, Ø20 bore, Ø30 cbore, 4x Ø6.5 on PCD Ø60
            base = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1)), 40.0, 12.0).Shape()
            boss = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 12.0), gp_Dir(0, 0, 1)), 22.0, 18.0).Shape()
            body = BRepAlgoAPI_Fuse(base, boss).Shape()
            body = BRepAlgoAPI_Cut(
                body, BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, -1.0), gp_Dir(0, 0, 1)), 10.0, 35.0).Shape()
            ).Shape()
            body = BRepAlgoAPI_Cut(
                body, BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 22.0), gp_Dir(0, 0, 1)), 15.0, 12.0).Shape()
            ).Shape()
            for ang_deg in (45, 135, 225, 315):
                rad = math.radians(ang_deg)
                hx, hy = 30.0 * math.cos(rad), 30.0 * math.sin(rad)
                body = BRepAlgoAPI_Cut(
                    body, BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hx, hy, -1.0), gp_Dir(0, 0, 1)), 3.25, 16.0).Shape()
                ).Shape()
            flange_stp = _write_stp(body, tdir / "flange.stp")

            # 2) Machined L-bracket: 90x50x52 with 2x Ø8 vertical and 2x Ø7 horizontal holes
            b_base = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 0), 90.0, 50.0, 10.0).Shape()
            b_wall = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 10.0), 14.0, 50.0, 42.0).Shape()
            b_body = BRepAlgoAPI_Fuse(b_base, b_wall).Shape()
            for hy in (14.0, 36.0):
                b_body = BRepAlgoAPI_Cut(
                    b_body, BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(65.0, hy, -1.0), gp_Dir(0, 0, 1)), 4.0, 14.0).Shape()
                ).Shape()
            for hy in (15.0, 35.0):
                b_body = BRepAlgoAPI_Cut(
                    b_body, BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(-1.0, hy, 34.0), gp_Dir(1, 0, 0)), 3.5, 18.0).Shape()
                ).Shape()
            bracket_stp = _write_stp(b_body, tdir / "bracket.stp")

            svc = V3EngineService(
                tdir / "runs",
                personal_db_path=tdir / "p.db",
                historical_db_path=DEFAULT_V3_HIST_DB,
            )

            # Verify flange cold start: Ø80, 4xØ6.5, PCD Ø60, total height 30, and NO duplicates
            ana_f = svc.load_and_analyse(flange_stp, profile_id="cold_user")
            sel_f = [it for it in ana_f["intents"] if it.get("default_selected")]
            sel_f_roles_noms = [(it["measurement_role"], round(float(it["nominal_value"]), 1)) for it in sel_f]
            self.assertTrue(any(abs(n - 80.0) < 0.2 and r in ("BOSS_DIAMETER", "ANNULAR_OUTER_DIAMETER") for r, n in sel_f_roles_noms), sel_f_roles_noms)
            self.assertTrue(any(r in ("PATTERN_HOLE_DIAMETER", "HOLE_PATTERN_DIAMETER") and abs(n - 6.5) < 0.2 for r, n in sel_f_roles_noms), sel_f_roles_noms)
            self.assertTrue(any(r == "HOLE_PATTERN_PCD" and abs(n - 60.0) < 0.2 for r, n in sel_f_roles_noms), sel_f_roles_noms)
            # Ensure Ø44 is NOT selected twice
            d44_cnt = sum(1 for it in sel_f if it["dim_type"] == "DIAMETER" and abs(float(it["nominal_value"]) - 44.0) < 0.2)
            self.assertLessEqual(d44_cnt, 1, sel_f_roles_noms)

            # Verify bracket cold start: 90x50x52 + 2xØ7 + 2xØ8 + no duplicate single holes
            ana_b = svc.load_and_analyse(bracket_stp, profile_id="cold_user")
            sel_b = [it for it in ana_b["intents"] if it.get("default_selected")]
            sel_b_roles = {it["measurement_role"] for it in sel_b}
            self.assertIn("OVERALL_WIDTH_X", sel_b_roles)
            self.assertIn("OVERALL_HEIGHT_Y", sel_b_roles)
            self.assertIn("OVERALL_DEPTH_Z", sel_b_roles)
            self.assertTrue("PATTERN_HOLE_DIAMETER" in sel_b_roles or "HOLE_PATTERN_DIAMETER" in sel_b_roles, sel_b_roles)
            single_holes = [it for it in sel_b if it["measurement_role"] == "HOLE_DIAMETER"]
            self.assertEqual(single_holes, [], f"Single holes covered by patterns should not be auto-selected: {single_holes}")


if __name__ == "__main__":
    unittest.main()
