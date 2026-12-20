"""V5-M5 Unit & Real-STEP Integration Tests: Modular Frame Alignment, True Multi-Segment
Stepped Offset Section, Strict ISO 3rd-Angle Cross Layout, Anti-Collinear Dimension Stacker,
Full Multi-Column Notes, Physical Callout Grounding, Precision Formatting & BLADE_ASSY
Zero-Regression (14-Gate Audit).
"""

from __future__ import annotations

import math
import os
from pathlib import Path

import ezdxf
import pytest
from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_Transform
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCC.Core.gp import gp_Ax1, gp_Ax2, gp_Dir, gp_Pnt, gp_Trsf

from drawing_v3_aag.engine.brep_aag import BRepAAG
from drawing_v3_aag.engine.frame_alignment_v5 import (
    align_plan_frame_to_v5_ortho,
    compute_orthogonal_frame_v5,
    detect_keyhole_notch_direction,
    enforce_keyhole_upright_v5,
    measure_frame_orthogonal_roll_error_deg,
)
from drawing_v3_aag.engine.intent_builder import build_v3_analysis
from drawing_v3_aag.engine.iso_layout_v5 import (
    clean_engineering_text,
    compute_locked_view_title_positions,
    ground_process_callout_v5,
    is_non_callout_view_title,
    layout_full_notes_v5,
    layout_viewports_iso_cross_v5,
    plan_and_draw_spec_tables_v5,
    plan_non_collinear_tracks,
    prepare_full_notes_v5,
)
from drawing_v3_aag.engine.stepped_section_renderer import (
    build_stepped_section_geometry,
    compute_locked_section_basis,
    normalize_stepped_section_spec,
    should_allow_detail_b,
)
from drawing_v3_aag.engine.tube_spine_extractor import extract_tube_spine
from drawing_v3_aag.engine.v3_main import load_step
from drawing_v3_aag.engine.v3_renderer import (
    V3ViewProjector,
    _chain_segments_to_loops,
    _extract_sorted_solids,
    _is_longitudinal_solid_shaft,
    _solid_layer_name,
    render_v3_drawing,
)
from drawing_v3_aag.engine.view_alignment import compute_canonical_frame

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SANDBOX_DIR = _REPO_ROOT / "web_app" / "backend" / "data" / "exp_v4_sandbox"
_EXP_PARTS = _SANDBOX_DIR / "output" / "macaw-n_95w-0dm390000h_861532b1_batch" / "_parts"
_HEATPIPE_STP = _EXP_PARTS / "HEATPIPE-2DM391010H_3_1_1.stp"
_PLATE_STP = _EXP_PARTS / "PLATE-2DM391050H_3_1_1.stp"
_FIN_STP = _EXP_PARTS / "FIN-2DM391070H_3_1_1.stp"
_NB_MODULE_STP = _EXP_PARTS / "_full_assembly.stp"
_HOUSING_1FP3D_STP = Path(os.environ.get("CAD_V5_HOUSING_1FP3D_STP", "")) if os.environ.get("CAD_V5_HOUSING_1FP3D_STP") else _SANDBOX_DIR / "_missing_1fp3d.stp"
_BLADE_1AC_STP = _SANDBOX_DIR / "output" / "BLADE_ASSY-1AC085000H-R01_dcd5e7e9_batch" / "_parts" / "_full_assembly.stp"


def _make_tilted_notched_plate(tilt_deg: float = 9.0):
    """Build a 90x60x4 rectangular plate with offset top holes rotated by ``tilt_deg`` around Z."""
    plate = BRepPrimAPI_MakeBox(gp_Pnt(-45.0, -30.0, 0.0), 90.0, 60.0, 4.0).Shape()
    # Two asymmetric holes shifted toward +Y (+18 mm) to test 180° asymmetry polarity
    for hx in (-25.0, 25.0):
        hole = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hx, 18.0, -1.0), gp_Dir(0, 0, 1)), 4.0, 6.0).Shape()
        plate = BRepAlgoAPI_Cut(plate, hole).Shape()
    tr = gp_Trsf()
    tr.SetRotation(gp_Ax1(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1)), math.radians(tilt_deg))
    return BRepBuilderAPI_Transform(plate, tr, True).Shape()


def _make_stepped_bore_block():
    """Synthetic housing block (120x80x16) with 3 bores staggered across different Y planes."""
    blk = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 120.0, 80.0, 16.0).Shape()
    for bx, by, br in ((25.0, 20.0, 6.0), (60.0, 58.0, 9.0), (95.0, 26.0, 5.0)):
        c = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(bx, by, -1.0), gp_Dir(0, 0, 1)), br, 18.0).Shape()
        blk = BRepAlgoAPI_Cut(blk, c).Shape()
    return blk


# ---------------------------------------------------------------------------
# 1. Orthogonal Frame Alignment Tests (Synthetic + Real HEATPIPE/PLATE/FIN/NB)
# ---------------------------------------------------------------------------


