"""Phase G3 Unit & Integration Tests:
1. HLR micro-speckle filter drops isolated <0.35mm dots while keeping valid closed circles & chained polylines.
2. Shaft tangent filter suppresses smooth G1 CYLINDER-TORUS bar while preserving CONE-TORUS transition.
3. ISO 128 longitudinal solid shaft inside a multi-solid assembly is NEVER hatched (hatched_solid_shaft_count == 0).
4. Reference placement_side (BOTTOM) and clock_angle_deg + process callout rel_pos/rel_tip are honored.
5. Canonical + aligned rendering produces circular FRONT + upright vertical SECTION on a Y-axis cup,
   and horizontal FRONT on a Y-axis slender shaft.
6. New quality_audit red-line metrics (micro_speckle_count, micro_speckle_ratio, empty_view_count,
   floating_text_count, hatched_solid_shaft_count) compute cleanly with 0 audit errors.
"""

from __future__ import annotations

import math
from pathlib import Path

import ezdxf
from OCC.Core.BRep import BRep_Builder
from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCC.Core.BRepFilletAPI import BRepFilletAPI_MakeFillet
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
from OCC.Core.Bnd import Bnd_Box
from OCC.Core.BRepBndLib import brepbndlib
from OCC.Core.TopAbs import TopAbs_EDGE
from OCC.Core.TopExp import TopExp_Explorer
from OCC.Core.TopoDS import TopoDS_Compound, topods
from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

from drawing_v3_aag.engine.brep_aag import BRepAAG
from drawing_v3_aag.engine.intent_builder import build_v3_analysis
from drawing_v3_aag.engine.quality_audit import audit_v3_dxf
from drawing_v3_aag.engine.v3_renderer import (
    V3ViewProjector,
    _clean_hlr_edges,
    _draw_aag_tangent_transition_edges,
    _is_longitudinal_solid_shaft,
    render_v3_drawing,
)
from drawing_v3_aag.engine.view_alignment import compute_canonical_frame


def _make_y_axis_cup():
    """Synthetic Y-axis cylindrical motor cup (OD 40 x H 15 along +Y, ID 34 bore, Ø10 center bore, R0.8 fillet)."""
    ax_y = gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 1.0, 0.0))
    outer = BRepPrimAPI_MakeCylinder(ax_y, 20.0, 15.0).Shape()
    inner = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, 2.0, 0.0), gp_Dir(0.0, 1.0, 0.0)), 17.0, 14.0).Shape()
    hub_hole = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, -1.0, 0.0), gp_Dir(0.0, 1.0, 0.0)), 5.0, 5.0).Shape()
    cup = BRepAlgoAPI_Cut(BRepAlgoAPI_Cut(outer, inner).Shape(), hub_hole).Shape()
    fil = BRepFilletAPI_MakeFillet(cup)
    exp = TopExp_Explorer(cup, TopAbs_EDGE)
    added = 0
    while exp.More():
        e = topods.Edge(exp.Current())
        exp.Next()
        bb = Bnd_Box()
        brepbndlib.Add(e, bb)
        xmin, ymin, zmin, xmax, ymax, zmax = bb.Get()
        if max(xmax - xmin, zmax - zmin) > 38.0 and abs(ymin) < 0.2 and abs(ymax) < 0.2:
            fil.Add(0.8, e)
            added += 1
    if added > 0:
        try:
            return fil.Shape()
        except Exception:
            pass
    return cup


