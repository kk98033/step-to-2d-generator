"""Phase H2 unit tests — Universal Geometry, High-Contrast Dark Theme, Auto-Offset Section,
Open-Chain Harmonic Intervals, Stacked Same-Sign Tolerances, DETAIL B Routing, and Strict Audit.

100% synthetic OpenCASCADE B-Rep & DXF fixtures (zero company data or hardcoded models).
"""

from __future__ import annotations

import math
from pathlib import Path

import ezdxf
from OCC.Core.BRep import BRep_Builder
from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCC.Core.TopoDS import TopoDS_Compound
from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

from drawing_v3_aag.engine.brep_aag import BRepAAG
from drawing_v3_aag.engine.intent_builder import build_v3_analysis
from drawing_v3_aag.engine.primitive_extractors import merge_logical_cylinders
from drawing_v3_aag.engine.quality_audit import audit_v3_dxf
from drawing_v3_aag.engine.radial_band_pattern_features import detect_radial_pattern_bands
from drawing_v3_aag.engine.v3_renderer import (
    V3ViewProjector,
    _DARK_THEME_PALETTE,
    _LIGHT_THEME_PALETTE,
    _apply_native_tolerance,
    _build_universal_section_view,
    _snap_linear_pair_to_silhouette,
    render_v3_drawing,
)


def _make_stepped_hub_with_wide_flange():
    """Synthetic bladed/flanged rotor proxy: wide outer ring (OD=100) + narrow inner stepped hub (OD=28, step=2.0)."""
    # Wide outer blade-disc envelope (OD=100, Z=0..18, inner bore cleared to R=20)
    outer_ring = BRepAlgoAPI_Cut(
        BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1)), 50.0, 18.0).Shape(),
        BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, -1), gp_Dir(0, 0, 1)), 18.0, 20.0).Shape(),
    ).Shape()
    # Narrow inner hub base (R=18, Z=0..14) + stepped inner hub boss (R=12, Z=14..16)
    hub_base = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1)), 18.0, 14.0).Shape()
    hub_step = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 14), gp_Dir(0, 0, 1)), 12.0, 2.0).Shape()
    fused = BRepAlgoAPI_Fuse(outer_ring, hub_base).Shape()
    fused = BRepAlgoAPI_Fuse(fused, hub_step).Shape()
    # Central bore (R=4, through)
    bore = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, -1), gp_Dir(0, 0, 1)), 4.0, 20.0).Shape()
    return BRepAlgoAPI_Cut(fused, bore).Shape()


def _make_three_solid_assembly():
    """Synthetic 3-solid concentric assembly:
      - solid_0 (largest): outer cylindrical housing (OD=80, ID=34, H=20) -> VISIBLE
      - solid_1 (medium): embedded metal cup (OD=32, ID=10, H=16)        -> VISIBLE_SOLID_1
      - solid_2 (slender bar): central steel shaft (OD=6, L=44)          -> VISIBLE_SOLID_2 (unhatched)
    """
    outer = BRepAlgoAPI_Cut(
        BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, -10), gp_Dir(0, 0, 1)), 40.0, 20.0).Shape(),
        BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, -11), gp_Dir(0, 0, 1)), 17.0, 22.0).Shape(),
    ).Shape()
    cup = BRepAlgoAPI_Cut(
        BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, -8), gp_Dir(0, 0, 1)), 16.0, 16.0).Shape(),
        BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, -9), gp_Dir(0, 0, 1)), 5.0, 18.0).Shape(),
    ).Shape()
    shaft = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, -22), gp_Dir(0, 0, 1)), 3.0, 44.0).Shape()

    comp = TopoDS_Compound()
    builder = BRep_Builder()
    builder.MakeCompound(comp)
    for sol in (outer, cup, shaft):
        builder.Add(comp, sol)
    return comp


def _make_hollow_cover_with_center_cutout():
    """Synthetic hollow cover (80x80x10) with an open central slot/air-inlet crossing y=0 completely,
    so the center plane y=0 slices 0 solid material while offset planes y=+-28 slice thick solid walls."""
    plate = BRepPrimAPI_MakeBox(gp_Pnt(-40.0, -40.0, 0.0), 80.0, 80.0, 10.0).Shape()
    # Open central channel along X (|y| <= 14) cutting cleanly through the center plane y=0
    channel = BRepPrimAPI_MakeBox(gp_Pnt(-42.0, -14.0, -1.0), 84.0, 28.0, 12.0).Shape()
    # Add two side connecting bridges far at x=+-39? No, leave y=0 completely air-gap (two symmetric walls at y in [-40,-14] & [14,40])
    # Wait: keep it a single connected solid by bridging at y=+-28 and cutting a huge through-hole + open front/back notch
    # Actually: a hollow cover with a huge central square cutout 76x54 leaving thin 2mm left/right rims at y=0
    # gives fill_ratio = (2 * 2 * 10) / (0.15 * 80 * 10) ... wait: 40/120 = 0.33.
    # For fill_ratio < 0.08: thin 0.4mm side walls or open front/back slot (channel through x=-42..42 at y=-14..14)
    # joined by a thin 0.3mm bridge at z=0..0.3? Or simply two symmetric cover halves (0 loops at y=0)!
    return BRepAlgoAPI_Cut(plate, channel).Shape()