def test_v5_frame_alignment_synthetic_tilted_plate_and_180_polarity():
    shp = _make_tilted_notched_plate(tilt_deg=9.0)
    aag = BRepAAG(shp)
    cls = {"part_family": "COLDPLATE_PLATE", "is_rotationally_symmetric": False}
    f_old = compute_canonical_frame(shp, aag, cls)
    f_v5 = compute_orthogonal_frame_v5(shp, aag, cls, base_frame=f_old)

    err_old = measure_frame_orthogonal_roll_error_deg(shp, aag, f_old, classification=cls)
    err_v5 = measure_frame_orthogonal_roll_error_deg(shp, aag, f_v5, classification=cls)
    assert err_old >= 8.0, f"Expected legacy frame to leave ~9 deg roll, got {err_old}"
    assert err_v5 <= 0.25, f"Expected V5 frame to eliminate 9 deg roll, got {err_v5}"
    assert f_v5["alignment_method_v5"] == "DOMINANT_DATUM_FACE_EDGES"
    # Asymmetric holes MUST point strictly +Y upright in cold-start!
    asym = f_v5.get("asymmetry_centroid_norm")
    assert asym is not None and asym[1] > 0.05

    # If reference explicitly requests opposite polarity (-Y), 180° check obeys reference!
    f_ref_neg = compute_orthogonal_frame_v5(
        shp, aag, cls, base_frame=f_old, view_alignment_plan={"ref_asym_dy": -0.25}
    )
    assert f_ref_neg["asymmetry_centroid_norm"][1] < -0.05


@pytest.mark.skipif(not _HEATPIPE_STP.exists(), reason="Real HEATPIPE STEP fixture absent")
def test_v5_frame_alignment_real_heatpipe_straight_leg_lock():
    shp = load_step(str(_HEATPIPE_STP))
    aag = BRepAAG(shp)
    ts = extract_tube_spine(aag)
    cls = {"part_family": "HEATPIPE_TUBE", "is_rotationally_symmetric": False}
    f_v5 = compute_orthogonal_frame_v5(shp, aag, cls, tube_spine=ts)

    assert f_v5["alignment_method_v5"] == "TUBE_SPINE_STRAIGHT_LEG"
    assert f_v5["orientation_kind"] == "HEATPIPE_ORTHO"
    roll_err = measure_frame_orthogonal_roll_error_deg(shp, aag, f_v5, classification=cls, tube_spine=ts)
    assert roll_err <= 0.5, f"HEATPIPE longest straight leg must lock to 0/90 deg, got {roll_err} deg"


@pytest.mark.skipif(not _PLATE_STP.exists(), reason="Real PLATE STEP fixture absent")
def test_v5_frame_alignment_real_plate_eliminates_roll():
    shp = load_step(str(_PLATE_STP))
    aag = BRepAAG(shp)
    cls = {"part_family": "COLDPLATE_PLATE", "is_rotationally_symmetric": False}
    f_old = compute_canonical_frame(shp, aag, cls)
    f_v5 = compute_orthogonal_frame_v5(shp, aag, cls, base_frame=f_old)

    err_old = measure_frame_orthogonal_roll_error_deg(shp, aag, f_old, classification=cls)
    err_v5 = measure_frame_orthogonal_roll_error_deg(shp, aag, f_v5, classification=cls)
    assert err_old >= 7.0
    assert err_v5 <= 0.25, f"PLATE roll should be eliminated to ~0 deg, got {err_v5}"


@pytest.mark.skipif(not _FIN_STP.exists(), reason="Real FIN STEP fixture absent")
def test_v5_frame_alignment_real_fin_keyhole_plane_and_upright_polarity():
    shp = load_step(str(_FIN_STP))
    aag = BRepAAG(shp)
    cls = {"part_family": "FIN_STACK", "is_rotationally_symmetric": False}
    f_v5 = compute_orthogonal_frame_v5(shp, aag, cls)

    # Normal ez must align with world Z (facing all 168 keyhole notches!)
    assert abs(f_v5["ez"][2]) >= 0.99
    err_v5 = measure_frame_orthogonal_roll_error_deg(shp, aag, f_v5, classification=cls)
    assert err_v5 <= 0.25
    # Asymmetric keyhole notches must point +Y upright (non-negative dy_asym)
    assert f_v5["asymmetry_centroid_norm"][1] >= 0.0


@pytest.mark.skipif(not _NB_MODULE_STP.exists(), reason="Real NB_MODULE STEP fixture absent")
def test_v5_frame_alignment_real_nb_module_datum_baseplate_and_all_solids():
    shp = load_step(str(_NB_MODULE_STP))
    aag = BRepAAG(shp)
    cls = {"part_family": "ASSEMBLY_MODULE", "is_rotationally_symmetric": False}
    f_v5 = compute_orthogonal_frame_v5(shp, aag, cls)

    # Aligns to copper baseplate 基準面 X (normal Z, edges at -7.48° -> 0.00° roll error!)
    assert abs(f_v5["ez"][2]) >= 0.99
    err_v5 = measure_frame_orthogonal_roll_error_deg(shp, aag, f_v5, classification=cls)
    assert err_v5 <= 0.25
    # All 9 solids in _full_assembly.stp are preserved cleanly
    solids = _extract_sorted_solids(shp)
    assert len(solids) == 9


# ---------------------------------------------------------------------------
# 2. Multi-Segment Stepped Offset Section & Polarity Lock Tests
# ---------------------------------------------------------------------------


def test_v5_stepped_section_polarity_lock_math_all_4_directions():
    for ori, vdir, exp_arrow in (
        ("HORIZONTAL", "+Y", (0.0, 1.0)),
        ("HORIZONTAL", "-Y", (0.0, -1.0)),
        ("VERTICAL", "-X", (-1.0, 0.0)),
        ("VERTICAL", "+X", (1.0, 0.0)),
    ):
        b = compute_locked_section_basis("front", ori, vdir)
        # Arrow direction on FRONT MUST equal projection of -sec_normal (zero contradiction possible!)
        arrow_from_norm = (
            sum(-b["sec_normal"][k] * b["p_right"][k] for k in range(3)),
            sum(-b["sec_normal"][k] * b["p_up"][k] for k in range(3)),
        )
        assert abs(b["arrow_dir_2d"][0] - exp_arrow[0]) < 1e-6
        assert abs(b["arrow_dir_2d"][1] - exp_arrow[1]) < 1e-6
        assert abs(arrow_from_norm[0] - b["arrow_dir_2d"][0]) < 1e-6
        assert abs(arrow_from_norm[1] - b["arrow_dir_2d"][1]) < 1e-6