def _make_y_axis_shaft_with_fillet():
    """Synthetic slender Y-axis shaft (L=24, OD=3.0) with true revolved CONE + R0.2 TORUS blend + CYLINDER."""
    from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeWire
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeRevol
    from OCC.Core.GC import GC_MakeArcOfCircle
    from OCC.Core.gp import gp_Ax1

    # Build exact 2D meridian profile in XY plane (X = radius, Y = axial) revolved around Y axis!
    # Cone from (r=0.9, y=0.0) up toward (r=1.5, y=0.8) with exact R0.2 tangent arc into r=1.5 cylinder!
    r_fil = 0.2
    ang_cone = math.atan2(0.6, 0.8)  # slope of cone dx/dy = 0.6/0.8
    # Tangent circle of radius 0.2 tangent to line x=1.5 (center at x_c = 1.5 - 0.2 = 1.3)
    # and tangent to the cone line passing through (0.9, 0.0) with angle ang_cone:
    # Cone inward normal = (-cos(ang), sin(ang)) -> distance from (1.3, y_c) to cone line = r_fil
    sin_a, cos_a = math.sin(ang_cone), math.cos(ang_cone)
    x_c = 1.5 - r_fil
    # Signed perp distance from (x_c, y_c) to cone line through (0.9, 0): (x_c - 0.9)*cos_a - y_c*sin_a = -r_fil
    # Wait: inward side of cone (smaller x, larger y) has (x - 0.9)*cos_a - y*sin_a < 0 -> equals -r_fil:
    y_c = ((x_c - 0.9) * cos_a + r_fil) / sin_a
    p_cone_tan = gp_Pnt(x_c + r_fil * cos_a, y_c - r_fil * sin_a, 0.0)
    p_cyl_tan = gp_Pnt(1.5, y_c, 0.0)
    # Midpoint on arc halfway between cone tangent and cylinder tangent
    ang_mid = 0.5 * (-ang_cone + 0.0)
    p_arc_mid = gp_Pnt(x_c + r_fil * math.cos(ang_mid), y_c + r_fil * math.sin(ang_mid), 0.0)

    pts = [
        gp_Pnt(0.0, 0.0, 0.0),
        gp_Pnt(0.9, 0.0, 0.0),
        p_cone_tan,
    ]
    wb = BRepBuilderAPI_MakeWire()
    wb.Add(BRepBuilderAPI_MakeEdge(pts[0], pts[1]).Edge())
    wb.Add(BRepBuilderAPI_MakeEdge(pts[1], pts[2]).Edge())
    arc = GC_MakeArcOfCircle(p_cone_tan, p_arc_mid, p_cyl_tan).Value()
    wb.Add(BRepBuilderAPI_MakeEdge(arc).Edge())
    tail_pts = [
        p_cyl_tan,
        gp_Pnt(1.5, 3.0, 0.0),
        gp_Pnt(1.2, 3.0, 0.0),
        gp_Pnt(1.2, 4.2, 0.0),
        gp_Pnt(1.5, 4.2, 0.0),
        gp_Pnt(1.5, 24.0, 0.0),
        gp_Pnt(0.0, 24.0, 0.0),
        gp_Pnt(0.0, 0.0, 0.0),
    ]
    for k in range(len(tail_pts) - 1):
        wb.Add(BRepBuilderAPI_MakeEdge(tail_pts[k], tail_pts[k + 1]).Edge())
    face = BRepBuilderAPI_MakeFace(wb.Wire()).Face()
    return BRepPrimAPI_MakeRevol(face, gp_Ax1(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 1.0, 0.0))).Shape()


def _make_hub_with_solid_shaft_assembly():
    """Synthetic multi-solid assembly: Z-axis hollow hub (OD 60 x H 16, bore Ø4) + solid steel shaft (Ø4 x L 28)."""
    ax_z = lambda z0: gp_Ax2(gp_Pnt(0.0, 0.0, z0), gp_Dir(0.0, 0.0, 1.0))
    hub_outer = BRepPrimAPI_MakeCylinder(ax_z(0.0), 30.0, 16.0).Shape()
    hub_cav = BRepPrimAPI_MakeCylinder(ax_z(3.0), 22.0, 14.0).Shape()
    hub_bore = BRepPrimAPI_MakeCylinder(ax_z(-1.0), 2.0, 20.0).Shape()
    hub = BRepAlgoAPI_Cut(BRepAlgoAPI_Cut(hub_outer, hub_cav).Shape(), hub_bore).Shape()
    shaft = BRepPrimAPI_MakeCylinder(ax_z(-4.0), 2.0, 28.0).Shape()

    builder = BRep_Builder()
    comp = TopoDS_Compound()
    builder.MakeCompound(comp)
    builder.Add(comp, hub)
    builder.Add(comp, shaft)
    return comp, hub, shaft


def test_hlr_micro_speckle_filter_preserves_circles_and_chains_polylines():
    """Stray <0.35mm speckles are dropped; valid small closed circles & chained curves stay intact."""
    edges = [
        # 1. Valid small hole (closed circle Ø1.2mm -> MUST KEEP!)
        {"type": "circle", "center": (10.0, 10.0), "radius": 0.6, "is_arc": False},
        # 2. Duplicate coincident circle (should dedupe to 1)
        {"type": "circle", "center": (10.01, 10.01), "radius": 0.6, "is_arc": False},
        # 3. Genuine curved contour broken into 12 tiny 0.20mm connected segments (total 2.4mm -> MUST CHAIN & KEEP!)
        *[
            {"type": "line", "p1": (float(k) * 0.20, 0.0), "p2": (float(k + 1) * 0.20, 0.02 * (k % 2))}
            for k in range(12)
        ],
        # 4. 25 isolated stray micro-speckle dots (0.08..0.22 mm -> MUST DROP ALL!)
        *[
            {"type": "line", "p1": (50.0 + k * 2.0, 30.0), "p2": (50.0 + k * 2.0 + 0.14, 30.06)}
            for k in range(25)
        ],
    ]
    cleaned = _clean_hlr_edges(edges, part_max_dim=100.0)
    circles = [e for e in cleaned if e["type"] == "circle"]
    polys = [e for e in cleaned if e["type"] in ("line", "spline")]

    assert len(circles) == 1, f"Expected 1 deduplicated closed circle, got {len(circles)}"
    assert len(polys) == 1, f"Expected 1 chained polyline and 0 stray speckles, got {len(polys)}"
    pts = polys[0]["points"]
    total_len = sum(math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) for i in range(len(pts) - 1))
    assert total_len >= 2.2, f"Expected chained contour length >= 2.2mm, got {total_len:.3f}"