def _make_synthetic_radial_view_from_angles(radii_and_angles, span: float = 100.0):
    """Build synthetic polar view dict matching detect_radial_pattern_bands input schema."""
    half = span * 0.5
    visible = [
        {"type": "circle", "center": (0.0, 0.0), "radius": half, "is_arc": False},
        {"type": "circle", "center": (0.0, 0.0), "radius": half * 0.35, "is_arc": False},
    ]
    for r_in, r_out, centers_deg, half_w_deg in radii_and_angles:
        for c_deg in centers_deg:
            for a_deg in (c_deg - half_w_deg, c_deg + half_w_deg):
                ra = math.radians(a_deg % 360.0)
                visible.append({
                    "type": "line",
                    "p1": (r_in * math.cos(ra), r_in * math.sin(ra)),
                    "p2": (r_out * math.cos(ra), r_out * math.sin(ra)),
                })
    return {
        "bbox": (-half, -half, half, half),
        "visible": visible,
        "hidden": [],
    }


def test_h2_1_local_feature_extension_lines_stay_on_inner_hub(tmp_path: Path):
    """LOCAL_FEATURE snapping stays on inner hub wall and NEVER shoots out to outer blade tips."""
    # 1. Direct unit verification of _snap_linear_pair_to_silhouette
    # Outer blade silhouette sits at x = -55..+55; inner hub core sits at x = -16..+16
    full_sil = {
        "points": [(-55.0, 2.0), (55.0, 2.0), (-55.0, 4.0), (55.0, 4.0), (-16.0, 2.0), (16.0, 2.0), (-16.0, 4.0), (16.0, 4.0)],
        "segments": [
            ((-55.0, 0.0), (-55.0, 18.0)),
            ((55.0, 0.0), (55.0, 18.0)),
            ((-16.0, 0.0), (-16.0, 16.0)),
            ((16.0, 0.0), (16.0, 16.0)),
        ],
        "circles": [],
    }
    core_sil = {
        "points": [(-16.0, 2.0), (16.0, 2.0), (-16.0, 4.0), (16.0, 4.0)],
        "segments": [
            ((-16.0, 0.0), (-16.0, 16.0)),
            ((16.0, 0.0), (16.0, 16.0)),
        ],
        "circles": [],
    }
    p1 = (0.0, 2.0)
    p2 = (0.0, 4.0)
    part_bbox = (-55.0, 0.0, 55.0, 18.0)

    # Without LOCAL_FEATURE (ENVELOPE), snaps out to outer blade tip x = -55
    e1, e2 = _snap_linear_pair_to_silhouette(p1, p2, "LEFT", full_sil, part_bbox)
    assert abs(e1[0] - (-55.0)) < 0.2 and abs(e2[0] - (-55.0)) < 0.2

    # With LOCAL_FEATURE + face span_2d + section_core_geom, stays strictly on inner hub wall x = -16!
    anchor_meta = {
        "anchor_scope": "LOCAL_FEATURE",
        "p1_span_2d": [-16.0, 2.0, 16.0, 2.0],
        "p2_span_2d": [-16.0, 4.0, 16.0, 4.0],
    }
    l1, l2 = _snap_linear_pair_to_silhouette(
        p1, p2, "LEFT", full_sil, part_bbox,
        anchor_meta=anchor_meta, section_core_geom=core_sil,
    )
    assert abs(l1[0] - (-16.0)) < 0.5, f"Expected inner hub snap at x=-16, got {l1}"
    assert abs(l2[0] - (-16.0)) < 0.5, f"Expected inner hub snap at x=-16, got {l2}"

    # Even without section_core_geom and with NO hub edge at y=3, fallback uses projected face edge (-16), NOT -55!
    blade_only_sil = {
        "points": [(-55.0, 2.0), (-55.0, 4.0)],
        "segments": [((-55.0, 0.0), (-55.0, 18.0))],
        "circles": [],
    }
    f1, f2 = _snap_linear_pair_to_silhouette(
        p1, p2, "LEFT", blade_only_sil, part_bbox,
        anchor_meta=anchor_meta, section_core_geom=None,
    )
    assert abs(f1[0] - (-16.0)) < 0.5 and abs(f2[0] - (-16.0)) < 0.5

    # 2. End-to-end B-Rep pipeline check: stepped hub + wide outer flange
    shape = _make_stepped_hub_with_wide_flange()
    aag = BRepAAG(shape)
    ana = build_v3_analysis(shape, aag=aag)
    local_intents = [
        it for it in ana["intents"]
        if it.get("dim_type") == "LINEAR" and it.get("anchor_scope") == "LOCAL_FEATURE"
    ]
    assert local_intents, "Expected at least one LOCAL_FEATURE linear intent on stepped hub"
    step_2 = [it for it in local_intents if abs(float(it["nominal_value"]) - 2.0) < 0.25]
    assert step_2, f"Expected 2.0mm inner hub step to carry LOCAL_FEATURE scope, got {[i['nominal_value'] for i in local_intents]}"
    sec_anc = (step_2[0].get("anchors_by_view") or {}).get("section")
    assert sec_anc is not None and sec_anc.get("anchor_scope") == "LOCAL_FEATURE"
    assert sec_anc.get("p1_span_2d") is not None and sec_anc.get("p2_span_2d") is not None

    sels = [{"intent_id": step_2[0]["intent_id"], "view": "section", "side": "LEFT"}]
    res = render_v3_drawing(
        shape, aag, ana, sels, tmp_path / "hub_step",
        include_section=True, enabled_views=["front", "section"],
    )
    assert res["audit"]["audit_error_count"] == 0
    sec_pb = res["view_part_bboxes"]["section"]
    sec_cx = 0.5 * (sec_pb[0] + sec_pb[2])
    sec_recs = [r for r in res["audit"]["dimension_records"] if r.get("view") == "section"]
    assert sec_recs and sec_recs[0].get("anchor_scope") == "LOCAL_FEATURE"
    sp1 = sec_recs[0].get("snapped_p1")
    assert sp1 is not None
    # Inner hub radius is <= 18mm, whereas outer rim is at 50mm from center!
    assert abs(sp1[0] - sec_cx) < 24.0, f"Hub step extension shot out to outer rim! sp1={sp1}, sec_cx={sec_cx}"