def test_v5_stepped_section_synthetic_3_segment_and_detail_b_guard(tmp_path: Path):
    shp = _make_stepped_bore_block()
    aag = BRepAAG(shp)
    ana = build_v3_analysis(shp, aag=aag)
    spec = {
        "section_label": "F-F",
        "cut_axis": "HORIZONTAL",
        "view_direction": "-Y",
        "cut_planes_norm": [
            {"axis_pos_norm": 0.25, "span_norm": [0.0, 0.35]},
            {"axis_pos_norm": 0.72, "span_norm": [0.35, 0.68]},
            {"axis_pos_norm": 0.32, "span_norm": [0.68, 1.0]},
        ],
    }
    plan = normalize_stepped_section_spec(spec)
    assert plan is not None and plan["label"] == "F-F" and plan["letter"] == "F"
    assert plan["step_count"] == 3 and plan["is_stepped"] is True

    # Unauthorized DETAIL B guard returns False when gt_has_detail=False & no extreme micro-cluster
    assert should_allow_detail_b(gt_has_detail=False, grouped_sels={"section": []}) is False
    assert should_allow_detail_b(gt_has_detail=True, grouped_sels={"section": []}) is True

    # Full render with stepped section F-F + gt_has_detail=False
    lin_its = [it for it in ana["intents"] if it["dim_type"] == "LINEAR"][:2]
    sels = [{"intent_id": it["intent_id"], "view": "front"} for it in lin_its]
    res = render_v3_drawing(
        shp,
        aag,
        ana,
        sels,
        tmp_path / "stepped_syn",
        include_section=True,
        enabled_views=["front", "top", "section"],
        stepped_section_spec=spec,
        gt_has_detail=False,
    )
    assert res["stepped_section"] is not None
    assert res["stepped_section"]["section_label"] == "SECTION F-F"
    assert res["stepped_section"]["view_direction"] == "-Y"
    assert res["stepped_section"]["arrow_dir_2d"] == [0.0, -1.0]
    assert res["stepped_section"]["step_count"] == 3

    doc = ezdxf.readfile(res["files"]["dxf"])
    sheet = doc.layouts.get("V3_ENGINEERING_SHEET")
    sheet_texts = [e.dxf.text for e in sheet.query("TEXT")]
    assert any("SECTION F-F" in t for t in sheet_texts)
    assert not any("DETAIL B" in t for t in sheet_texts)
    # Multi-segment CUTLINE polyline has >= 5 segments (3 horizontal cuts + 2 vertical steps + arrows)
    cut_lines = [e for e in doc.modelspace().query("LINE") if str(e.dxf.layer).upper() == "CUTLINE"]
    assert len(cut_lines) >= 5
    # Passes ALL 14 audit gates!
    aud = res["audit"]
    assert aud["passed"] is True, f"Failed gates: {aud['gate_results']}"
    assert aud["gates_passed_count"] == 14


@pytest.mark.skipif(not _HOUSING_1FP3D_STP.exists(), reason="Real 1FP3D6000H STEP fixture absent")
def test_v5_stepped_section_real_1fp3d6000h_f_f_and_polarity_lock(tmp_path: Path):
    shp = load_step(str(_HOUSING_1FP3D_STP))
    aag = BRepAAG(shp)
    cls = {"part_family": "HOUSING_BLOWER", "is_rotationally_symmetric": False}
    f_v5 = compute_orthogonal_frame_v5(shp, aag, cls)
    vp = V3ViewProjector(canonical_frame=f_v5)
    # 4-segment stepped SECTION F-F specification matching 1FP3D6000H GT topology
    spec_ff = {
        "section_label": "F-F",
        "cut_axis": "HORIZONTAL",
        "view_direction": "+Y",
        "cut_planes_norm": [
            {"axis_pos_norm": 0.28, "span_norm": [0.0, 0.25]},
            {"axis_pos_norm": 0.56, "span_norm": [0.25, 0.52]},
            {"axis_pos_norm": 0.36, "span_norm": [0.52, 0.78]},
            {"axis_pos_norm": 0.62, "span_norm": [0.78, 1.0]},
        ],
    }
    sec = build_stepped_section_geometry(
        vp,
        shp,
        aag,
        spec_ff,
        canonical_frame=f_v5,
        extract_solids_fn=_extract_sorted_solids,
        is_solid_shaft_fn=_is_longitudinal_solid_shaft,
        chain_loops_fn=_chain_segments_to_loops,
        solid_layer_fn=_solid_layer_name,
    )
    assert sec is not None
    assert sec["section_label"] == "SECTION F-F"
    assert sec["section_letter"] == "F"
    assert sec["view_direction"] == "+Y"
    assert sec["arrow_dir_2d"] == (0.0, 1.0)
    assert len(sec["model_segments"]) == 4
    assert len(sec["visible"]) > 10
    assert len(sec["hatch_loops"]) >= 1


# ---------------------------------------------------------------------------
# 3. Strict ISO 3rd-Angle Cross Layout & View-Title Ownership Lock
# ---------------------------------------------------------------------------