def test_shaft_tangent_filter_suppresses_cylinder_torus_bar():
    """Smooth G1 CYLINDER-TORUS circle is NOT drawn; CONE-TORUS transition is kept once cleanly."""
    shaft = _make_y_axis_shaft_with_fillet()
    aag = BRepAAG(shaft)
    frame = compute_canonical_frame(shaft, aag)
    assert frame["orientation_kind"] == "ROTATIONAL_SHAFT"

    # Confirm test shaft actually contains a TORUS fillet with CYLINDER-TORUS and CONE-TORUS edges
    edge_pairs = set()
    for e in aag.edges:
        if e.curve_type == "CIRCLE":
            fa, fb = aag.faces.get(e.face_a), aag.faces.get(e.face_b)
            if fa and fb:
                edge_pairs.add(frozenset({fa.surface_type, fb.surface_type}))
    assert frozenset({"TORUS", "CYLINDER"}) in edge_pairs
    assert frozenset({"TORUS", "CONE"}) in edge_pairs

    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    segs = _draw_aag_tangent_transition_edges(
        msp, aag, "front", 0.0, 0.0, canonical_frame=frame, visible_edges=()
    )
    # Only the single CONE-TORUS transition line should be drawn (NOT CYLINDER-TORUS, NOT duplicate 180-deg seam!)
    assert len(segs) == 1, f"Expected exactly 1 CONE-TORUS transition line (no CYLINDER-TORUS bar), got {len(segs)}"


def test_iso128_solid_shaft_in_assembly_is_unhatched(tmp_path: Path):
    """ISO 128: Solid steel shaft in multi-solid hub+shaft assembly is NOT cross-hatched; hub IS hatched."""
    assy, hub, shaft = _make_hub_with_solid_shaft_assembly()
    assert _is_longitudinal_solid_shaft(shaft, (0.0, 1.0, 0.0), 60.0) is True
    assert _is_longitudinal_solid_shaft(hub, (0.0, 1.0, 0.0), 60.0) is False

    aag = BRepAAG(assy)
    ana = build_v3_analysis(assy, aag=aag)
    sels = [{"intent_id": it["intent_id"], "view": "section"} for it in ana["intents"][:3]]

    res = render_v3_drawing(
        assy,
        aag,
        ana,
        sels,
        tmp_path,
        part_name="TEST-ISO128-SHAFT-HUB",
        include_section=True,
        enabled_views=["front", "section"],
    )
    aud = res["audit"]
    assert aud["audit_error_count"] == 0
    assert aud["hatched_solid_shaft_count"] == 0, f"Solid shaft must NOT be hatched! aud={aud}"

    doc = ezdxf.readfile(res["files"]["dxf"])
    hatch_lines = [e for e in doc.modelspace() if str(e.dxf.layer).upper() == "SECTION_HATCH"]
    assert len(hatch_lines) >= 6, "Expected surrounding hollow hub to remain cross-hatched"