def test_h2_2_dark_theme_vivid_green_and_multisolid_coloring(tmp_path: Path):
    """AutoCAD green dimensions (ACI 3, #00f040), larger arrows (>=2.5), and multi-solid VISIBLE_SOLID_1/2 layers."""
    assert _DARK_THEME_PALETTE["DIM"] == "#00f040"
    assert _DARK_THEME_PALETTE["CALLOUT"] == "#00f040"
    assert _DARK_THEME_PALETTE["VISIBLE"] == "#ffffff"
    assert _DARK_THEME_PALETTE["VISIBLE_SOLID_1"] == "#00e5ff"
    assert _DARK_THEME_PALETTE["VISIBLE_SOLID_2"] == "#ff5c5c"
    assert _DARK_THEME_PALETTE["CENTER_PITCH"] == "#3b82f6"
    assert _LIGHT_THEME_PALETTE["DIM"] == "#047857"

    shape = _make_three_solid_assembly()
    aag = BRepAAG(shape)
    ana = build_v3_analysis(shape, aag=aag)
    # Pick outer diameter + inner cup diameter + shaft length
    sels = []
    for it in ana["intents"]:
        if it["dim_type"] in ("DIAMETER", "LINEAR") and len(sels) < 4:
            sels.append({"intent_id": it["intent_id"]})

    res = render_v3_drawing(
        shape, aag, ana, sels, tmp_path / "multisolid_dark",
        include_section=True, enabled_views=["front", "section"], render_theme="dark",
    )
    aud = res["audit"]
    assert aud["audit_error_count"] == 0
    assert aud["hatched_solid_shaft_count"] == 0
    assert aud["empty_section_views"] == 0

    doc = ezdxf.readfile(res["files"]["dxf"])
    msp = doc.modelspace()

    # Verify registered layers
    for lyr_name in ("VISIBLE", "VISIBLE_SOLID_1", "VISIBLE_SOLID_2", "VISIBLE_SOLID_3", "CENTER_PITCH"):
        assert lyr_name in doc.layers, f"Missing H2 layer {lyr_name}"

    # Verify multi-solid entities distributed across VISIBLE, VISIBLE_SOLID_1, VISIBLE_SOLID_2
    layers_used = {str(getattr(e.dxf, "layer", "") or "").upper() for e in msp}
    assert "VISIBLE" in layers_used
    assert "VISIBLE_SOLID_1" in layers_used, f"Expected VISIBLE_SOLID_1 in multi-solid DXF, got {layers_used}"
    assert "VISIBLE_SOLID_2" in layers_used, f"Expected VISIBLE_SOLID_2 in multi-solid DXF, got {layers_used}"

    # Verify vivid AutoCAD green (ACI 3) and larger solid arrowheads (dimasz >= 2.5 * inv_s) on DIMENSION entities
    dims = list(msp.query("DIMENSION"))
    assert dims
    inv_s = 1.0 / max(float(res["paper_scale"]), 0.05)
    for d in dims:
        ov = d.override()
        d_clrd = ov.get("dimclrd")
        d_clre = ov.get("dimclre")
        d_clrt = ov.get("dimclrt")
        d_asz = float(ov.get("dimasz") or 0.0)
        assert d_clrd == 3 and d_clre == 3 and d_clrt == 3, f"Expected ACI 3 green dims, got {d_clrd}/{d_clre}/{d_clrt}"
        assert d_asz >= 2.5 * inv_s - 0.05, f"Expected dimasz >= 2.5*inv_s ({2.5*inv_s:.2f}), got {d_asz:.2f}"
    assert Path(res["files"]["png_dark"]).is_file()