def test_v5_strict_iso_3rd_angle_cross_layout_alignment_and_titles():
    view_names = ["front", "top", "bottom", "left", "right", "back"]
    sizes = [(75.0, 50.0), (75.0, 32.0), (75.0, 32.0), (32.0, 50.0), (32.0, 50.0), (75.0, 50.0)]
    res = layout_viewports_iso_cross_v5(
        sizes,
        view_names,
        notes_box=(10.0, 210.0, 88.0, 287.0),
        avoid_boxes=[(290.0, 248.0, 414.0, 293.0), (8.0, 6.0, 94.0, 48.0), (228.0, 6.0, 414.0, 52.0)],
    )
    assert res is not None
    strat, centers = res
    assert strat == "ISO_3RD_ANGLE_CROSS"
    cmap = dict(zip(view_names, centers))

    # Strict ISO 3rd-angle cross alignment invariants!
    assert cmap["top"][1] > cmap["front"][1]
    assert abs(cmap["top"][0] - cmap["front"][0]) < 1e-4
    assert cmap["bottom"][1] < cmap["front"][1]
    assert abs(cmap["bottom"][0] - cmap["front"][0]) < 1e-4
    assert cmap["left"][0] < cmap["front"][0]
    assert abs(cmap["left"][1] - cmap["front"][1]) < 1e-4
    assert cmap["right"][0] > cmap["front"][0]
    assert abs(cmap["right"][1] - cmap["front"][1]) < 1e-4
    assert cmap["back"][0] > cmap["right"][0]
    assert abs(cmap["back"][1] - cmap["front"][1]) < 1e-4

    # Locked view titles strictly centered beneath own view & zero neighbor invasion!
    vps = [
        {"view": v, "label": f"{v.upper()} VIEW", "paper_center": cmap[v], "paper_size": sz}
        for v, sz in zip(view_names, sizes)
    ]
    titles = compute_locked_view_title_positions(vps)
    assert len(titles) == len(vps)
    for t, vp in zip(titles, vps):
        assert t["insert"][1] < vp["paper_center"][1] - 0.5 * vp["paper_size"][1]


# ---------------------------------------------------------------------------
# 4. Anti-Collinear Dimension Line Stacker + Full 21-Note Multi-Column + Grounding
# ---------------------------------------------------------------------------


def test_v5_anti_collinear_track_stacker_and_callout_grounding_helpers():
    # Overlapping parallel horizontal dims MUST get distinct tracks (shortest innermost -> overall outermost)
    tracks = plan_non_collinear_tracks(
        [
            {"id": "overall", "u_min": 0.0, "u_max": 100.0},
            {"id": "left_seg", "u_min": 0.0, "u_max": 40.0},
            {"id": "mid_seg", "u_min": 30.0, "u_max": 70.0},
            {"id": "right_far", "u_min": 80.0, "u_max": 100.0},
        ],
        text_height=2.5,
    )
    assert tracks["overall"] > tracks["mid_seg"]
    assert tracks["left_seg"] != tracks["mid_seg"]

    # Caret syntax cleaning & view-title callout filtering
    assert "^" not in clean_engineering_text(r"平面度 +0.10^-0.25 {\H0.7x;\S+0.05^ -0.02;}")
    assert "+0.10/-0.25" in clean_engineering_text("平面度 +0.10^-0.25")
    assert is_non_callout_view_title("輔助視圖") is True
    assert is_non_callout_view_title("SECTION F-F") is True
    assert is_non_callout_view_title("使用埋入製程") is False

    # Callout physical grounding gate: snaps near edge, drops void anchor
    sil = {"segments": [((0.0, 0.0), (100.0, 0.0)), ((100.0, 0.0), (100.0, 50.0))]}
    assert ground_process_callout_v5((50.0, 1.5), sil, max_snap_radius_mm=6.0) == (50.0, 0.0)
    assert ground_process_callout_v5((50.0, 28.0), sil, max_snap_radius_mm=6.0) is None


