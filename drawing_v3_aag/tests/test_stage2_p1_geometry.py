"""Stage 2 (P1-1 ~ P1-2) Geometry, HLR Routing, Sectioning, CJK Notes & Audit Tests.

Uses 100% synthetic OpenCASCADE / DXF geometries (zero external data or proprietary references).
"""

from __future__ import annotations

import math
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import ezdxf

from drawing_v3_aag import V3EngineService
from drawing_v3_aag.engine.brep_aag import BRepAAG
from drawing_v3_aag.engine.intent_builder import build_v3_analysis
from drawing_v3_aag.engine.primitive_extractors import merge_logical_cylinders
from drawing_v3_aag.engine.quality_audit import APPID, audit_v3_dxf
from drawing_v3_aag.engine.v3_main import (
    _compute_recommended_include_section,
    _tier_c_relative_cap,
)
from drawing_v3_aag.engine.v3_renderer import (
    _build_universal_section_view,
    _cap_and_balance_thin_view_linears,
    _is_intent_visible_in_hlr,
    _prepare_clean_drawing_notes,
    render_v3_drawing,
)


def _export_step(shape, out_path: Path) -> Path:
    from OCC.Core.STEPControl import STEPControl_AsIs, STEPControl_Writer

    writer = STEPControl_Writer()
    writer.Transfer(shape, STEPControl_AsIs)
    writer.Write(str(out_path))
    return out_path


def _make_synthetic_stepped_flange():
    """Stepped circular flange: OD 80, boss OD 44, through-bore ID 20, counterbore ID 30, 4x ID 6.5 on PCD 60."""
    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

    base = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1)), 40.0, 12.0).Shape()
    boss = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 12.0), gp_Dir(0, 0, 1)), 22.0, 18.0).Shape()
    body = BRepAlgoAPI_Fuse(base, boss).Shape()
    bore = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, -1.0), gp_Dir(0, 0, 1)), 10.0, 35.0).Shape()
    body = BRepAlgoAPI_Cut(body, bore).Shape()
    cbore = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 22.0), gp_Dir(0, 0, 1)), 15.0, 12.0).Shape()
    body = BRepAlgoAPI_Cut(body, cbore).Shape()
    for ang_deg in (45, 135, 225, 315):
        rad = math.radians(ang_deg)
        hx, hy = 30.0 * math.cos(rad), 30.0 * math.sin(rad)
        hole = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hx, hy, -1.0), gp_Dir(0, 0, 1)), 3.25, 16.0).Shape()
        body = BRepAlgoAPI_Cut(body, hole).Shape()
    return body


def _make_synthetic_l_bracket():
    """Machined L-bracket with 2 vertical base through-holes and 2 horizontal upright-wall through-holes."""
    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

    base = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 0), 90.0, 50.0, 10.0).Shape()
    wall = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 10.0), 14.0, 50.0, 42.0).Shape()
    body = BRepAlgoAPI_Fuse(base, wall).Shape()
    for hy in (14.0, 36.0):
        h = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(65.0, hy, -1.0), gp_Dir(0, 0, 1)), 4.0, 14.0).Shape()
        body = BRepAlgoAPI_Cut(body, h).Shape()
    for hy in (15.0, 35.0):
        h = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(-1.0, hy, 34.0), gp_Dir(1, 0, 0)), 3.5, 18.0).Shape()
        body = BRepAlgoAPI_Cut(body, h).Shape()
    return body


def _make_synthetic_counterbored_square_frame():
    """Non-rotational square housing (60x60x24) with central coaxial stepped counterbore (ID 10 + ID 16)."""
    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

    outer = BRepPrimAPI_MakeBox(gp_Pnt(-30.0, -30.0, 0.0), 60.0, 60.0, 24.0).Shape()
    cavity = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 4.0), gp_Dir(0, 0, 1)), 24.0, 22.0).Shape()
    body = BRepAlgoAPI_Cut(outer, cavity).Shape()
    hub = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 0.0), gp_Dir(0, 0, 1)), 12.0, 20.0).Shape()
    body = BRepAlgoAPI_Fuse(body, hub).Shape()
    bore_small = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, -1.0), gp_Dir(0, 0, 1)), 5.0, 26.0).Shape()
    body = BRepAlgoAPI_Cut(body, bore_small).Shape()
    bore_step = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 11.0), gp_Dir(0, 0, 1)), 8.0, 14.0).Shape()
    body = BRepAlgoAPI_Cut(body, bore_step).Shape()
    return body