def test_h2_3_hollow_cover_auto_offset_section_sweep(tmp_path: Path):
    """Hollow cover whose center plane cuts empty air triggers auto-offset sweep -> non-empty hatch_loops."""
    shape = _make_hollow_cover_with_center_cutout()
    aag = BRepAAG(shape)
    ana = build_v3_analysis(shape, aag=aag)
    cyls = merge_logical_cylinders(aag)
    vp = V3ViewProjector(canonical_frame=ana["canonical_frame"])

    sec = _build_universal_section_view(
        vp, shape, aag, cyls,
        classification=ana["classification"],
        canonical_frame=ana["canonical_frame"],
        section_orientation="horizontal",
    )
    assert sec is not None
    assert len(sec["hatch_loops"]) >= 1, "Expected auto-offset section to slice solid cover walls!"
    assert abs(float(sec.get("cut_plane_offset_along_vnorm") or 0.0)) > 1.0, (
        f"Expected non-zero cut plane offset along vnorm, got {sec.get('cut_plane_offset_along_vnorm')}"
    )

    sels = [{"intent_id": it["intent_id"]} for it in ana["intents"][:3]]
    res = render_v3_drawing(
        shape, aag, ana, sels, tmp_path / "hollow_cover",
        include_section=True, enabled_views=["front", "section"],
    )
    aud = res["audit"]
    assert aud["audit_error_count"] == 0
    assert aud["empty_section_views"] == 0
    assert aud["section_hatch_count"] > 0


def test_h2_3_unlabeled_rotor_cross_section_promotion(tmp_path: Path):
    """Unlabeled multi-blade rotor plan (`section_inference == unlabeled_rotor_internal_dims`) promotes side view to SECTION A-A."""
    shape = _make_stepped_hub_with_wide_flange()
    aag = BRepAAG(shape)
    ana = build_v3_analysis(shape, aag=aag)
    sels = [{"intent_id": it["intent_id"]} for it in ana["intents"][:4]]
    plan = {
        "canonical_axes": {
            "ex": ana["canonical_frame"]["ex"],
            "ey": ana["canonical_frame"]["ey"],
            "ez": ana["canonical_frame"]["ez"],
            "origin": ana["canonical_frame"]["origin"],
        },
        "orientation_kind": "ROTATIONAL_DISK",
        "flip_front_back": False,
        "front_rot_deg": 0,
        "section_orientation": "horizontal",
        "section_flip_vertical": False,
        "section_inference": "unlabeled_rotor_internal_dims",
        "recommended_views": ["front", "bottom"],
    }
    res = render_v3_drawing(
        shape, aag, ana, sels, tmp_path / "rotor_promote",
        include_section=False, enabled_views=["front", "bottom"],
        view_alignment_plan=plan,
    )
    assert "section" in res["rendered_views"], f"Expected auto-promoted section, got {res['rendered_views']}"
    assert "bottom" not in res["rendered_views"]
    assert res["audit"]["empty_section_views"] == 0
    assert res["audit"]["section_hatch_count"] > 0


def test_h2_4_open_chain_harmonic_interval_counting():
    """An open harmonic chain of 6 ribs spanning 5 intervals reports count=5 (never 6!),
    while a closed 6-rib cycle reports count=6."""
    # 11 slots at 22.5° pitch (n_base=16 even, 0..225°) -> 2nd harmonic at 45° traces an OPEN 6-rib chain
    # [0, 45, 90, 135, 180, 225] spanning 225° = 5 intervals (NOT closed since 225 -> 0 is 135° != 45°!)
    angles_11 = [22.5 * k for k in range(11)]
    view_open = _make_synthetic_radial_view_from_angles([
        (20.0, 26.0, angles_11, 2.2),
    ])
    res_open = detect_radial_pattern_bands(view_open)
    assert res_open["resolved"]
    harmonics_open = res_open.get("harmonic_subpatterns") or []
    h45 = [h for h in harmonics_open if abs(float(h["angle"]) - 45.0) < 1.0]
    assert h45, f"Expected 45° harmonic subpattern, got {harmonics_open}"
    assert int(h45[0]["count"]) == 5, f"Open 6-rib chain must count 5 intervals, got {h45[0]}"
    assert h45[0]["is_omitted_slot"] is True

    # Closed 12-slot ring at 30° pitch -> closed 6-rib harmonic cycle at 60° reports 6 intervals
    angles_12 = [30.0 * k for k in range(12)]
    view_closed = _make_synthetic_radial_view_from_angles([
        (20.0, 26.0, angles_12, 2.5),
    ])
    res_closed = detect_radial_pattern_bands(view_closed)
    assert res_closed["resolved"]
    h60 = [h for h in (res_closed.get("harmonic_subpatterns") or []) if abs(float(h["angle"]) - 60.0) < 1.0]
    assert h60 and int(h60[0]["count"]) == 6
    assert h60[0]["is_omitted_slot"] is False