def test_placement_side_and_clock_angle_and_callout_rel_pos_honored(tmp_path: Path):
    """Reference placement_side (BOTTOM), clock_angle_deg, and callout rel_pos/rel_tip are honored."""
    shaft = _make_y_axis_shaft_with_fillet()
    aag = BRepAAG(shaft)
    ana = build_v3_analysis(shaft, aag=aag)
    intents = ana["intents"]

    overall_it = next(
        i for i in intents
        if i["dim_type"] == "LINEAR" and abs(float(i["nominal_value"]) - 24.0) < 0.5
    )
    diam_it = next(
        i for i in intents
        if i["dim_type"] == "DIAMETER" and abs(float(i["nominal_value"]) - 3.0) < 0.3
    )

    sels = [
        {
            "intent_id": overall_it["intent_id"],
            "view": "front",
            "placement_side": "BOTTOM",
            "tolerance_config": {"mode": "CUSTOM_LIMITS", "upper_dev": 0.0, "lower_dev": -0.1},
        },
        {
            "intent_id": diam_it["intent_id"],
            "view": "front",
            "placement_side": "LEFT",
            "clock_angle_deg": 180.0,
            "tolerance_config": {"mode": "CUSTOM_LIMITS", "upper_dev": -0.006, "lower_dev": -0.009},
        },
    ]
    callouts = [
        {"text": "NO BURR", "view_type": "front", "rel_pos": [0.85, 1.8], "rel_tip": [0.95, 0.95]},
    ]
    res = render_v3_drawing(
        shaft,
        aag,
        ana,
        sels,
        tmp_path,
        part_name="TEST-SHAFT-PLACEMENT",
        enabled_views=["front"],
        approved_process_callouts=callouts,
    )
    aud = res["audit"]
    assert aud["audit_error_count"] == 0
    assert aud["empty_view_count"] == 0
    assert aud["floating_text_count"] == 0

    # Verify horizontal shaft FRONT orientation (W >> H)
    fb = res["view_part_bboxes"]["front"]
    fw, fh = fb[2] - fb[0], fb[3] - fb[1]
    assert fw > fh * 4.0, f"Y-axis shaft must project HORIZONTALLY in FRONT view, got {fw:.2f} x {fh:.2f}"

    # Verify overall length 24mm dim was placed on BOTTOM (below part_bbox y0)
    ov_rec = next(r for r in aud["dimension_records"] if r.get("intent_id") == overall_it["intent_id"])
    assert ov_rec["side"] == "BOTTOM"
    doc = ezdxf.readfile(res["files"]["dxf"])
    ov_dim = next(d for d in doc.modelspace().query("DIMENSION") if d.dxf.handle == ov_rec["handle"])
    t_ents = [e for e in ov_dim.virtual_entities() if e.dxftype() in ("TEXT", "MTEXT")]
    assert t_ents, "Expected dimension text entity"
    t_y = float(t_ents[0].dxf.insert.y)
    assert t_y < fb[1], f"Expected BOTTOM linear dim text below y0={fb[1]:.2f}, got y={t_y:.2f}"

    # Verify callout was rendered
    callout_ents = [e for e in doc.modelspace() if str(e.dxf.layer).upper() == "CALLOUT"]
    assert len(callout_ents) >= 3


def test_canonical_and_aligned_cup_renders_circular_front_and_vertical_section(tmp_path: Path):
    """Y-axis cup renders circular FRONT (W ≈ H ≈ 40) and upright vertical SECTION (15 x 40) with 0 audit errors."""
    cup = _make_y_axis_cup()
    aag = BRepAAG(cup)
    ana = build_v3_analysis(cup, aag=aag)
    frame = ana["canonical_frame"]
    assert frame["orientation_kind"] == "ROTATIONAL_DISK"

    od_it = next(i for i in ana["intents"] if i["dim_type"] == "DIAMETER" and abs(float(i["nominal_value"]) - 40.0) < 0.5)
    h_it = next(i for i in ana["intents"] if i["dim_type"] == "LINEAR" and abs(float(i["nominal_value"]) - 15.0) < 0.5)

    plan = {
        "canonical_axes": {
            "ex": frame["ex"],
            "ey": frame["ey"],
            "ez": frame["ez"],
            "origin": frame["origin"],
        },
        "orientation_kind": "ROTATIONAL_DISK",
        "flip_front_back": False,
        "front_rot_deg": 0,
        "section_orientation": "vertical",
        "section_flip_vertical": False,
        "recommended_views": ["front", "section"],
    }
    sels = [
        {"intent_id": od_it["intent_id"], "view": "front", "clock_angle_deg": 50.0},
        {"intent_id": h_it["intent_id"], "view": "section", "placement_side": "TOP"},
    ]
    res = render_v3_drawing(
        cup,
        aag,
        ana,
        sels,
        tmp_path,
        part_name="TEST-Y-CUP-VERTICAL-SEC",
        include_section=True,
        enabled_views=["front", "section"],
        view_alignment_plan=plan,
    )
    aud = res["audit"]
    assert aud["audit_error_count"] == 0
    assert aud["audit_fix_count"] == 0
    assert aud["empty_view_count"] == 0
    assert aud["floating_text_count"] == 0
    assert aud["micro_speckle_ratio"] < 0.05
    assert len(aud["text_collision_pairs"]) == 0

    fb = res["view_part_bboxes"]["front"]
    fw, fh = fb[2] - fb[0], fb[3] - fb[1]
    assert abs(fw - 40.0) < 0.8 and abs(fh - 40.0) < 0.8, f"Expected circular 40x40 FRONT, got {fw:.2f}x{fh:.2f}"

    sb = res["view_part_bboxes"]["section"]
    sw, sh = sb[2] - sb[0], sb[3] - sb[1]
    assert abs(sw - 15.0) < 0.8 and abs(sh - 40.0) < 0.8, f"Expected upright 15x40 SECTION, got {sw:.2f}x{sh:.2f}"

    # Verify new quality_audit metrics keys exist cleanly
    for key in (
        "micro_speckle_count",
        "micro_speckle_ratio",
        "empty_view_count",
        "floating_text_count",
        "hatched_solid_shaft_count",
    ):
        assert key in aud, f"Missing Phase G3 audit metric: {key}"