def test_v5_full_21_notes_multicolumn_antistack_spec_table_and_precision(tmp_path: Path):
    shp = _make_stepped_bore_block()
    aag = BRepAAG(shp)
    ana = build_v3_analysis(shp, aag=aag)

    # 21 numbered engineering notes (proves ZERO [:6] or [:18] truncation!)
    notes_21 = [f"{i}. 工程規範測試備註項目編號 {i:02d} 公差 +0.10^-0.25 RoHS符合" for i in range(1, 22)]
    clean_n = prepare_full_notes_v5(notes_21, unmodeled_views=["輔助視圖 (展平前)"], max_notes=30)
    assert len(clean_n) == 22
    assert all("^" not in ln for ln in clean_n)
    nlay = layout_full_notes_v5(clean_n)
    assert nlay["rendered_note_count"] == 22

    # Pick multiple parallel horizontal linear dims on BOTTOM of FRONT to stress Anti-Collinear Stacker
    # plus a 3-decimal diameter fit (Ø18.000 +0.012/-0.000)
    lin_its = [it for it in ana["intents"] if it["dim_type"] == "LINEAR"][:3]
    diam_its = [it for it in ana["intents"] if it["dim_type"] == "DIAMETER"][:1]
    sels = []
    for it in lin_its:
        sels.append({"intent_id": it["intent_id"], "view": "front", "placement_side": "BOTTOM"})
    for it in diam_its:
        sels.append({
            "intent_id": it["intent_id"],
            "view": "front",
            "decimal_places": 3,
            "tolerance_config": {"mode": "CUSTOM_LIMITS", "upper_dev": 0.012, "lower_dev": 0.0},
        })

    spec_tbls = [
        {
            "title": "Performance Test Condition",
            "headers": ["Item", "Condition", "Spec"],
            "rows": [
                ["Thermal Power", "95W CPU", "Delta T <= 38C"],
                ["Ambient", "25C", "Pass"],
            ],
        }
    ]
    callouts = [
        {"text": "輔助視圖", "view_type": "front", "rel_tip": [0.5, 0.5]},  # MUST be dropped (view title!)
        {"text": "浮空標註測試", "view_type": "front", "rel_tip": [0.5, 0.5]},  # In center bore void -> grounded or dropped cleanly
        {"text": "基準端 +0.10^-0.25", "view_type": "front", "rel_tip": [0.02, 0.02]},  # Near real corner -> grounded & caret-free!
    ]

    res = render_v3_drawing(
        shp,
        aag,
        ana,
        sels,
        tmp_path / "full_v5_features",
        drawing_notes=notes_21,
        enabled_views=["front", "top", "right"],
        approved_process_callouts=callouts,
        spec_tables=spec_tbls,
        auxiliary_views=[{"label": "輔助視圖 (展平前)"}],
        gt_has_detail=False,
    )
    assert res["notes_rendered_count"] >= 21
    assert res["layout_strategy"] == "ISO_3RD_ANGLE_CROSS"

    doc = ezdxf.readfile(res["files"]["dxf"])
    sheet = doc.layouts.get("V3_ENGINEERING_SHEET")
    note_texts = [e.dxf.text for e in sheet.query("TEXT") if str(e.dxf.layer).upper() == "NOTES"]
    assert any("21." in t for t in note_texts), "21st note must NOT be truncated!"
    assert any("UNMODELED_IN_3D" in t for t in note_texts)
    assert not any("^" in t for t in note_texts)
    assert any("Performance Test Condition" in e.dxf.text for e in sheet.query("TEXT"))

    msp_callouts = [e.dxf.text for e in doc.modelspace().query("TEXT") if str(e.dxf.layer).upper() == "CALLOUT"]
    assert not any("輔助視圖" in t for t in msp_callouts)
    assert not any("^" in t for t in msp_callouts)

    # Full 14-Gate Audit PASS (including zero collinear overlaps & zero void leaders!)
    aud = res["audit"]
    assert aud["collinear_dim_overlap_count"] == 0
    assert aud["void_leader_count"] == 0
    assert aud["passed"] is True, f"Audit failed gates: {aud['gate_results']}"
    assert aud["gates_passed_count"] == 14


# ---------------------------------------------------------------------------
# 5. BLADE_ASSY-1AC085000H Zero-Regression & 14-Gate Audit Verification
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _BLADE_1AC_STP.exists(), reason="Real BLADE_ASSY-1AC085000H STEP fixture absent")
def test_v5_blade_assy_1ac085000h_zero_regression_all_14_gates(tmp_path: Path):
    shp = load_step(str(_BLADE_1AC_STP))
    aag = BRepAAG(shp)
    ana = build_v3_analysis(shp, aag=aag)
    f_old = ana["canonical_frame"]
    f_v5 = compute_orthogonal_frame_v5(shp, aag, ana["classification"], base_frame=f_old)

    # Priority 1: Rotational frame preserved bit-for-bit identically!
    assert f_v5["alignment_method_v5"] == "ROTATIONAL_PRESERVED"
    assert f_v5["ex"] == f_old["ex"]
    assert f_v5["ey"] == f_old["ey"]
    assert f_v5["ez"] == f_old["ez"]

    # Render clean multi-view + SECTION A-A and verify ALL 14 audit gates PASS!
    diams = [it for it in ana["intents"] if it["dim_type"] == "DIAMETER"][:3]
    lins = [it for it in ana["intents"] if it["dim_type"] == "LINEAR"][:2]
    sels = [{"intent_id": it["intent_id"]} for it in (diams + lins)]
    res = render_v3_drawing(
        shp,
        aag,
        ana,
        sels,
        tmp_path / "blade_1ac_14gate",
        part_name="BLADE_ASSY-1AC085000H",
        include_section=True,
        enabled_views=["front", "section"],
    )
    aud = res["audit"]
    assert aud["gates_total"] == 14
    assert aud["gates_passed_count"] == 14, f"BLADE_ASSY failed gates: {aud['gate_results']}"
    assert aud["passed"] is True


# ---------------------------------------------------------------------------
# 6. V5 Round-2 Convergence Sprint Tests (Keyhole, Plan Deroll, 7-View Scale,
#    Same-Side Stepped Arrows, Spec Tables, Notes Dedup, Title Block & Callouts)
# ---------------------------------------------------------------------------


def test_v5_r2_plan_deroll_and_horizontal_long_axis_rule():
    # A. Incoming view_alignment_plan carrying 9 deg PCA roll -> stripped to <= 0.25 deg!
    shp = _make_tilted_notched_plate(tilt_deg=9.0)
    aag = BRepAAG(shp)
    cls = {"part_family": "COLDPLATE_PLATE", "is_rotationally_symmetric": False}
    f_oblique = compute_canonical_frame(shp, aag, cls)
    assert measure_frame_orthogonal_roll_error_deg(shp, aag, f_oblique, classification=cls) >= 8.0

    f_derolled = align_plan_frame_to_v5_ortho(shp, aag, f_oblique, cls)
    assert measure_frame_orthogonal_roll_error_deg(shp, aag, f_derolled, classification=cls) <= 0.25
    assert f_derolled.get("alignment_method_v5") == "PLAN_DEROLLED_TO_V5_ORTHO"

    # B. Horizontal Long-Axis Rule (B3_BLOCK / tall plate aspect >= 1.15 -> longest axis horizontal X)
    tall_plate = BRepPrimAPI_MakeBox(gp_Pnt(-30.0, -64.0, 0.0), 60.0, 128.0, 8.0).Shape()
    aag_t = BRepAAG(tall_plate)
    f_t = compute_orthogonal_frame_v5(tall_plate, aag_t, {"part_family": "COLDPLATE_PLATE"})
    assert f_t["extents"][0] >= f_t["extents"][1] * 1.15, f"Expected horizontal long axis, got {f_t['extents']}"