def test_h2_5_same_sign_stacked_tolerance_and_detail_b_micro_routing(tmp_path: Path):
    """Same-sign tolerances render stacked MTEXT (no raw '(+0.05/+0.02)') & DETAIL B routes micro-dims off parent."""
    ov1: dict = {}
    s_pos = _apply_native_tolerance("%%c", 0.05, 0.02, ov1, 1.0)
    assert "{\\H0.72x;\\S+0.05^ +0.02;}" in s_pos
    assert "(+0.05/+0.02)" not in s_pos

    ov2: dict = {}
    s_neg = _apply_native_tolerance("%%c", -0.006, -0.009, ov2, 1.0)
    assert "{\\H0.72x;\\S-0.006^ -0.009;}" in s_neg
    assert "(-0.006/-0.009)" not in s_neg

    # Verify ezdxf MTEXT plain_text does NOT caret-mangle `^+` into `i` or `^-` into `k`
    tmp_doc = ezdxf.new("R2010", setup=True)
    mt_p = tmp_doc.modelspace().add_mtext(s_pos.replace("<>", "10.00"))
    mt_n = tmp_doc.modelspace().add_mtext(s_neg.replace("<>", "4.00"))
    assert "+0.05" in mt_p.plain_text() and "+0.02" in mt_p.plain_text() and "i" not in mt_p.plain_text()
    assert "-0.006" in mt_n.plain_text() and "-0.009" in mt_n.plain_text() and "k" not in mt_n.plain_text()

    # Verify DETAIL B routing when >= 2 selections carry source_view_type == "detail"
    shape = _make_stepped_hub_with_wide_flange()
    aag = BRepAAG(shape)
    ana = build_v3_analysis(shape, aag=aag)
    micro_its = [
        it for it in ana["intents"]
        if it["dim_type"] in ("LINEAR", "RADIUS", "CHAMFER")
        and 0.3 <= float(it["nominal_value"]) <= 4.5
        and "section" in (it.get("anchors_by_view") or {})
    ]
    major_its = [
        it for it in ana["intents"]
        if it["dim_type"] == "DIAMETER" and float(it["nominal_value"]) >= 20.0
    ]
    assert len(micro_its) >= 2 and major_its
    sels = [
        {"intent_id": major_its[0]["intent_id"], "view": "front"},
        {
            "intent_id": micro_its[0]["intent_id"],
            "view": "section",
            "source_view_type": "detail",
            "tolerance_config": {"mode": "CUSTOM_LIMITS", "upper_dev": 0.05, "lower_dev": 0.02},
        },
        {
            "intent_id": micro_its[1]["intent_id"],
            "view": "section",
            "source_view_type": "detail",
        },
    ]
    res = render_v3_drawing(
        shape, aag, ana, sels, tmp_path / "detail_b_route",
        include_section=True, enabled_views=["front", "section"],
    )
    aud = res["audit"]
    assert aud["audit_error_count"] == 0
    assert len(aud["text_collision_pairs"]) == 0
    det_dims = [r for r in aud["dimension_records"] if r.get("view") == "detail_b"]
    assert len(det_dims) >= 2, f"Expected micro-dims routed onto DETAIL B, got {aud['dimension_records']}"
    assert any("\\S+0.05^ +0.02;" in str(r.get("text") or "") for r in det_dims)