def _make_synthetic_occluded_hub_cup():
    """Closed-back cup (OD 50, H 22) with an internal stepped counterbore hidden behind the front cap."""
    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

    # Front (+Z) is closed by a 4 mm solid cap except for a small Ø6 through-hole;
    # inside (from z=0..18, open only to -Z back or recessed inside) sits a Ø14 internal stepped chamber!
    outer = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 0.0), gp_Dir(0, 0, 1)), 25.0, 22.0).Shape()
    # Closed internal stepped cavity: small bore Ø6 through z=0..22, wider chamber Ø14 ONLY at z=6..16 (closed on BOTH ends!)
    small_thru = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, -1.0), gp_Dir(0, 0, 1)), 3.0, 24.0).Shape()
    hidden_chamber = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 6.0), gp_Dir(0, 0, 1)), 7.0, 10.0).Shape()
    body = BRepAlgoAPI_Cut(outer, small_thru).Shape()
    body = BRepAlgoAPI_Cut(body, hidden_chamber).Shape()
    return body


def _make_synthetic_solid_shaft():
    """Solid stepped shaft with zero internal bores."""
    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Fuse
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

    s1 = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 0.0), gp_Dir(0, 0, 1)), 4.0, 20.0).Shape()
    s2 = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 20.0), gp_Dir(0, 0, 1)), 6.0, 30.0).Shape()
    return BRepAlgoAPI_Fuse(s1, s2).Shape()


def _make_synthetic_thin_plate():
    """Thin 2.0 mm flat mounting plate with 2 plain through-holes (no deep stepped bore)."""
    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

    plate = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 0), 80.0, 60.0, 2.0).Shape()
    for hx in (20.0, 60.0):
        hole = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hx, 30.0, -1.0), gp_Dir(0, 0, 1)), 2.5, 4.0).Shape()
        plate = BRepAlgoAPI_Cut(plate, hole).Shape()
    return plate