@pytest.mark.skipif(not _FIN_STP.exists(), reason="Real FIN STEP fixture absent")
def test_v5_r2_fin_keyhole_upright_flips_upside_down_plan():
    shp = load_step(str(_FIN_STP))
    aag = BRepAAG(shp)
    kh = detect_keyhole_notch_direction(aag)
    assert kh is not None
    u_notch, _h_ax, n_pairs = kh
    assert n_pairs >= 4
    assert u_notch[1] > 0.99

    # Feed an intentionally upside-down view_alignment_plan (ey = -Y) -> MUST flip 180 deg around X!
    upside_down = {
        "ex": [1.0, 0.0, 0.0],
        "ey": [0.0, -1.0, 0.0],
        "ez": [0.0, 0.0, -1.0],
        "origin": list(aag.center),
    }
    fixed = enforce_keyhole_upright_v5(aag, upside_down)
    assert fixed["keyhole_upright_enforced"] is True
    assert fixed["ey"][1] > 0.99
    assert fixed["ez"][2] > 0.99


@pytest.mark.skipif(not _HEATPIPE_STP.exists(), reason="Real HEATPIPE STEP fixture absent")
def test_v5_r2_heatpipe_polarity_and_spec_table_texts_schema(tmp_path: Path):
    from drawing_v3_aag.engine.view_alignment import canonical_view_basis_dict

    shp = load_step(str(_HEATPIPE_STP))
    aag = BRepAAG(shp)
    ts = extract_tube_spine(aag)
    cls = {"part_family": "HEATPIPE_TUBE", "is_rotationally_symmetric": False}
    f_v5 = compute_orthogonal_frame_v5(shp, aag, cls, tube_spine=ts)
    assert measure_frame_orthogonal_roll_error_deg(shp, aag, f_v5, classification=cls, tube_spine=ts) <= 0.05

    # Verify flattened straight leg has 0.00 deg yaw in BOTTOM and sits on +Z right in LEFT!
    flat_seg = next(s for s in ts["segments"] if s.get("kind") == "FLATTENED_TUBE")
    round_seg = next(s for s in ts["segments"] if s.get("kind") == "ROUND_TUBE" and s["length"] > 80.0)
    b_bot = canonical_view_basis_dict(f_v5, "bottom")
    b_left = canonical_view_basis_dict(f_v5, "left")

    def _p2(pt, b):
        return (
            sum((pt[i] - f_v5["origin"][i]) * b["right"][i] for i in range(3)),
            sum((pt[i] - f_v5["origin"][i]) * b["up"][i] for i in range(3)),
        )

    f_b0, f_b1 = _p2(flat_seg["p_start"], b_bot), _p2(flat_seg["p_end"], b_bot)
    r_b0 = _p2(round_seg["p_start"], b_bot)
    assert abs(f_b1[1] - f_b0[1]) <= 0.05, f"Flattened leg must have 0 deg yaw in BOTTOM: {f_b0} -> {f_b1}"
    assert f_b0[1] > r_b0[1], "BOTTOM must bend downward from flattened end to round leg"

    f_l0 = _p2(flat_seg["p_start"], b_left)
    r_l0 = _p2(round_seg["p_start"], b_left)
    assert f_l0[0] > r_l0[0], "LEFT must place flattened end toward +Z right"

    # Verify V5-M1 DB "texts"-schema spec table renders cleanly without losing title or rows!
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    spec_db_style = [{
        "title": "Performance Test Condition",
        "texts": [
            "Performance Test Condition",
            "1", "Heater", "Power:Qin:35W",
            "2", "Cooling Length(Fan cooling)", "80.00mm",
            "3", "H/P working Temp(T2)", "57+/-3°C",
            "Test Criteria", "1. T1-T3", "=< 5°C",
        ],
    }]
    avoid = plan_and_draw_spec_tables_v5(msp, spec_db_style)
    assert avoid is not None
    rendered_txts = [e.dxf.text for e in msp.query("TEXT")]
    assert any("Performance Test Condition" in t for t in rendered_txts)
    assert any("Cooling Length(Fan cooling)" in t for t in rendered_txts)
    assert any("57±3" in t for t in rendered_txts)