def test_h2_6_strict_quality_audit_catches_all_entity_collisions_and_emits_snapshot(tmp_path: Path):
    """Strict quality_audit.py catches RADIUS/CALLOUT/CPK collisions, CPK on body, long leaders, empty section, & emits geometry_snapshot."""
    dxf_path = tmp_path / "synthetic_violations.dxf"
    doc = ezdxf.new("R2010", setup=True)
    doc.units = ezdxf.units.MM
    for lyr in ("VISIBLE", "VISIBLE_SOLID_1", "DIM", "CALLOUT", "CPK_SYMBOL", "CUTLINE", "SECTION_HATCH"):
        if lyr not in doc.layers:
            doc.layers.add(lyr)
    msp = doc.modelspace()

    # Visible geometry on front view (0..40, 0..40) including VISIBLE_SOLID_1
    msp.add_lwpolyline([(0, 0), (40, 0), (40, 40), (0, 40)], close=True, dxfattribs={"layer": "VISIBLE"})
    msp.add_circle((20, 20), 10.0, dxfattribs={"layer": "VISIBLE_SOLID_1"})

    # 1. RADIUS text colliding directly with CALLOUT text
    msp.add_text("R1.50", dxfattribs={"insert": (50.0, 20.0), "height": 2.5, "layer": "DIM"})
    msp.add_text("DEBURR EDGE", dxfattribs={"insert": (52.0, 20.2), "height": 2.5, "layer": "CALLOUT"})

    # 2. CPK_SYMBOL balloon overlapping part body (front bbox 0..40, 0..40)
    msp.add_circle((15.0, 15.0), 2.5, dxfattribs={"layer": "CPK_SYMBOL"})
    msp.add_text("A", dxfattribs={"insert": (14.2, 14.0), "height": 2.0, "layer": "CPK_SYMBOL"})

    # 3. Standalone diagonal leader (> 36.5mm) slicing right through a CALLOUT text
    msp.add_line((20.0, 20.0), (75.0, 21.5), dxfattribs={"layer": "CALLOUT"})

    # 4. Standalone horizontal DIM shoulder (> 19.0mm)
    msp.add_line((0.0, 50.0), (28.0, 50.0), dxfattribs={"layer": "DIM"})

    doc.saveas(str(dxf_path))

    # Include an empty "section" view bbox at (200, 0, 240, 40) with 0 hatch & 0 visible geometry
    aud = audit_v3_dxf(
        dxf_path,
        view_part_bboxes={"front": (0.0, 0.0, 40.0, 40.0), "section": (200.0, 0.0, 240.0, 40.0)},
        paper_scale=1.0,
    )
    assert aud["passed"] is False
    assert len(aud["text_collision_pairs"]) >= 1, "Must catch RADIUS vs CALLOUT text collision!"
    assert aud["cpk_on_body_count"] == 1, "Must catch CPK_SYMBOL on part body!"
    assert aud["leader_text_intersection_count"] >= 1, "Must catch leader slicing through CALLOUT/RADIUS text!"
    assert aud["empty_section_views"] == 1, "Must catch empty section view!"
    assert aud["max_shoulder_len_mm"] >= 27.9, f"Expected shoulder >= 28mm, got {aud['max_shoulder_len_mm']}"
    assert aud["max_leader_len_mm"] >= 50.0, f"Expected leader >= 50mm, got {aud['max_leader_len_mm']}"
    assert len(aud["long_leaders"]) >= 2

    snap = aud.get("geometry_snapshot")
    assert isinstance(snap, dict)
    for k in (
        "view_bboxes",
        "annotation_boxes",
        "leader_segments",
        "collision_pairs",
        "near_miss_pairs",
        "leader_hits",
        "long_leaders",
        "empty_sections",
    ):
        assert k in snap, f"Missing geometry_snapshot key: {k}"
    assert any(ab["kind"] == "RADIUS_CHAMFER" for ab in snap["annotation_boxes"])
    assert any(ab["kind"] == "CALLOUT" for ab in snap["annotation_boxes"])
    assert any(ab["kind"] == "CPK_SYMBOL" for ab in snap["annotation_boxes"])
    assert "viewport_clipped" in snap


def test_r2_1_recolor_dim_block_vivid_green_in_dark_svg(tmp_path: Path):
    """R2-1: _recolor_dim_block puts EVERY *D geometry block entity on layer DIM (color 3) so dark SVG has vivid green extension lines."""
    from ezdxf.addons.drawing import Frontend, config as ez_cfg, layout as ez_lay
    from ezdxf.addons.drawing.svg import SVGBackend

    from drawing_v3_aag.engine.v3_renderer import (
        _DARK_THEME_PALETTE,
        _ThemedRenderContext,
        _draw_angular_dimension,
        _draw_circular_diameter,
        _draw_linear_dimension_outside,
        _recolor_dim_block,
        _setup_v3_document,
    )

    doc = _setup_v3_document(1.0)
    msp = doc.modelspace()
    occ: list[tuple[float, float, float, float]] = []
    segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    pbox = (0.0, 0.0, 40.0, 40.0)

    d_lin = _draw_linear_dimension_outside(
        msp, (0.0, 0.0), (40.0, 0.0),
        part_bbox=pbox, side="TOP", prefix="", upper_dev=0.05, lower_dev=-0.05,
        paper_scale=1.0, occupied_text_boxes=occ, rail_index=0, metadata={"view": "front"},
        occupied_dim_segments=segs,
    )
    d_dia = _draw_circular_diameter(
        msp, (20.0, 20.0), 8.0,
        part_bbox=pbox, angle_deg=35.0, prefix="", upper_dev=None, lower_dev=None,
        paper_scale=1.0, occupied_text_boxes=occ, metadata={"view": "front"},
        occupied_dim_segments=segs,
    )
    d_ang = _draw_angular_dimension(
        msp, (20.0, 20.0), 10.0, 70.0, 24.0,
        paper_scale=1.0, occupied_text_boxes=occ, metadata={"view": "front"},
        part_bbox=pbox, occupied_dim_segments=segs,
    )

    for dim_ent in (d_lin, d_dia, d_ang):
        blk = dim_ent.get_geometry_block()
        assert blk is not None and len(list(blk)) > 0
        for e in blk:
            assert str(e.dxf.layer).upper() == "DIM", f"Expected layer DIM on *D block entity {e.dxftype()}, got {e.dxf.layer}"
            assert int(e.dxf.color) == 3, f"Expected ACI 3 green on *D block entity {e.dxftype()}, got {e.dxf.color}"

    # Verify direct call works on raw ezdxf DimStyleOverride too
    raw_d = msp.add_linear_dim(base=(20.0, -15.0), p1=(0.0, 0.0), p2=(40.0, 0.0), dxfattribs={"layer": "DIM"})
    raw_d.render()
    _recolor_dim_block(raw_d)
    for e in raw_d.dimension.get_geometry_block():
        assert str(e.dxf.layer).upper() == "DIM" and int(e.dxf.color) == 3

    # Verify dark SVG export renders ALL dimension lines in vivid green #00f040 (zero white #e2e8f0 dim lines!)
    backend = SVGBackend()
    cfg = ez_cfg.Configuration(background_policy=ez_cfg.BackgroundPolicy.CUSTOM, custom_bg_color="#0b0f14")
    Frontend(_ThemedRenderContext(doc, _DARK_THEME_PALETTE), backend, config=cfg).draw_layout(msp, finalize=True)
    svg_txt = backend.get_string(ez_lay.Page(0, 0))
    assert "#00f040" in svg_txt.lower()
    assert "#e2e8f0" not in svg_txt.lower()
    assert len(doc.audit().errors) == 0