class TestStage2P1Geometry(unittest.TestCase):
    def test_p1_1a_angular_hlr_visibility(self):
        # Open radial slot view: real radial line walls at -100 deg and -80 deg from r=14..24
        open_edges = [
            {"type": "circle", "center": [0.0, 0.0], "radius": 30.0},
            {"type": "circle", "center": [0.0, 0.0], "radius": 14.0},
        ]
        for ang_deg in (-100.0, -80.0):
            rad = math.radians(ang_deg)
            open_edges.append({
                "type": "line",
                "p1": [14.0 * math.cos(rad), 14.0 * math.sin(rad)],
                "p2": [24.0 * math.cos(rad), 24.0 * math.sin(rad)],
            })
        # Closed solid back cap: concentric circles ONLY, no radial slot walls
        closed_cap_edges = [
            {"type": "circle", "center": [0.0, 0.0], "radius": 30.0},
            {"type": "circle", "center": [0.0, 0.0], "radius": 19.0},
            {"type": "circle", "center": [0.0, 0.0], "radius": 14.0},
        ]

        width_intent = {
            "intent_id": "outer_slots.full_angle",
            "dim_type": "ANGULAR",
            "source_layer": "LAYER_2B_RADIAL",
            "measurement_role": "RADIAL_SLOT_WIDTH_ANGLE",
            "anchors_by_view": {
                "back": {
                    "mode": "ANGULAR_RAYS",
                    "center": [0.0, 0.0],
                    "angle_start_deg": -100.0,
                    "angle_end_deg": -80.0,
                    "radius": 36.0,
                    "r_anchor": 19.0,
                }
            },
        }
        half_intent = {
            "intent_id": "outer_slots.half_angle",
            "dim_type": "ANGULAR",
            "source_layer": "LAYER_2B_RADIAL",
            "measurement_role": "RADIAL_SLOT_HALF_ANGLE",
            "anchors_by_view": {
                "back": {
                    "mode": "ANGULAR_RAYS",
                    "center": [0.0, 0.0],
                    "angle_start_deg": -100.0,
                    "angle_end_deg": -90.0,
                    "radius": 32.0,
                    "r_anchor": 19.0,
                }
            },
        }

        self.assertTrue(_is_intent_visible_in_hlr(width_intent, "back", open_edges))
        self.assertFalse(_is_intent_visible_in_hlr(width_intent, "back", closed_cap_edges))
        self.assertTrue(_is_intent_visible_in_hlr(half_intent, "back", open_edges))
        self.assertFalse(_is_intent_visible_in_hlr(half_intent, "back", closed_cap_edges))

    def test_p1_1b_and_1d_l_bracket_no_redundant_back_and_pitch_on_right(self):
        shape = _make_synthetic_l_bracket()
        aag = BRepAAG(shape)
        ana = build_v3_analysis(shape, aag=aag)

        # P1-1D: Horizontal holes on upright wall (axis_dir = (1, 0, 0), pitch = 20.00 mm) must route to RIGHT VIEW!
        pitch_20 = [
            it for it in ana["intents"]
            if it.get("measurement_role") == "HOLE_PATTERN_PITCH"
            and abs(float(it.get("nominal_value") or 0.0) - 20.0) < 0.1
        ]
        self.assertTrue(pitch_20, "Expected 20.00 mm upright wall hole pattern pitch intent")
        self.assertEqual(pitch_20[0]["preferred_view"], "right")

        # Vertical base holes (axis_dir = (0, 0, 1), pitch = 22.00 mm) must route to FRONT VIEW!
        pitch_22 = [
            it for it in ana["intents"]
            if it.get("measurement_role") == "HOLE_PATTERN_PITCH"
            and abs(float(it.get("nominal_value") or 0.0) - 22.0) < 0.1
        ]
        self.assertTrue(pitch_22, "Expected 22.00 mm base hole pattern pitch intent")
        self.assertEqual(pitch_22[0]["preferred_view"], "front")

        # P1-1B: Rendering the through-hole bracket must NOT spawn a redundant BACK VIEW
        with tempfile.TemporaryDirectory(prefix="v4_p1_bracket_", ignore_cleanup_errors=True) as td:
            tdir = Path(td)
            stp = _export_step(shape, tdir / "synthetic_l_bracket.stp")
            svc = V3EngineService(tdir / "runs")
            ana_svc = svc.load_and_analyse(stp, profile_id="unit_test")
            self.assertFalse(ana_svc["recommended_include_section"])

            sels = [
                {"intent_id": it["intent_id"], "view": it.get("preferred_view"), "side": it.get("default_side")}
                for it in ana_svc["intents"]
                if it.get("default_selected")
            ]
            res = render_v3_drawing(
                shape, aag, ana_svc, sels, tdir / "out",
                part_name="SYNTHETIC_BRACKET", include_section=False,
            )
            self.assertNotIn("back", res["views"], f"Through-hole bracket must not spawn BACK VIEW: {res['views']}")
            self.assertEqual(res["audit"]["floating_dimension_count"], 0, res["audit"]["floating_dimensions"])
            self.assertEqual(res["audit"]["audit_error_count"], 0)

    def test_p1_1c_occluded_internal_bore_routes_to_section(self):
        shape = _make_synthetic_occluded_hub_cup()
        aag = BRepAAG(shape)
        ana = build_v3_analysis(shape, aag=aag)

        # Find the Ø14 completely internal hidden chamber intent
        hidden_14 = [
            it for it in ana["intents"]
            if it.get("dim_type") == "DIAMETER"
            and abs(float(it.get("nominal_value") or 0.0) - 14.0) < 0.1
        ]
        self.assertTrue(hidden_14, "Expected internal Ø14 occluded bore intent")
        outer_50 = [
            it for it in ana["intents"]
            if it.get("dim_type") == "DIAMETER"
            and abs(float(it.get("nominal_value") or 0.0) - 50.0) < 0.1
        ]
        thru_6 = [
            it for it in ana["intents"]
            if it.get("dim_type") == "DIAMETER"
            and abs(float(it.get("nominal_value") or 0.0) - 6.0) < 0.1
        ]
        sels = [
            {"intent_id": it["intent_id"], "view": it.get("preferred_view"), "side": it.get("default_side")}
            for it in (outer_50[:1] + thru_6[:1] + hidden_14[:1])
        ]

        with tempfile.TemporaryDirectory(prefix="v4_p1_occluded_", ignore_cleanup_errors=True) as td:
            res = render_v3_drawing(
                shape, aag, ana, sels, Path(td) / "out",
                part_name="SYNTHETIC_CUP", include_section=True,
            )
            self.assertIn("section", res["views"])
            recs_14 = [
                r for r in res["audit"]["dimension_records"]
                if abs(float(r.get("nominal") or 0.0) - 14.0) < 0.1
            ]
            self.assertTrue(recs_14, "Expected rendered Ø14 dimension record")
            self.assertEqual(recs_14[0]["view"], "section", f"Occluded Ø14 bore must route to SECTION A-A: {recs_14}")
            self.assertEqual(recs_14[0]["render_mode"], "SIDE_LINEAR_DIAMETER")
            self.assertEqual(res["audit"]["floating_dimension_count"], 0, res["audit"]["floating_dimensions"])

    def test_p1_2a_recommended_include_section_and_non_rotational_section(self):
        # 1. Stepped circular flange -> True
        flange_sh = _make_synthetic_stepped_flange()
        flange_aag = BRepAAG(flange_sh)
        flange_ana = build_v3_analysis(flange_sh, aag=flange_aag)
        rec_f, reason_f = _compute_recommended_include_section(flange_aag, flange_ana, merge_logical_cylinders(flange_aag))
        self.assertTrue(rec_f, f"Stepped flange should recommend section (got {reason_f})")

        # 2. Counterbored square frame (non-rotational!) -> True AND _build_universal_section_view succeeds!
        frame_sh = _make_synthetic_counterbored_square_frame()
        frame_aag = BRepAAG(frame_sh)
        frame_ana = build_v3_analysis(frame_sh, aag=frame_aag)
        frame_cyls = merge_logical_cylinders(frame_aag)
        rec_fr, reason_fr = _compute_recommended_include_section(frame_aag, frame_ana, frame_cyls)
        self.assertTrue(rec_fr, f"Counterbored square frame should recommend section (got {reason_fr})")

        from auto_2d_drawing.view_projector import ViewProjector

        sec_data = _build_universal_section_view(
            ViewProjector(), frame_sh, frame_aag, frame_cyls, classification=frame_ana["classification"]
        )
        self.assertIsNotNone(sec_data, "Non-rotational counterbored frame must build a valid SECTION A-A")
        self.assertIsNotNone(sec_data["section_axis"])
        self.assertEqual(sec_data["parent_view"], "front")
        self.assertTrue(len(sec_data["hatch_loops"]) > 0, "Counterbored frame section must produce solid hatch loops")

        # 3. Solid stepped shaft (no internal bore) -> False
        shaft_sh = _make_synthetic_solid_shaft()
        shaft_aag = BRepAAG(shaft_sh)
        shaft_ana = build_v3_analysis(shaft_sh, aag=shaft_aag)
        rec_s, reason_s = _compute_recommended_include_section(shaft_aag, shaft_ana, merge_logical_cylinders(shaft_aag))
        self.assertFalse(rec_s, f"Solid shaft with no bore must not recommend section (got {reason_s})")

        # 4. Thin 2.0 mm flat plate -> False
        plate_sh = _make_synthetic_thin_plate()
        plate_aag = BRepAAG(plate_sh)
        plate_ana = build_v3_analysis(plate_sh, aag=plate_aag)
        rec_p, reason_p = _compute_recommended_include_section(plate_aag, plate_ana, merge_logical_cylinders(plate_aag))
        self.assertFalse(rec_p, f"Thin flat plate must not recommend section (got {reason_p})")

    def test_p1_2b_thin_side_view_cap_6_per_side_and_priority(self):
        # Simulate a thin horizontal edge view (100 x 10 mm, aspect = 0.10 < 0.25) with 16 vertical linear steps
        pbox = (0.0, 0.0, 100.0, 10.0)
        items = []
        # 1 overall thickness (10.0), 1 CPK (4.5), 2 explicit tol (6.0, 3.2), and 12 general-tol small steps
        specs = [
            ("overall_h", "OVERALL_HEIGHT_Y", 10.0, False, {"mode": "NONE"}, 95, 50.0),
            ("cpk_step", "STEP_HEIGHT", 4.5, True, {"mode": "SYMMETRIC", "tol": 0.05}, 85, 20.0),
            ("exp_tol_1", "STEP_HEIGHT", 6.0, False, {"mode": "SYMMETRIC", "tol": 0.1}, 80, 70.0),
            ("exp_tol_2", "STEP_HEIGHT", 3.2, False, {"mode": "SYMMETRIC", "tol": 0.05}, 78, 30.0),
        ]
        for k in range(12):
            specs.append((f"gen_step_{k:02d}", "STEP_HEIGHT", 0.6 + k * 0.5, False, {"mode": "NONE"}, 60, 5.0 + k * 7.5))

        for iid, role, nom, is_cpk, tc, prio, x_pos in specs:
            sel = {"intent_id": iid, "side": "LEFT", "is_critical_cpk": is_cpk, "tolerance_config": tc}
            intent = {
                "intent_id": iid,
                "measurement_role": role,
                "dim_type": "LINEAR",
                "nominal_value": nom,
                "label": f"{nom:.2f}",
                "priority": prio,
                "default_side": "LEFT",
                "anchors_by_view": {
                    "front": {"mode": "TRUE_LINEAR", "p1": [x_pos, 0.0], "p2": [x_pos, nom]}
                },
            }
            items.append((sel, intent))

        kept, side_ov = _cap_and_balance_thin_view_linears(items, "front", pbox, max_per_side=6)
        self.assertLessEqual(len(kept), 12)
        kept_ids = {it["intent_id"] for _, it in kept}
        # High-priority dims MUST survive over smallest general-tolerance steps
        for must_keep in ("overall_h", "cpk_step", "exp_tol_1", "exp_tol_2"):
            self.assertIn(must_keep, kept_ids)
        # Smallest redundant general steps (0.6, 1.1, 1.6, 2.1) must be suppressed
        self.assertNotIn("gen_step_00", kept_ids)
        # Balanced across LEFT and RIGHT, <= 6 per side!
        left_cnt = sum(1 for sel, _ in kept if side_ov.get(id(sel), "LEFT") == "LEFT")
        right_cnt = sum(1 for sel, _ in kept if side_ov.get(id(sel), "LEFT") == "RIGHT")
        self.assertLessEqual(left_cnt, 6)
        self.assertLessEqual(right_cnt, 6)
        self.assertEqual(left_cnt + right_cnt, len(kept))

    def test_p1_2c_cjk_notes_rendering_and_zero_audit_errors(self):
        notes = [
            "未標示公差依 ISO 2768-mK 辦理，圓角 R0.5±0.1",
            "去毛邊不可有毛刺，表面粗糙度 Ra ≦ 1.6 μm",
            "工作溫度範圍 -20℃ ~ +85℃，孔徑 Ø6.50° 倒角 45°",
            "材質：鋁合金 ADC12，陽極處理（黑色霧面）",
            "重要管制尺寸（CPK ≧ 1.33）需全檢紀錄",
            "ALL DIMENSIONS IN MM, REMOVE SHARP EDGES 0.2x45°",
            "未註明拔模角 1.5° 以內",
            "分模線毛邊高度 ≦ 0.15 mm",
        ]
        cleaned = _prepare_clean_drawing_notes(notes, max_lines=12)
        self.assertEqual(len(cleaned), 8)
        self.assertIn("去毛邊", cleaned[1])
        self.assertIn("℃", cleaned[2])
        self.assertIn("≦", cleaned[1])

        shape = _make_synthetic_thin_plate()
        aag = BRepAAG(shape)
        ana = build_v3_analysis(shape, aag=aag)
        sels = [
            {"intent_id": it["intent_id"], "view": it.get("preferred_view"), "side": it.get("default_side")}
            for it in ana["intents"][:4]
        ]

        with tempfile.TemporaryDirectory(prefix="v4_p1_cjk_notes_", ignore_cleanup_errors=True) as td:
            out_dir = Path(td) / "out"
            res = render_v3_drawing(
                shape, aag, ana, sels, out_dir,
                part_name="SYNTHETIC_PLATE_01",
                material_note="鋁合金 AL5052",
                drawing_notes=notes,
                include_section=False,
            )
            dxf_path = Path(res["files"]["dxf"])
            png_path = Path(res["files"]["png"])
            pdf_path = Path(res["files"]["pdf"])
            self.assertTrue(dxf_path.is_file())
            self.assertTrue(png_path.is_file() and png_path.stat().st_size > 5000)
            self.assertTrue(pdf_path.is_file() and pdf_path.stat().st_size > 1000)

            doc = ezdxf.readfile(str(dxf_path))
            aud = doc.audit()
            self.assertEqual(len(aud.errors), 0, f"DXF audit errors: {aud.errors}")
            self.assertEqual(len(aud.fixes), 0, f"DXF audit fixes: {aud.fixes}")
            self.assertIn("CJK_NOTE", doc.styles)

            sheet = doc.layouts.get("V3_ENGINEERING_SHEET")
            sheet_texts = [e.dxf.text for e in sheet.query("TEXT")]
            joined = "\n".join(sheet_texts)
            self.assertIn("去毛邊不可有毛刺", joined)
            self.assertIn("工作溫度範圍 -20℃ ~ +85℃", joined)
            self.assertIn("分模線毛邊高度 ≦ 0.15 mm", joined)

    def test_p1_2d_quality_audit_floating_and_duplicate_detection(self):
        with tempfile.TemporaryDirectory(prefix="v4_p1_audit_", ignore_cleanup_errors=True) as td:
            dxf_p = Path(td) / "audit_phys.dxf"
            doc = ezdxf.new("R2010", setup=True)
            doc.units = ezdxf.units.MM
            doc.appids.add(APPID)
            doc.layers.add("VISIBLE", color=7)
            doc.layers.add("DIM", color=5)
            msp = doc.modelspace()

            # Real visible 40x20 rectangle at (0,0)-(40,20) + real visible circle Ø10 at (10,10)
            msp.add_lwpolyline([(0, 0), (40, 0), (40, 20), (0, 20)], close=True, dxfattribs={"layer": "VISIBLE"})
            msp.add_circle((10, 10), 5.0, dxfattribs={"layer": "VISIBLE"})

            # 1. Valid linear dim anchored ON visible edges (0,0)-(40,0) -> NOT floating
            d_ok = msp.add_linear_dim(base=(20, -10), p1=(0, 0), p2=(40, 0), dimstyle="EZDXF", dxfattribs={"layer": "DIM"})
            d_ok.render()
            d_ok.dimension.set_xdata(APPID, [(1000, '{"intent_id":"w_ok","view":"front","render_mode":"TRUE_LINEAR","nominal":40.0}')])

            # 2. Floating linear dim anchored in empty air at (10, 8)-(30, 8) (8mm from bottom edge!)
            d_fl = msp.add_linear_dim(base=(20, 32), p1=(10, 8), p2=(30, 8), dimstyle="EZDXF", dxfattribs={"layer": "DIM"})
            d_fl.render()
            d_fl.dimension.set_xdata(APPID, [(1000, '{"intent_id":"bad_float","view":"front","render_mode":"TRUE_LINEAR","nominal":20.0}')])

            # 3. Virtual PCD diameter Ø30 at (20, 10) -> MUST be ignored (NOT flagged as floating!)
            d_pcd = msp.add_diameter_dim(center=(20, 10), radius=15.0, angle=45, text="PCD %%c<>", dimstyle="EZDXF", dxfattribs={"layer": "DIM"})
            d_pcd.render()
            d_pcd.dimension.set_xdata(APPID, [(1000, '{"intent_id":"pat.pcd_diameter","view":"front","render_mode":"CIRCULAR_DIAMETER","nominal":30.0}')])

            # 4. Duplicate envelope diameter Ø40 on same view as linear 40.0 -> duplicate_envelope_warnings!
            msp.add_circle((20, 10), 20.0, dxfattribs={"layer": "VISIBLE"})
            d_dup = msp.add_diameter_dim(center=(20, 10), radius=20.0, angle=135, dimstyle="EZDXF", dxfattribs={"layer": "DIM"})
            d_dup.render()
            d_dup.dimension.set_xdata(APPID, [(1000, '{"intent_id":"dup_od","view":"front","render_mode":"CIRCULAR_DIAMETER","nominal":40.0}')])

            doc.saveas(str(dxf_p))

            res_default = audit_v3_dxf(dxf_p, strict_physics=False)
            self.assertGreaterEqual(res_default["floating_dimension_count"], 1)
            flagged_ids = {f.get("intent_id") for f in res_default["floating_dimensions"]}
            self.assertIn("bad_float", flagged_ids)
            self.assertNotIn("w_ok", flagged_ids)
            self.assertNotIn("pat.pcd_diameter", flagged_ids)
            self.assertTrue(len(res_default["duplicate_envelope_warnings"]) >= 1)

            res_strict = audit_v3_dxf(dxf_p, strict_physics=True)
            self.assertFalse(res_strict["passed"])

    def test_tier_c_small_feature_5pct_cap_on_cross_model_siblings(self):
        # Cross-model blind sibling (drawing_sim = 0.74 < 0.80):
        # Small feature <= 12.0 mm must cap strictly at <= 5%, rejecting a 9.1% (5.00 <- 5.50) mismatch!
        cap_small = _tier_c_relative_cap(ref_nom=5.50, drawing_sim=0.74, is_high_fidelity_twin=False)
        self.assertLessEqual(cap_small, 0.05)
        self.assertGreater(abs(5.00 - 5.50), max(0.04, 5.50 * cap_small))

        # Larger feature > 12.0 mm on cross-model sibling capped at <= 8%
        cap_large = _tier_c_relative_cap(ref_nom=45.0, drawing_sim=0.74, is_high_fidelity_twin=False)
        self.assertLessEqual(cap_large, 0.08)

        # High-fidelity twin remains tightly capped at 3%
        cap_twin = _tier_c_relative_cap(ref_nom=25.0, drawing_sim=0.92, is_high_fidelity_twin=True)
        self.assertLessEqual(cap_twin, 0.03)

    def test_m5_part_family_envelope_guards_reject_flat_plates_and_square_blocks(self):
        """Regression test (M5 cross-category visual audit):
        1. Flat coldplate with collinear channel must NOT classify as SHAFT.
        2. Elongated bent pipe / rectangular plate with BSpline fillets must NOT classify as IMPELLER_BLADE.
        3. Square heatsink block with 4 outer box planar walls must NOT classify as IMPELLER_BLADE.
        4. True rotational BSpline disk (0 outer box walls) and true elongated rod still classify correctly.
        """
        from types import SimpleNamespace
        from drawing_v3_aag.engine.semantic_extractors import classify_part_family_aag

        def _fake_aag(size, bspline_cnt, cyl_cnt, plane_cnt, outer_walls=0):
            dx, dy, dz = size
            total = max(1, bspline_cnt + cyl_cnt + plane_cnt)
            faces = {}
            fid = 0
            if outer_walls >= 4:
                wall_specs = [
                    ((0.0, dy / 2.0, dz / 2.0), (-1.0, 0.0, 0.0), dy * dz),
                    ((dx, dy / 2.0, dz / 2.0), (1.0, 0.0, 0.0), dy * dz),
                    ((dx / 2.0, 0.0, dz / 2.0), (0.0, -1.0, 0.0), dx * dz),
                    ((dx / 2.0, dy, dz / 2.0), (0.0, 1.0, 0.0), dx * dz),
                ]
                for ctr, nrm, area in wall_specs:
                    fid += 1
                    faces[f"F{fid}"] = SimpleNamespace(
                        surface_type="PLANE",
                        outward_normal=nrm,
                        center=ctr,
                        area=area,
                    )
            return SimpleNamespace(
                diagonal=(dx * dx + dy * dy + dz * dz) ** 0.5,
                solid_count=1,
                faces=faces,
                summary=lambda: {
                    "face_count": total,
                    "size": size,
                    "bbox_min": (0.0, 0.0, 0.0),
                    "bbox_max": size,
                    "surface_types": {
                        "BSPLINE": bspline_cnt,
                        "CYLINDER": cyl_cnt,
                        "PLANE": plane_cnt,
                    },
                    "cylinder_breakdown": {"concave_holes": 0, "convex_shafts": 0},
                },
            )

        # 1. Flat coldplate (208 x 179 x 24) with long collinear shaft_chain != SHAFT
        plate_aag = _fake_aag((208.0, 179.0, 24.0), bspline_cnt=5, cyl_cnt=40, plane_cnt=80)
        cls_plate = classify_part_family_aag(
            plate_aag,
            {"hole_patterns": [{"count": 4}], "planar_pairs": [{"gap": 24.0}]},
            {
                "shaft_chains": [{"overall_length": 200.0, "max_diameter": 10.0, "axis_dir": (1.0, 0.0, 0.0), "segments": [1, 2]}],
                "annular_composites": [],
            },
        )
        self.assertNotEqual(cls_plate["part_family"], "SHAFT")

        # 2. True elongated axisymmetric shaft (80 x 8 x 8) == SHAFT
        rod_aag = _fake_aag((80.0, 8.0, 8.0), bspline_cnt=0, cyl_cnt=6, plane_cnt=4)
        cls_rod = classify_part_family_aag(
            rod_aag,
            {"hole_patterns": [], "planar_pairs": []},
            {
                "shaft_chains": [{"overall_length": 78.0, "max_diameter": 8.0, "axis_dir": (1.0, 0.0, 0.0), "segments": [1, 2]}],
                "annular_composites": [],
            },
        )
        self.assertEqual(cls_rod["part_family"], "SHAFT")

        # 3. Rectangular backplate (395 x 150 x 9) with BSpline fillets != IMPELLER_BLADE
        rect_aag = _fake_aag((395.0, 150.0, 9.0), bspline_cnt=40, cyl_cnt=50, plane_cnt=60)
        cls_rect = classify_part_family_aag(
            rect_aag,
            {"hole_patterns": [{"count": 8}], "planar_pairs": [{"gap": 9.0}]},
            {"shaft_chains": [], "annular_composites": []},
        )
        self.assertNotEqual(cls_rect["part_family"], "IMPELLER_BLADE")

        # 4. Square server heatsink (92 x 91 x 22) with 4 outer box planar walls != IMPELLER_BLADE
        sq_aag = _fake_aag((92.0, 91.0, 22.0), bspline_cnt=80, cyl_cnt=200, plane_cnt=120, outer_walls=4)
        cls_sq = classify_part_family_aag(
            sq_aag,
            {"hole_patterns": [{"count": 4}], "planar_pairs": [{"gap": 22.0}]},
            {"shaft_chains": [], "annular_composites": []},
        )
        self.assertNotEqual(cls_sq["part_family"], "IMPELLER_BLADE")

        # 5. True circular BSpline fan impeller (111.4 x 111.3 x 18.4, 0 outer box walls) == IMPELLER_BLADE
        imp_aag = _fake_aag((111.4, 111.3, 18.4), bspline_cnt=120, cyl_cnt=150, plane_cnt=100, outer_walls=0)
        cls_imp = classify_part_family_aag(
            imp_aag,
            {"hole_patterns": [], "planar_pairs": []},
            {"shaft_chains": [], "annular_composites": []},
        )
        self.assertEqual(cls_imp["part_family"], "IMPELLER_BLADE")
        self.assertEqual(cls_imp["primary_axis"], (0.0, 0.0, 1.0))


if __name__ == "__main__":
    unittest.main()