def test_v5_r2_strict_detail_b_suppression_7view_scale_and_notes_dedup():
    # A. Strict DETAIL B suppression when gt_has_detail is False (even with >= 5 tiny dims!)
    tiny_cluster = {"section": [({"dim_type": "LINEAR", "nominal_value": 0.5}, {}) for _ in range(5)]}
    assert should_allow_detail_b(gt_has_detail=False, grouped_sels=tiny_cluster, paper_scale=0.5) is False

    # B. Duplicate notes numbering stripping ("1. 1.", "註: 2. 2)", "3 3.")
    raw = [
        "1. 1. 材質: AL 1050",
        "註: 2. 2) RoHS 2.0",
        "3. 3 表面處理: 陽極",
        "4) 4. 尺寸公差 +/-0.10",
    ]
    cleaned = prepare_full_notes_v5(raw)
    assert cleaned[0] == "材質: AL 1050"
    assert cleaned[1] == "RoHS 2.0"
    assert cleaned[2] == "表面處理: 陽極"
    assert cleaned[3] == "尺寸公差 ±0.10"

    # C. 7-view 1FP3D6000H-sized cross + 20-note block MUST fit at SCALE >= 1:2 (0.50), NEVER 1:20!
    vnames = ["front", "back", "top", "bottom", "section", "left", "right"]
    raw_sizes = [
        (202.0, 126.0), (194.0, 118.0), (182.0, 38.0),
        (182.0, 38.0), (186.0, 42.0), (41.0, 104.0), (41.0, 104.0),
    ]
    fixed_avoid = [
        (10.0, 10.0, 130.0, 48.0),
        (255.0, 10.0, 410.0, 52.0),
        (290.0, 267.0, 410.0, 287.0),
        (10.0, 135.0, 110.0, 287.0),
    ]
    fit_scale = 0.0
    for sc in (1.0, 0.8, 0.6667, 0.5, 0.4, 0.25):
        out = layout_viewports_iso_cross_v5(
            [(w * sc, h * sc) for w, h in raw_sizes],
            vnames,
            avoid_boxes=fixed_avoid,
            section_orientation="HORIZONTAL",
        )
        if out is not None:
            fit_scale = sc
            strat, ctrs = out
            assert strat == "ISO_3RD_ANGLE_CROSS"
            by_v = dict(zip(vnames, ctrs))
            # Shared X-center for TOP/FRONT/BOTTOM/SECTION & shared Y-center for LEFT/FRONT/RIGHT/BACK
            assert abs(by_v["top"][0] - by_v["front"][0]) < 1e-3
            assert abs(by_v["bottom"][0] - by_v["front"][0]) < 1e-3
            assert abs(by_v["section"][0] - by_v["front"][0]) < 1e-3
            assert abs(by_v["left"][1] - by_v["front"][1]) < 1e-3
            assert abs(by_v["right"][1] - by_v["front"][1]) < 1e-3
            assert abs(by_v["back"][1] - by_v["front"][1]) < 1e-3
            break
    assert fit_scale >= 0.5, f"7-view layout collapsed below 1:2! Got scale={fit_scale}"


def test_v5_r2_title_block_no_truncation_directional_arrow_and_datum_binding(tmp_path: Path):
    shp = _make_stepped_bore_block()
    aag = BRepAAG(shp)
    ana = build_v3_analysis(shp, aag=aag)
    ana["classification"]["part_family"] = "ASSEMBLY_MODULE"
    sels = [{"intent_id": it["intent_id"], "cpk_symbol": "(01)" if idx == 0 else None} for idx, it in enumerate(ana["intents"][:6])]
    callouts = [
        {"text": "重力方向", "view_type": "front", "rel_tip": [0.95, 0.5]},
        {"text": "基準軸A", "view_type": "front", "rel_tip": [0.5, 0.72]},
    ]
    res = render_v3_drawing(
        shp,
        aag,
        ana,
        sels,
        tmp_path / "r2_title_and_callouts",
        part_name="NB_MODULE_TEST",
        enabled_views=["front", "top", "right"],
        approved_process_callouts=callouts,
        gt_has_detail=False,
    )
    doc = ezdxf.readfile(res["files"]["dxf"])
    sheet = doc.layouts.get("V3_ENGINEERING_SHEET")
    sheet_texts = [e.dxf.text for e in sheet.query("TEXT")]
    assert any("ASSEMBLY_MODULE" in t for t in sheet_texts), f"ASSEMBLY_MODULE was truncated: {[t for t in sheet_texts if 'ASSEMBLY' in t]}"

    msp = doc.modelspace()
    callout_texts = [e.dxf.text for e in msp.query("TEXT") if str(e.dxf.layer).upper() == "CALLOUT"]
    assert any("重力方向" in t for t in callout_texts)
    assert any("基準軸A" in t for t in callout_texts)

    aud = res["audit"]
    assert aud["passed"] is True, f"Audit failed: {aud['gate_results']}"
    assert aud["gates_passed_count"] == 14
    assert aud["floating_cpk_count"] == 0
    assert aud["scale_collapse_detected"] is False


# ---------------------------------------------------------------------------
# 7. V5 Round-3 Surgical Convergence Tests (P0 #1 - P0 #6)
# ---------------------------------------------------------------------------


def test_v5_r3_unilateral_double_tolerance_guard_and_angular_1dec():
    from drawing_v3_aag.engine.iso_layout_v5 import resolve_dim_decimal_places
    from drawing_v3_aag.engine.v3_renderer import _apply_native_tolerance

    # P0 #2: Ø3 -0.006/-0.009 modeled at 2.994 in 3D CAD -> MUST display clean Ø3, NEVER Ø2.994!
    ovr: dict = {}
    txt_circ = _apply_native_tolerance(
        "%%c", -0.006, -0.009, ovr, 1.0,
        is_circular_diameter=True, decimal_places=0,
        gt_nominal=3.0, measured_nominal=2.994, gt_raw_text="Ø3 -0.006/-0.009",
    )
    assert "%%c3" in txt_circ and "<>" not in txt_circ and "-0.006" in txt_circ and "-0.009" in txt_circ

    # Linear/side-diameter unilateral band: 5.00 +0.02/0 modeled at 5.012 -> displays clean 5.00!
    ovr_l: dict = {}
    txt_lin = _apply_native_tolerance(
        "%%c", 0.02, 0.0, ovr_l, 1.0,
        is_circular_diameter=False, decimal_places=2,
        gt_nominal=5.0, measured_nominal=5.012, gt_raw_text="Ø5.00 +0.02/0",
    )
    assert "5.00" in txt_lin and "<>" not in txt_lin

    # Bilateral tolerance (±0.05) MUST keep live <> measured text!
    ovr_b: dict = {}
    txt_bilat = _apply_native_tolerance(
        "%%c", 0.05, -0.05, ovr_b, 1.0,
        is_circular_diameter=True, decimal_places=2,
        gt_nominal=8.0, measured_nominal=8.01, gt_raw_text="Ø8.00±0.05",
    )
    assert "<>" in txt_bilat

    # P0 #5: Fractional angular tolerance (±0.5°) or TUBE_BEND_ANGLE -> ALWAYS 1 decimal place!
    assert resolve_dim_decimal_places(
        {"decimal_places": 0}, {"measurement_role": "TUBE_BEND_ANGLE"}, upper_dev=0.5, lower_dev=-0.5, is_angular=True
    ) == 1


