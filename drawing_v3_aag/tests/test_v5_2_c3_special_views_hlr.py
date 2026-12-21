"""Synthetic OpenCASCADE unit tests for V5.2 Sprint C3:
- HLR G1 smooth tangent extraction (Rg1LineVCompound) on filleted embossed geometry
- Upright 3D ISO isometric view projection & collision-free A3 corner bay packing
- Oblique sub-body AUXILIARY VIEW projection & 0.00 mm foreshortening-free dimension extraction
- Cold-start asymmetric view detector (BACK + ISO)
- Counterbored through-hole vs true interior-capped blind-hole unification
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from OCC.Core.BRep import BRep_Builder
from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCC.Core.BRepFilletAPI import BRepFilletAPI_MakeFillet
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_Transform
from OCC.Core.TopAbs import TopAbs_EDGE
from OCC.Core.TopExp import TopExp_Explorer
from OCC.Core.TopoDS import TopoDS_Compound, topods
from OCC.Core.gp import gp_Ax1, gp_Ax2, gp_Dir, gp_Pnt, gp_Trsf

from drawing_v3_aag.engine.brep_aag import BRepAAG
from drawing_v3_aag.engine.datum_coordinate_extractor import extract_datum_coordinates
from drawing_v3_aag.engine.iso_layout_v5 import find_free_iso_bay
from drawing_v3_aag.engine.primitive_extractors import (
    extract_hole_patterns,
    merge_logical_cylinders,
)
from drawing_v3_aag.engine.special_views_v5 import (
    build_oblique_auxiliary_view,
    detect_cold_start_extra_views,
    detect_oblique_subbodies_for_frame,
    extract_oblique_auxiliary_intents_fast,
    project_isometric_view,
    rotate_section_view_90,
)
from drawing_v3_aag.engine.v3_renderer import V3ViewProjector
from drawing_v3_aag.engine.view_alignment import DEFAULT_CANONICAL_FRAME


def _make_filleted_embossed_plate():
    """Create a synthetic stamped vapor-chamber-like plate with a smooth filleted embossed dome."""
    base = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 100.0, 70.0, 2.0).Shape()
    dome = BRepPrimAPI_MakeBox(gp_Pnt(20.0, 15.0, 2.0), 60.0, 40.0, 3.5).Shape()
    fused = BRepAlgoAPI_Fuse(base, dome).Shape()
    mk = BRepFilletAPI_MakeFillet(fused)
    exp = TopExp_Explorer(fused, TopAbs_EDGE)
    while exp.More():
        e = topods.Edge(exp.Current())
        exp.Next()
        try:
            mk.Add(1.2, e)
        except Exception:
            pass
    mk.Build()
    return mk.Shape() if mk.IsDone() else fused


def _make_oblique_assembly():
    """Create a synthetic 2-solid assembly: flat baseplate (Z=0..3, with 2 locating holes) +
    12° tilted fin block (Z=3..83) with a facing mounting hole perpendicular to its front face at Z=68."""
    bp = BRepPrimAPI_MakeBox(gp_Pnt(-40.0, -30.0, 0.0), 80.0, 60.0, 3.0).Shape()
    for hx, hy in ((-30.0, -20.0), (-30.0, 20.0)):
        h_bp = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hx, hy, 0.0), gp_Dir(0.0, 0.0, 1.0)), 2.0, 3.0).Shape()
        bp = BRepAlgoAPI_Cut(bp, h_bp).Shape()
    raw_block = BRepPrimAPI_MakeBox(gp_Pnt(20.0, -25.0, 3.0), 50.0, 36.0, 80.0).Shape()
    # Punch a horizontal mounting hole straight through the block along its local Y (normal to front face)
    hole = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(45.0, -30.0, 68.0), gp_Dir(0.0, 1.0, 0.0)), 3.0, 60.0
    ).Shape()
    raw_block = BRepAlgoAPI_Cut(raw_block, hole).Shape()

    tr = gp_Trsf()
    tr.SetRotation(gp_Ax1(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), math.radians(12.0))
    tilted_block = BRepBuilderAPI_Transform(raw_block, tr, True).Shape()

    comp = TopoDS_Compound()
    builder = BRep_Builder()
    builder.MakeCompound(comp)
    builder.Add(comp, bp)
    builder.Add(comp, tilted_block)
    return comp


def test_hlr_smooth_tangent_recovers_filleted_dome_contours():
    sh = _make_filleted_embossed_plate()
    vp = V3ViewProjector(canonical_frame=DEFAULT_CANONICAL_FRAME)
    v_sharp = vp.project_all_views(sh, ["front"], include_smooth_tangents=False)["front"]
    v_smooth = vp.project_all_views(sh, ["front"], include_smooth_tangents=True)["front"]
    assert len(v_smooth["visible"]) > len(v_sharp["visible"])


def test_project_isometric_view_and_free_corner_bay():
    sh = _make_filleted_embossed_plate()
    vp = V3ViewProjector(canonical_frame=DEFAULT_CANONICAL_FRAME)
    iso = project_isometric_view(vp, sh, DEFAULT_CANONICAL_FRAME, include_smooth_tangents=True)
    assert iso["is_iso"] is True
    assert len(iso["visible"]) >= 8
    assert len(iso["hidden"]) == 0

    existing_vps = [
        {"view": "front", "paper_center": (190.0, 155.0), "paper_size": (90.0, 65.0)},
        {"view": "top", "paper_center": (190.0, 235.0), "paper_size": (90.0, 35.0)},
        {"view": "right", "paper_center": (260.0, 155.0), "paper_size": (35.0, 65.0)},
    ]
    avoid = [
        (290.0, 248.0, 414.0, 293.0),
        (8.0, 6.0, 94.0, 48.0),
        (228.0, 6.0, 414.0, 52.0),
    ]
    bay = find_free_iso_bay(iso["size"], existing_vps, main_scale=1.0, avoid_boxes=avoid)
    assert bay is not None
    (cx, cy), (pw, ph), s_iso = bay
    assert s_iso <= 1.0 + 1e-6
    assert pw >= 20.0 and ph >= 12.0


def test_oblique_auxiliary_view_extracts_true_length_dimensions():
    sh = _make_oblique_assembly()
    aag = BRepAAG(sh)
    cyls = merge_logical_cylinders(aag)
    pats = extract_hole_patterns(cyls, aag=aag)
    dc = extract_datum_coordinates(aag, cyls, pats, canonical_frame=DEFAULT_CANONICAL_FRAME)
    obs = dc.get("oblique_subbodies") or []
    assert len(obs) >= 1, "Expected 12° tilted sub-body to be detected"

    fast_its = extract_oblique_auxiliary_intents_fast(
        aag, DEFAULT_CANONICAL_FRAME, obs, cylinders=cyls
    )
    noms = [round(float(it["nominal_value"]), 1) for it in fast_its]
    # Datum-X at Z=3 -> block top at Z=83 gives 80.0 mm; hole center at Z=68 gives 65.0 mm!
    assert any(abs(v - 80.0) <= 0.5 for v in noms), f"Expected 80.0 in {noms}"
    assert any(abs(v - 65.0) <= 0.5 for v in noms), f"Expected 65.0 in {noms}"

    vp = V3ViewProjector(canonical_frame=DEFAULT_CANONICAL_FRAME)
    built = build_oblique_auxiliary_view(
        vp, sh, aag, DEFAULT_CANONICAL_FRAME, obs, cylinders=cyls
    )
    assert built is not None
    vd, aux_its = built
    assert vd["is_auxiliary"] is True
    assert len(vd["visible"]) >= 6
    assert len(aux_its) >= 2


def test_cold_start_extra_views_detects_back_asymmetry_and_iso():
    sh = _make_filleted_embossed_plate()
    aag = BRepAAG(sh)
    cyls = merge_logical_cylinders(aag)
    extras = detect_cold_start_extra_views(aag, cyls, DEFAULT_CANONICAL_FRAME, is_rot_sym=False)
    assert "back" in extras
    assert "iso" in extras

    # Plain symmetric rectangular cube (6 faces) -> no unnecessary BACK view
    box = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 0), 50.0, 40.0, 10.0).Shape()
    aag_b = BRepAAG(box)
    extras_b = detect_cold_start_extra_views(aag_b, [], DEFAULT_CANONICAL_FRAME, is_rot_sym=False)
    assert "back" not in extras_b


def test_counterbored_through_holes_on_deep_frame_stay_unified():
    """A deep frame (14mm tall wall + 4mm mounting flange) with 4 identical counterbored through-holes
    must unify all 4 pilot bores as THROUGH (never split by local flange thickness vs total wall span)."""
    flange = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 100.0, 80.0, 4.0).Shape()
    wall = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 4.0), 100.0, 8.0, 10.0).Shape()
    body = BRepAlgoAPI_Fuse(flange, wall).Shape()

    # Cut 4 counterbored through-holes (Ø5.0 depth 3.2 + Ø2.3 through remaining 0.8)
    for hx, hy in ((15.0, 20.0), (85.0, 20.0), (15.0, 65.0), (85.0, 65.0)):
        cb = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hx, hy, 0.0), gp_Dir(0, 0, 1)), 2.5, 3.2).Shape()
        pilot = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hx, hy, 0.0), gp_Dir(0, 0, 1)), 1.15, 4.0).Shape()
        body = BRepAlgoAPI_Cut(body, cb).Shape()
        body = BRepAlgoAPI_Cut(body, pilot).Shape()

    # Also add 2 true blind holes (Ø2.0 depth 2.0 with closed interior bottom cap)
    for bx, by in ((40.0, 45.0), (60.0, 45.0)):
        bh = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(bx, by, 2.0), gp_Dir(0, 0, 1)), 1.0, 2.0).Shape()
        body = BRepAlgoAPI_Cut(body, bh).Shape()

    aag = BRepAAG(body)
    cyls = merge_logical_cylinders(aag)
    pats = extract_hole_patterns(cyls, aag=aag)
    pilot_pats = [p for p in pats if abs(p["hole_diameter"] - 2.3) <= 0.15]
    blind_pats = [p for p in pats if abs(p["hole_diameter"] - 2.0) <= 0.15]
    assert len(pilot_pats) == 1 and pilot_pats[0]["count"] == 4 and pilot_pats[0]["hole_depth_type"] == "THROUGH"
    assert len(blind_pats) == 1 and blind_pats[0]["count"] == 2 and blind_pats[0]["hole_depth_type"] == "BLIND"


def test_oblique_subbody_detection_is_so3_invariant_and_rotate_section_90():
    sh = _make_oblique_assembly()
    aag = BRepAAG(sh)
    # Pitched SO(3) frame where ey = [0, 0, 1] is the vertical stacking axis (not ez!)
    pitched_frame = {
        "ex": [1.0, 0.0, 0.0],
        "ey": [0.0, 0.0, 1.0],
        "ez": [0.0, -1.0, 0.0],
        "origin": [0.0, 0.0, 0.0],
    }
    obs = detect_oblique_subbodies_for_frame(aag, pitched_frame)
    assert len(obs) >= 1 and 10.0 <= float(obs[0]["tilt_angle_deg"]) <= 14.0

    # Verify instant 90° section rotation swaps W and H cleanly and preserves hatch loops
    sec_v = {
        "visible": [{"type": "line", "p1": (0.0, 0.0), "p2": (10.0, 50.0)}],
        "hatch_loops": [[(0.0, 0.0), (10.0, 0.0), (10.0, 50.0), (0.0, 50.0)]],
        "hatch_groups": [{"loops": [[(0.0, 0.0), (10.0, 0.0), (10.0, 50.0)]], "angle_deg": 45.0}],
        "bbox": (0.0, 0.0, 10.0, 50.0),
        "size": (10.0, 50.0),
    }
    rot = rotate_section_view_90(sec_v, (0.0, 0.0, 50.0, 10.0))
    assert rot is not None
    assert abs(rot["size"][0] - 50.0) <= 0.1 and abs(rot["size"][1] - 10.0) <= 0.1
    assert len(rot["hatch_loops"]) == 1 and len(rot["hatch_groups"]) == 1