def test_r2_2_viewport_clipped_audit_and_true_extents_fit(tmp_path: Path):
    """R2-2: quality_audit catches viewport-clipped & REVISIONS-overlapping text, and render_v3_drawing achieves 0 clipping."""
    # Part 1: Synthetic DXF with one clipped annotation & one overlapping REVISIONS table
    dxf_clip = tmp_path / "clipped_vp.dxf"
    doc = ezdxf.new("R2010", setup=True)
    doc.units = ezdxf.units.MM
    for lyr in ("VISIBLE", "DIM", "BORDER"):
        if lyr not in doc.layers:
            doc.layers.add(lyr)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (40, 0), (40, 40), (0, 40)], close=True, dxfattribs={"layer": "VISIBLE"})
    # Annotation far outside viewport (0..50 x 0..50)
    msp.add_text("R2.00", dxfattribs={"insert": (75.0, 20.0), "height": 2.5, "layer": "DIM"})
    # Annotation inside a viewport positioned directly over top-right REVISIONS (x=292..410, y=269..287)
    msp.add_text("R3.00", dxfattribs={"insert": (22.0, 35.0), "height": 2.5, "layer": "DIM"})

    sheet = doc.layouts.new("V3_ENGINEERING_SHEET")
    sheet.page_setup(size=(420.0, 297.0), margins=(0, 0, 0, 0))
    sheet.add_viewport(center=(340.0, 265.0), size=(60.0, 60.0), view_center_point=(20.0, 20.0), view_height=60.0)
    doc.saveas(str(dxf_clip))

    aud_clip = audit_v3_dxf(dxf_clip, view_part_bboxes={"front": (0.0, 0.0, 40.0, 40.0)}, paper_scale=1.0)
    assert aud_clip["passed"] is False
    assert aud_clip["viewport_clipped_count"] == 2
    assert any(item["clip_mm"] > 0.5 for item in aud_clip["viewport_clipped"])
    assert any(item["table_overlap"] == "REVISIONS" for item in aud_clip["viewport_clipped"])

    # Part 2: Real render_v3_drawing with dense dims + callouts must achieve viewport_clipped_count == 0
    shape = _make_stepped_hub_with_wide_flange()
    aag = BRepAAG(shape)
    ana = build_v3_analysis(shape, aag=aag)
    sels = [{"intent_id": it["intent_id"], "cpk_symbol": f"<0{i+1}>" if i < 2 else None} for i, it in enumerate(ana["intents"][:8])]
    res = render_v3_drawing(
        shape, aag, ana, sels, tmp_path / "true_ext_fit",
        include_section=True, enabled_views=["front", "section"],
        approved_process_callouts=[
            {"text": "DEBURR ALL SHARP EDGES", "view_type": "front", "rel_tip": [0.5, 0.5]},
            {"text": "SURFACE COATING BLACK", "view_type": "front", "rel_tip": [0.5, 0.5]},
        ],
    )
    aud_ok = res["audit"]
    assert aud_ok["viewport_clipped_count"] == 0, f"Unexpected clipped annotations: {aud_ok['viewport_clipped']}"