def test_v5_r3_3row_7view_quadrant_rescue_and_burr_horizontal_arrow_and_stacked_tol_zero_lti(tmp_path: Path):
    # P0 #1a: When 4-row 7-view cross overflows A3 height at 1:2, 3-row quadrant rescue places SECTION
    # under BACK (row 2) and STILL fits at SCALE 1:2 (0.50) in ISO_3RD_ANGLE_CROSS!
    vnames = ["front", "back", "top", "bottom", "section", "left", "right"]
    # Make top/bottom/section tall enough with dims that 4 stacked rows exceed 233 mm at scale 0.50,
    # whereas 3 rows (with section at (3, 2) under back!) fit cleanly!
    tall_7_sizes = [
        (190.0, 150.0),  # front (h=75 at 0.5)
        (190.0, 140.0),  # back  (h=70 at 0.5)
        (180.0, 110.0),  # top   (h=55 at 0.5)
        (180.0, 110.0),  # bottom(h=55 at 0.5)
        (180.0, 110.0),  # section(h=55 at 0.5) -> 4 rows = 75+55+55+55+24+5 = 269 > 233, 3 rows = 75+55+55+16+5 = 206 <= 233!
        (45.0, 120.0),   # left
        (45.0, 120.0),   # right
    ]
    out_3r = layout_viewports_iso_cross_v5(
        [(w * 0.5, h * 0.5) for w, h in tall_7_sizes],
        vnames,
        avoid_boxes=[(10.0, 10.0, 94.0, 48.0), (228.0, 10.0, 410.0, 52.0), (290.0, 267.0, 410.0, 287.0)],
        section_orientation="HORIZONTAL",
    )
    assert out_3r is not None, "3-row quadrant rescue must fit 7 views at 1:2!"
    assert out_3r[0] == "ISO_3RD_ANGLE_CROSS"

    # P0 #3 + P0 #6: Stacked tolerance diameter (2x Ø12.00 +0.1/0) -> lti == 0 AND
    # 毛邊方向 on thin RIGHT profile view -> horizontal arrow (|dx| > |dy|)!
    thin_plate = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 80.0, 50.0, 3.0).Shape()
    hole_a = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(20.0, 25.0, -1.0), gp_Dir(0, 0, 1)), 6.0, 5.0).Shape()
    thin_plate = BRepAlgoAPI_Cut(thin_plate, hole_a).Shape()
    aag_tp = BRepAAG(thin_plate)
    ana_tp = build_v3_analysis(thin_plate, aag=aag_tp)
    diam_its = [it for it in ana_tp["intents"] if it["dim_type"] == "DIAMETER"][:1]
    lin_its = [it for it in ana_tp["intents"] if it["dim_type"] == "LINEAR"][:2]
    sels_tp = [
        {"intent_id": diam_its[0]["intent_id"], "pattern_count": 2, "tolerance_config": {"mode": "BILATERAL", "upper_dev": 0.1, "lower_dev": 0.0}},
    ] + [{"intent_id": it["intent_id"]} for it in lin_its]
    callouts_tp = [
        {"text": "毛邊方向", "view_type": "right", "rel_pos": [0.8, 0.5]},
        {"text": "基準軸A", "view_type": "front", "rel_tip": [0.25, 0.5]},
    ]
    res_tp = render_v3_drawing(
        thin_plate, aag_tp, ana_tp, sels_tp, tmp_path / "r3_stacked_and_burr",
        enabled_views=["front", "right"],
        approved_process_callouts=callouts_tp,
        gt_has_detail=False,
    )
    aud_tp = res_tp["audit"]
    assert aud_tp["leader_text_intersection_count"] == 0, f"Expected lti=0, got {aud_tp.get('leader_text_hits')}"
    assert aud_tp["passed"] is True, f"Failed gates: {aud_tp['gate_results']}"

    # Verify 毛邊方向 DIRECTION_ARROW in RIGHT view is strictly horizontal (perpendicular to thin vertical wall!)
    doc_tp = ezdxf.readfile(res_tp["files"]["dxf"])
    dir_lines = []
    for ent in doc_tp.modelspace().query("LINE[layer=='CALLOUT']"):
        try:
            xd = ent.get_xdata("DRAWING_V3")
            if xd and any("DIRECTION_ARROW" in str(v) for _, v in xd):
                dir_lines.append((ent.dxf.start, ent.dxf.end))
        except Exception:
            pass
    assert len(dir_lines) == 1
    dx_b = abs(float(dir_lines[0][1].x) - float(dir_lines[0][0].x))
    dy_b = abs(float(dir_lines[0][1].y) - float(dir_lines[0][0].y))
    assert dx_b > 2.0 * dy_b, f"毛邊方向 on thin RIGHT view must be horizontal, got dx={dx_b}, dy={dy_b}"