def test_r2_3_strictly_outside_body_inner_hub_diameters_and_callouts(tmp_path: Path):
    """R2-3: Inner-hub diameters & process callouts on a large Ø120mm circular rotor pull cleanly outside part_bbox."""
    from drawing_v3_aag.engine.v3_renderer import (
        _draw_approved_process_callouts,
        _draw_circular_diameter,
        _setup_v3_document,
    )

    # Large circular rotor envelope Ø120mm (R_outer = 60 mm > 34 mm!) at scale 1.0
    pbox = (0.0, 0.0, 120.0, 120.0)
    doc = _setup_v3_document(1.0)
    msp = doc.modelspace()
    msp.add_circle((60.0, 60.0), 60.0, dxfattribs={"layer": "VISIBLE"})
    for r_inner in (6.0, 10.0, 15.0):
        msp.add_circle((60.0, 60.0), r_inner, dxfattribs={"layer": "VISIBLE"})

    occ: list[tuple[float, float, float, float]] = []
    segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    ent_list = list(msp)

    for idx_r, (r_in, ang_in) in enumerate(((6.0, 35.0), (10.0, 145.0), (15.0, 225.0))):
        before = len(msp)
        _draw_circular_diameter(
            msp, (60.0, 60.0), r_in,
            part_bbox=pbox, angle_deg=ang_in, prefix="", upper_dev=0.05, lower_dev=-0.05,
            paper_scale=1.0, occupied_text_boxes=occ, metadata={"view": "front", "intent_id": f"D{idx_r}"},
            occupied_dim_segments=segs,
        )
        for ne in list(msp)[before:]:
            ent_list.append(ne)
            if ne.dxftype() == "LINE":
                segs.append(((float(ne.dxf.start.x), float(ne.dxf.start.y)), (float(ne.dxf.end.x), float(ne.dxf.end.y))))

    _draw_approved_process_callouts(
        msp,
        [
            {"text": "BALANCE GROOVE 0.5MM", "view_type": "front", "rel_tip": [0.5, 0.5]},
            {"text": "REFLECTIVE MARK DEPTH 0.5MM", "view_type": "front", "rel_tip": [0.5, 0.5]},
        ],
        ["front"],
        {"front": pbox},
        {"front": occ},
        {"front": segs},
        {"front": ent_list},
        paper_scale=1.0,
    )

    dxf_out = tmp_path / "inner_hub_outside.dxf"
    doc.saveas(str(dxf_out))
    aud = audit_v3_dxf(dxf_out, view_part_bboxes={"front": pbox}, paper_scale=1.0)
    assert aud["dimensions_inside_body_count"] == 0, f"Found in-body annotations: {aud['dimensions_inside_body']}"
    assert len(aud["text_collision_pairs"]) == 0, f"Found collisions: {aud['text_collision_pairs']}"
    assert len(aud["long_leaders"]) == 0, f"Unexpected long_leaders on dynamic outside-body exit: {aud['long_leaders']}"


def test_r2_4_hard_18mm_shoulder_cap_via_outward_rail_tiering(tmp_path: Path):
    """R2-4: Dense narrow stacked linear steps step OUTWARD across rail tiers instead of shooting >18mm shoulders or colliding."""
    from drawing_v3_aag.engine.v3_renderer import _draw_linear_dimension_outside, _setup_v3_document

    doc = _setup_v3_document(1.0)
    msp = doc.modelspace()
    pbox = (0.0, 0.0, 60.0, 20.0)
    msp.add_lwpolyline([(0, 0), (60, 0), (60, 20), (0, 20)], close=True, dxfattribs={"layer": "VISIBLE"})

    occ: list[tuple[float, float, float, float]] = []
    segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    # Six tightly clustered narrow steps at the exact same X band forcing outward rail tiering!
    step_spans = [
        ((2.0, 20.0), (4.0, 20.0)),
        ((4.0, 20.0), (6.5, 20.0)),
        ((6.5, 20.0), (9.0, 20.0)),
        ((9.0, 20.0), (11.5, 20.0)),
        ((11.5, 20.0), (14.0, 20.0)),
        ((2.0, 20.0), (14.0, 20.0)),
    ]
    fut_ext = {
        "TOP": [(c, abs(q[0] - p[0])) for p, q in step_spans for c in (p[0], q[0])],
        "BOTTOM": [(c, abs(q[0] - p[0])) for p, q in step_spans for c in (p[0], q[0])],
    }
    for i, (p1, p2) in enumerate(step_spans):
        before = len(msp)
        _draw_linear_dimension_outside(
            msp, p1, p2,
            part_bbox=pbox, side="TOP", prefix="", upper_dev=0.05, lower_dev=-0.05,
            paper_scale=1.0, occupied_text_boxes=occ, rail_index=i,
            metadata={"view": "front", "render_mode": "TRUE_LINEAR", "intent_id": f"S{i}"},
            occupied_dim_segments=segs,
            future_ext_coords=fut_ext,
        )
        for ne in list(msp)[before:]:
            if ne.dxftype() == "LINE":
                segs.append(((float(ne.dxf.start.x), float(ne.dxf.start.y)), (float(ne.dxf.end.x), float(ne.dxf.end.y))))
            elif ne.dxftype() == "DIMENSION":
                for ve in ne.virtual_entities():
                    if ve.dxftype() == "LINE":
                        segs.append(((float(ve.dxf.start.x), float(ve.dxf.start.y)), (float(ve.dxf.end.x), float(ve.dxf.end.y))))

    dxf_out = tmp_path / "dense_shoulders.dxf"
    doc.saveas(str(dxf_out))
    aud = audit_v3_dxf(dxf_out, view_part_bboxes={"front": pbox}, paper_scale=1.0)
    assert aud["max_shoulder_len_mm"] <= 18.5, f"Shoulder exceeded 18.5mm: {aud['max_shoulder_len_mm']}"
    assert len(aud["text_collision_pairs"]) == 0, f"Found text collisions: {aud['text_collision_pairs']}"
    assert aud["dimensions_inside_body_count"] == 0
    assert aud["floating_text_count"] == 0
    assert aud["passed"] is True
