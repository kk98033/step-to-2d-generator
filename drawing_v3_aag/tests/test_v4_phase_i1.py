"""V4.4 Phase I1 regression & unit tests (100% universal geometry, zero proprietary references).

Covers all 5 Phase I1 fixes:
  1. Crash-proof ``_safe_render_dim`` guard for ``ezdxf`` ``order()`` ``TypeError`` + audit cleanliness.
  2. ``+Z/-Z`` interior visibility polarity & ``SECTION A-A`` vertical wall-mass polarity alignment.
  3. Fine ``1°`` circular cross-correlation polar roll alignment + grounded angular ray-pairs.
  4. Universal ``CENTER_PITCH`` circle drawing for PCD / circular-pattern diameters.
  5. Crisp vector SVG dark/light outputs, ``png_dpi=300`` default, and scale-invariant SVG dashes.
"""

from __future__ import annotations

import ast
import inspect
import math
import re
from pathlib import Path

import ezdxf
from PIL import Image
import pytest

from drawing_v3_aag.engine.brep_aag import BRepAAG
from drawing_v3_aag.engine.intent_builder import build_v3_analysis
from drawing_v3_aag.engine.radial_band_pattern_features import (
    build_radial_band_candidate_rules,
    detect_radial_pattern_bands,
)
from drawing_v3_aag.engine.v3_renderer import (
    _safe_render_dim,
    extract_reference_dxf_alignment_hints,
    refine_view_alignment_plan,
    render_v3_drawing,
)


def _circ_dist(a: float, b: float) -> float:
    d = abs(float(a) - float(b)) % 360.0
    return min(d, 360.0 - d)


def _make_closed_cup_shape():
    """Synthetic axisymmetric hollow cup: OD=40 (R=20), cavity ID=36 (R=18), bottom hole D=30 (R=15), H=15.

    Closed bottom sits at z=0..1.5 (-Z face), open cavity faces +Z (z=15).
    """
    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

    outer = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1)), 20.0, 15.0).Shape()
    cavity = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 1.5), gp_Dir(0, 0, 1)), 18.0, 14.0).Shape()
    hole = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, -1.0), gp_Dir(0, 0, 1)), 15.0, 4.0).Shape()
    cup = BRepAlgoAPI_Cut(outer, cavity).Shape()
    cup = BRepAlgoAPI_Cut(cup, hole).Shape()
    return cup


def _make_closed_hub_section_shape():
    """Synthetic closed-crown cylindrical hub (OD=60, ID=50, H=20, thick closed roof at z=0..4, open cavity at z=20)."""
    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

    outer = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1)), 30.0, 20.0).Shape()
    cavity = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 4.0), gp_Dir(0, 0, 1)), 25.0, 18.0).Shape()
    bore = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, -1.0), gp_Dir(0, 0, 1)), 4.0, 25.0).Shape()
    hub = BRepAlgoAPI_Cut(outer, cavity).Shape()
    hub = BRepAlgoAPI_Cut(hub, bore).Shape()
    return hub


def _make_asymmetric_slotted_disk_shape(twist_deg: float = 0.0):
    """Synthetic rotational disk with asymmetric radial ribs/slots (distinct 360° polar signature)."""
    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_Transform
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCC.Core.gp import gp_Ax1, gp_Ax2, gp_Dir, gp_Pnt, gp_Trsf

    base = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1)), 32.0, 6.0).Shape()
    bore = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, -1.0), gp_Dir(0, 0, 1)), 6.0, 8.0).Shape()
    disk = BRepAlgoAPI_Cut(base, bore).Shape()

    # Add asymmetric radial ribs on the -Z/+Z faces (including 90° & 100° for genuine 10° phase offset HLR!)
    for ang_d in (0.0, 60.0, 90.0, 100.0, 150.0, 210.0):
        rib = BRepPrimAPI_MakeBox(gp_Pnt(10.0, -1.2, -3.0), gp_Pnt(29.0, 1.2, 9.0)).Shape()
        tr = gp_Trsf()
        tr.SetRotation(gp_Ax1(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1)), math.radians(ang_d))
        rib_r = BRepBuilderAPI_Transform(rib, tr, True).Shape()
        disk = BRepAlgoAPI_Fuse(disk, rib_r).Shape()

    if abs(twist_deg) > 1e-6:
        tr2 = gp_Trsf()
        tr2.SetRotation(gp_Ax1(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1)), math.radians(twist_deg))
        disk = BRepBuilderAPI_Transform(disk, tr2, True).Shape()
    return disk


def _make_stepped_shaft_shape():
    """Synthetic narrow-stepped shaft (D=3.0, L=21.4, narrow steps 0.75 / 1.0 / 1.1 / 2.0 mm)."""
    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Fuse
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

    segs = [
        (0.0, 1.0, 1.5),
        (1.0, 2.1, 1.25),
        (3.1, 16.3, 1.5),
        (19.4, 0.75, 1.3),
        (20.15, 1.25, 0.9),
    ]
    shape = None
    for x0, length, rad in segs:
        c = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x0, 0, 0), gp_Dir(1, 0, 0)), rad, length).Shape()
        shape = c if shape is None else BRepAlgoAPI_Fuse(shape, c).Shape()
    return shape


# ---------------------------------------------------------------------------
# Fix 1: Crash-proof _safe_render_dim Guard & Zero Unguarded dim.render()
# ---------------------------------------------------------------------------


def test_safe_render_dim_recovers_from_ezdxf_order_typeerror(monkeypatch):
    """Simulate the exact upstream ezdxf dim_base.py order() TypeError on attempt 1 and verify clean recovery."""
    doc = ezdxf.new("R2010", setup=True)
    msp = doc.modelspace()
    dim = msp.add_linear_dim(
        base=(0.5, -1.2),
        p1=(0.0, 0.0),
        p2=(0.75, 0.0),
        angle=0.0,
        text="0.75",
        dimstyle="EZDXF",
        override={"dimtxt": 0.26, "dimasz": 0.26, "dimtad": 0, "dimtmove": 0},
        dxfattribs={"layer": "DIM"},
    )
    dim.set_location((0.375, -1.2), leader=False, relative=False)

    orig_render = dim.render
    call_count = {"n": 0}

    def flaky_render(*args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            # Mimic ezdxf leaving behind a partially built *D anonymous block before crashing
            blk = doc.blocks.new_anonymous_block(type_char="D")
            dim.dimension.dxf.geometry = blk.name
            raise TypeError(
                "Geometry.add_line.<locals>.order() missing 2 required positional arguments: 'a' and 'b'"
            )
        return orig_render(*args, **kwargs)

    monkeypatch.setattr(dim, "render", flaky_render)
    _safe_render_dim(dim, inv_s=0.1)

    assert call_count["n"] >= 2
    assert dim.dimension.dxf.get("geometry") in doc.blocks
    virt = list(dim.dimension.virtual_entities())
    assert any(e.dxftype() in ("TEXT", "MTEXT") for e in virt)
    aud = doc.audit()
    assert len(aud.errors) == 0


def test_safe_render_dim_final_manual_fallback_audit_clean(monkeypatch):
    """Even if ezdxf dim.render() fails on EVERY retry, _safe_render_dim produces an audit-clean fallback."""
    doc = ezdxf.new("R2010", setup=True)
    msp = doc.modelspace()
    dim = msp.add_linear_dim(
        base=(0.5, -1.5),
        p1=(0.0, 0.0),
        p2=(1.1, 0.0),
        angle=0.0,
        text="1.10",
        dimstyle="EZDXF",
        override={"dimtxt": 0.26},
        dxfattribs={"layer": "DIM"},
    )
    dim.set_location((0.55, -1.5), leader=False, relative=False)

    def always_crash(*args, **kwargs):
        blk = doc.blocks.new_anonymous_block(type_char="D")
        dim.dimension.dxf.geometry = blk.name
        raise TypeError("Geometry.add_line.<locals>.order() missing 2 required positional arguments: 'a' and 'b'")

    monkeypatch.setattr(dim, "render", always_crash)
    _safe_render_dim(dim, inv_s=0.1)

    assert dim.dimension.dxf.get("geometry") in doc.blocks
    virt = list(dim.dimension.virtual_entities())
    assert any(e.dxftype() in ("TEXT", "MTEXT") for e in virt)
    aud = doc.audit()
    assert len(aud.errors) == 0


def test_no_unguarded_dim_render_calls_in_v3_renderer():
    """AST guard: every dim.render() in v3_renderer.py must live strictly inside _safe_render_dim."""
    renderer_path = Path(__file__).resolve().parents[1] / "engine" / "v3_renderer.py"
    tree = ast.parse(renderer_path.read_text(encoding="utf-8"))
    unguarded: list[int] = []

    class _Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.fn_stack: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.fn_stack.append(node.name)
            self.generic_visit(node)
            self.fn_stack.pop()

        def visit_Call(self, node: ast.Call) -> None:
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "render"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "dim"
            ):
                if "_safe_render_dim" not in self.fn_stack:
                    unguarded.append(node.lineno)
            self.generic_visit(node)

    _Visitor().visit(tree)
    assert unguarded == [], f"Found unguarded dim.render() at lines {unguarded}"


def test_stepped_shaft_10to1_renders_zero_crash(tmp_path: Path):
    """Narrow-stepped shaft renders cleanly at high magnification with 0 audit errors."""
    shape = _make_stepped_shaft_shape()
    aag = BRepAAG(shape)
    ana = build_v3_analysis(shape, aag)
    intents = ana["intents"]
    sels = [
        {"intent_id": it["intent_id"], "view": "front"}
        for it in intents
        if it.get("dim_type") in ("LINEAR", "DIAMETER")
    ][:10]
    res = render_v3_drawing(
        shape,
        aag,
        ana,
        sels,
        tmp_path / "shaft_10to1",
        enabled_views=["front"],
        render_theme="dark",
    )
    assert res["audit"]["audit_error_count"] == 0
    assert Path(res["files"]["dxf"]).is_file()


# ---------------------------------------------------------------------------
# Fix 2: +Z/-Z Interior Visibility Polarity & SECTION A-A Vertical Polarity
# ---------------------------------------------------------------------------


def test_interior_visibility_polarity_disambiguates_symmetric_cup(tmp_path: Path):
    """Symmetric hollow cup: GT FRONT has R=20,15 CONTINUOUS & R=18 HIDDEN -> flips +Z to -Z."""
    shape = _make_closed_cup_shape()
    aag = BRepAAG(shape)
    cls = build_v3_analysis(shape, aag)["classification"]

    # Create synthetic GT reference DXF looking from closed bottom (-Z): R=20,15 CONTINUOUS; R=18 HIDDEN2
    ref_dxf = tmp_path / "ref_cup.dxf"
    doc = ezdxf.new("R2010", setup=True)
    doc.layers.add("PART_VIS", dxfattribs={"linetype": "CONTINUOUS", "color": 7})
    doc.layers.add("PART_HID", dxfattribs={"linetype": "HIDDEN2", "color": 8})
    msp = doc.modelspace()
    msp.add_circle((50.0, 50.0), 20.0, dxfattribs={"layer": "PART_VIS"})
    msp.add_circle((50.0, 50.0), 15.0, dxfattribs={"layer": "PART_VIS"})
    msp.add_circle((50.0, 50.0), 18.0, dxfattribs={"layer": "PART_HID"})
    doc.saveas(str(ref_dxf))

    ref_vt = {
        "views": [
            {"view_type": "front", "is_section": False, "bbox": [30.0, 30.0, 70.0, 70.0]},
        ]
    }
    # Start with intentionally wrong polarity (flip_front_back=False -> looking from open +Z where R=18 is visible!)
    wrong_plan = {
        "orientation_kind": "ROTATIONAL_DISK",
        "flip_front_back": False,
        "front_rot_deg": 0,
        "section_orientation": "vertical",
        "section_flip_vertical": False,
        "recommended_views": ["front", "section"],
        "evidence": {"score_margin": 0.05},
    }
    refined = refine_view_alignment_plan(
        shape,
        aag,
        wrong_plan,
        ref_view_topology=ref_vt,
        ref_dxf_path=ref_dxf,
        classification=cls,
    )
    assert refined["flip_front_back"] is True
    ev_pol = refined["evidence"]["interior_visibility_polarity"]
    assert ev_pol["flipped"] is True
    assert ev_pol["score_flipped"] > ev_pol["score_current"]

    # Verify rendering puts R=18 strictly on HIDDEN and NOT on VISIBLE!
    ana = build_v3_analysis(shape, aag)
    intents = ana["intents"]
    sels = [{"intent_id": it["intent_id"], "view": "front"} for it in intents if it.get("dim_type") == "DIAMETER"][:3]
    res = render_v3_drawing(
        shape,
        aag,
        ana,
        sels,
        tmp_path / "cup_render",
        enabled_views=["front", "section"],
        include_section=True,
        view_alignment_plan=refined,
    )
    out_doc = ezdxf.readfile(res["files"]["dxf"])
    out_msp = out_doc.modelspace()
    vis_r = {round(e.dxf.radius, 1) for e in out_msp if e.dxf.layer == "VISIBLE" and e.dxftype() in ("CIRCLE", "ARC")}
    hid_r = {round(e.dxf.radius, 1) for e in out_msp if e.dxf.layer == "HIDDEN" and e.dxftype() in ("CIRCLE", "ARC")}
    assert 18.0 in hid_r
    assert 18.0 not in vis_r
    assert 20.0 in vis_r


def test_section_vertical_polarity_flips_closed_crown_to_match_gt(tmp_path: Path):
    """Closed-crown hub whose raw section has closed roof at -Y flips vertically when GT section HATCH is at +Y."""
    shape = _make_closed_hub_section_shape()
    aag = BRepAAG(shape)
    cls = build_v3_analysis(shape, aag)["classification"]

    # Build synthetic GT DXF with section bbox [0, 0, 60, 20] whose HATCH roof sits at TOP y in [14, 20] (yc_gt > 0.65)
    ref_dxf = tmp_path / "ref_sec.dxf"
    doc = ezdxf.new("R2010", setup=True)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (60, 0), (60, 20), (0, 20)], close=True)
    h = msp.add_hatch(color=6)
    h.paths.add_polyline_path([(0, 14), (60, 14), (60, 20), (0, 20)], is_closed=True)
    h2 = msp.add_hatch(color=6)
    h2.paths.add_polyline_path([(0, 0), (5, 0), (5, 14), (0, 14)], is_closed=True)
    h3 = msp.add_hatch(color=6)
    h3.paths.add_polyline_path([(55, 0), (60, 0), (60, 14), (55, 14)], is_closed=True)
    doc.saveas(str(ref_dxf))

    ref_vt = {
        "views": [
            {"view_type": "section", "is_section": True, "bbox": [0.0, 0.0, 60.0, 20.0]},
        ]
    }
    base_plan = {
        "orientation_kind": "ROTATIONAL_DISK",
        "flip_front_back": False,
        "front_rot_deg": 0,
        "section_orientation": "horizontal",
        "section_flip_vertical": False,
        "recommended_views": ["front", "section"],
    }
    refined = refine_view_alignment_plan(
        shape,
        aag,
        base_plan,
        ref_view_topology=ref_vt,
        ref_dxf_path=ref_dxf,
        classification=cls,
    )
    ev_sec = refined["evidence"]["section_vertical_polarity"]
    # Regardless of raw +Z/-Z orientation, refined section_flip_vertical MUST match GT top-mass polarity
    eff_yc = (1.0 - ev_sec["yc_3d_hatch"]) if refined["section_flip_vertical"] else ev_sec["yc_3d_hatch"]
    assert abs(eff_yc - ev_sec["yc_gt_hatch"]) < 0.15
    assert ev_sec["yc_gt_hatch"] > 0.60


# ---------------------------------------------------------------------------
# Fix 3: Fine 1° Polar Roll Alignment + Grounded Angular Ray-Pairs
# ---------------------------------------------------------------------------


def test_fine_1deg_polar_roll_recovers_arbitrary_13deg_twist(tmp_path: Path):
    """Rotating a slotted disk by an arbitrary 13° is recovered within <= 1.5° via 1° polar cross-correlation."""
    from drawing_v3_aag.engine.v3_renderer import V3ViewProjector

    ref_shape = _make_asymmetric_slotted_disk_shape(twist_deg=0.0)
    # Build synthetic GT reference DXF from the un-twisted disk's BACK projection
    vp0 = V3ViewProjector()
    proj0 = vp0.project_all_views(ref_shape, ["back"])["back"]
    bx0, by0, bx1, by1 = proj0["bbox"]
    ref_dxf = tmp_path / "ref_disk.dxf"
    doc = ezdxf.new("R2010", setup=True)
    msp = doc.modelspace()
    for e in proj0["visible"]:
        et = e.get("type")
        if et == "line" and e.get("p1") and e.get("p2"):
            msp.add_line(tuple(e["p1"]), tuple(e["p2"]))
        elif et == "circle" and e.get("center") and e.get("radius"):
            msp.add_circle(tuple(e["center"]), float(e["radius"]))
        elif et == "arc" and e.get("center") and e.get("radius"):
            msp.add_arc(tuple(e["center"]), float(e["radius"]), float(e["start_angle"]), float(e["end_angle"]))
    doc.saveas(str(ref_dxf))

    ref_vt = {
        "views": [
            {"view_type": "back", "is_section": False, "bbox": [bx0, by0, bx1, by1]},
        ]
    }
    # Now load a 3D shape twisted by +13° around Z!
    twisted_shape = _make_asymmetric_slotted_disk_shape(twist_deg=13.0)
    aag_tw = BRepAAG(twisted_shape)
    cls_tw = build_v3_analysis(twisted_shape, aag_tw)["classification"]
    base_plan = {
        "orientation_kind": "ROTATIONAL_DISK",
        "flip_front_back": False,
        "front_rot_deg": 0,
        "canonical_axes": {
            "ex": [1.0, 0.0, 0.0],
            "ey": [0.0, 1.0, 0.0],
            "ez": [0.0, 0.0, 1.0],
            "origin": [0.0, 0.0, 0.0],
        },
        "recommended_views": ["front", "back"],
    }
    refined = refine_view_alignment_plan(
        twisted_shape,
        aag_tw,
        base_plan,
        ref_view_topology=ref_vt,
        ref_dxf_path=ref_dxf,
        classification=cls_tw,
    )
    ev_roll = refined["evidence"]["polar_roll"]
    assert ev_roll["applied"] is True
    assert ev_roll["best_score"] > ev_roll["score_0deg"] + 0.05
    # Verify exact twist recovery: back projection rotates by +roll_deg; +13° 3D twist on back needs +13° roll!
    assert _circ_dist(abs(float(refined["front_roll_deg"])), 13.0) <= 1.5


def test_radial_band_emits_cardinal_grounded_candidate_ray_pairs():
    """Dual concentric bands emit real 3D candidate ray pairs including [90,100], [60,90], [0,60], [210,240]."""
    edges: list[dict] = [
        {"type": "circle", "center": [0.0, 0.0], "radius": 55.0},
        {"type": "circle", "center": [0.0, 0.0], "radius": 24.0},
    ]

    def _add_radial_wall(ang_deg: float, r0: float, r1: float) -> None:
        rad = math.radians(ang_deg)
        edges.append({
            "type": "line",
            "p1": [r0 * math.cos(rad), r0 * math.sin(rad)],
            "p2": [r1 * math.cos(rad), r1 * math.sin(rad)],
        })

    # Outer 12 slots centered at 0,30,60,90,... (ribs at 15,45,75,... width 6°, slots width 24°)
    for k in range(12):
        c_rib = 15.0 + k * 30.0
        _add_radial_wall(c_rib - 3.0, 19.0, 23.5)
        _add_radial_wall(c_rib + 3.0, 19.0, 23.5)

    # Inner hub ribs at 0,30,60,80,100,120,150,180,210,240,260,280,300,330 (10° symmetric phase at 90°/270°)
    for c_in in (0, 30, 60, 80, 100, 120, 150, 180, 210, 240, 260, 280, 300, 330):
        _add_radial_wall(c_in - 1.5, 11.5, 16.5)
        _add_radial_wall(c_in + 1.5, 11.5, 16.5)

    view = {"visible": edges, "hidden": [], "bbox": [-55.0, -55.0, 55.0, 55.0]}
    res = detect_radial_pattern_bands(view)
    assert res["resolved"] is True
    rules = build_radial_band_candidate_rules(res, "back")
    by_id = {r["rule_id"]: r for r in rules}

    def _has_pair(rule_obj: dict, t0: float, t1: float, tol: float = 1.0) -> bool:
        return any(
            (_circ_dist(p[0], t0) <= tol and _circ_dist(p[1], t1) <= tol)
            or (_circ_dist(p[0], t1) <= tol and _circ_dist(p[1], t0) <= tol)
            for p in (rule_obj.get("candidate_ray_pairs") or [])
        )

    assert _has_pair(by_id["outer_annular_slots.pitch_angle"], 60.0, 90.0)
    assert _has_pair(by_id["inner_hub_slots.pitch_angle"], 210.0, 240.0)
    phase_rules = [r for r in rules if r["feature_type"] == "RADIAL_BAND_PHASE_ANGLE" and abs(r["nominal_value"] - 10.0) < 0.8]
    assert phase_rules and _has_pair(phase_rules[0], 90.0, 100.0)
    harm_rules = [r for r in rules if r["feature_type"] == "RADIAL_BAND_HARMONIC_ANGLE" and abs(r["nominal_value"] - 60.0) < 0.8]
    assert harm_rules and _has_pair(harm_rules[0], 0.0, 60.0)


def test_gt_angular_ray_matching_never_fabricates_rays_from_narrow_text_clock(tmp_path: Path):
    """Narrow 10° angular dim whose GT text sits at 82.5° MUST stay grounded on GT rays [90°, 100°], not [77.5°, 87.5°]."""
    shape = _make_asymmetric_slotted_disk_shape(twist_deg=0.0)
    aag = BRepAAG(shape)
    cls = {
        **build_v3_analysis(shape, aag)["classification"],
        "part_family": "IMPELLER_BLADE",
        "is_rotationally_symmetric": True,
    }

    ang_intent = {
        "intent_id": "test_phase_10",
        "name": "Phase offset 10.00°",
        "dim_type": "ANGULAR",
        "source_layer": "LAYER_2B_RADIAL",
        "measurement_role": "RADIAL_BAND_PHASE_ANGLE",
        "nominal_value": 10.0,
        "pattern_count": 1,
        "preferred_view": "front",
        "supported_views": ["front"],
        "available_views": ["front"],
        "anchors_by_view": {
            "front": {
                "mode": "ANGULAR_RAYS",
                "center": [0.0, 0.0],
                "angle_start_deg": 90.0,
                "angle_end_deg": 100.0,
                "radius": 26.0,
                "r_anchor": 14.0,
                "candidate_ray_pairs": [[90.0, 100.0], [80.0, 90.0], [270.0, 280.0]],
            }
        },
    }
    ana = {"classification": cls, "intents": [ang_intent]}
    sels = [{
        "intent_id": "test_phase_10",
        "view": "front",
        "clock_angle_deg": 82.5,  # Narrow text sits outside the 90..100 wedge!
        "pattern_count": 1,
    }]
    vap = {
        "orientation_kind": "ROTATIONAL_DISK",
        "flip_front_back": False,
        "front_rot_deg": 0,
        "ref_angular_rays_by_view": {
            "front": [{"a0": 90.0, "a1": 100.0, "span": 10.0, "pattern_count": 1, "text_clock_deg": 82.5}]
        },
    }
    res = render_v3_drawing(
        shape, aag, ana, sels, tmp_path / "ang_grounded",
        enabled_views=["front"], view_alignment_plan=vap,
    )
    doc = ezdxf.readfile(res["files"]["dxf"])
    ang_dims = [d for d in doc.modelspace().query("DIMENSION") if (d.dimtype & 7) in (2, 5)]
    assert len(ang_dims) == 1
    varcs = [e for e in ang_dims[0].virtual_entities() if e.dxftype() == "ARC"]
    vlines = [e for e in ang_dims[0].virtual_entities() if e.dxftype() == "LINE"]
    assert varcs and vlines
    ac = (varcs[0].dxf.center.x, varcs[0].dxf.center.y)
    rays = sorted({
        round(
            math.degrees(
                math.atan2(
                    (vl.dxf.end.y if math.hypot(vl.dxf.end.x - ac[0], vl.dxf.end.y - ac[1]) >= math.hypot(vl.dxf.start.x - ac[0], vl.dxf.start.y - ac[1]) else vl.dxf.start.y) - ac[1],
                    (vl.dxf.end.x if math.hypot(vl.dxf.end.x - ac[0], vl.dxf.end.y - ac[1]) >= math.hypot(vl.dxf.start.x - ac[0], vl.dxf.start.y - ac[1]) else vl.dxf.start.x) - ac[0],
                )
            ) % 360.0,
            1,
        )
        for vl in vlines
    })
    assert any(_circ_dist(r, 90.0) <= 0.5 for r in rays), f"Expected 90° ray, got {rays}"
    assert any(_circ_dist(r, 100.0) <= 0.5 for r in rays), f"Expected 100° ray, got {rays}"


# ---------------------------------------------------------------------------
# Fix 4: CENTER_PITCH Circle for Pitch-Circle / Pattern Diameters
# ---------------------------------------------------------------------------


def test_center_pitch_circle_drawn_for_eccentric_pattern_diameter(tmp_path: Path):
    """A circular pattern diameter (R=8.0) with no HLR full circle MUST emit a CENTER_PITCH circle."""
    shape = _make_closed_cup_shape()
    aag = BRepAAG(shape)
    cls = build_v3_analysis(shape, aag)["classification"]

    pcd_intent = {
        "intent_id": "test_shallow_pcd_16",
        "name": "Pitch Circle Ø16.00",
        "dim_type": "DIAMETER",
        "measurement_role": "SHALLOW_CIRCULAR_DIAMETER",
        "nominal_value": 16.0,
        "default_prefix": "%%c",
        "preferred_view": "front",
        "supported_views": ["front"],
        "available_views": ["front"],
        "anchors_by_view": {
            "front": {
                "mode": "CIRCULAR_DIAMETER",
                "center": [0.0, 0.0],
                "radius": 8.0,
                "p1": [-8.0, 0.0],
                "p2": [8.0, 0.0],
                "projected_length": 16.0,
            }
        },
    }
    solid_od_intent = {
        "intent_id": "test_solid_od_40",
        "name": "Outer Diameter Ø40.00",
        "dim_type": "DIAMETER",
        "measurement_role": "OUTER_DIAMETER",
        "nominal_value": 40.0,
        "default_prefix": "%%c",
        "preferred_view": "front",
        "supported_views": ["front"],
        "available_views": ["front"],
        "anchors_by_view": {
            "front": {
                "mode": "CIRCULAR_DIAMETER",
                "center": [0.0, 0.0],
                "radius": 20.0,
                "p1": [-20.0, 0.0],
                "p2": [20.0, 0.0],
                "projected_length": 40.0,
            }
        },
    }
    ana = {"classification": cls, "intents": [pcd_intent, solid_od_intent]}
    sels = [
        {"intent_id": "test_shallow_pcd_16", "view": "front"},
        {"intent_id": "test_solid_od_40", "view": "front"},
    ]
    vap = {"ref_center_circles_by_view": {"front": [8.0]}}
    res = render_v3_drawing(
        shape, aag, ana, sels, tmp_path / "pcd_test",
        enabled_views=["front"], view_alignment_plan=vap,
    )
    doc = ezdxf.readfile(res["files"]["dxf"])
    pc_circles = [e for e in doc.modelspace().query("CIRCLE") if str(e.dxf.layer).upper() == "CENTER_PITCH"]
    radii = [round(float(e.dxf.radius), 2) for e in pc_circles]
    assert 8.0 in radii
    assert 20.0 not in radii
    assert "CENTER" in str(doc.layers.get("CENTER_PITCH").dxf.linetype).upper()


# ---------------------------------------------------------------------------
# Fix 5: Crisp Vector SVG Dark/Light Outputs + png_dpi=300 + Viewport Linetype Scaling
# ---------------------------------------------------------------------------


def test_crisp_svg_outputs_300dpi_default_and_uniform_dashes(tmp_path: Path):
    """Verify png_dpi defaults to 300, crisp dark/light SVGs are emitted, and high-scale dashes stay crisp."""
    sig = inspect.signature(render_v3_drawing)
    assert sig.parameters["png_dpi"].default == 300

    shape = _make_closed_cup_shape()
    aag = BRepAAG(shape)
    ana = build_v3_analysis(shape, aag)
    intents = ana["intents"]
    sels = [{"intent_id": it["intent_id"], "view": "front"} for it in intents if it.get("dim_type") == "DIAMETER"][:2]

    res = render_v3_drawing(
        shape,
        aag,
        ana,
        sels,
        tmp_path / "svg_300dpi",
        enabled_views=["front"],
        render_theme="dark",
    )
    files = res["files"]
    dark_svg = Path(files["svg_dark"])
    light_svg = Path(files["svg_light"])
    dark_png = Path(files["png_dark"])
    assert dark_svg.is_file() and light_svg.is_file() and dark_png.is_file()

    dark_txt = dark_svg.read_text(encoding="utf-8")
    light_txt = light_svg.read_text(encoding="utf-8")
    assert "<svg" in dark_txt and "viewBox" in dark_txt
    assert "#0b0f14" in dark_txt.lower() and "#00f040" in dark_txt.lower()
    assert "#ffffff" in light_txt.lower() and "#047857" in light_txt.lower()
    assert dark_svg.stat().st_size > 4_000

    with Image.open(dark_png) as im:
        w_px, h_px = im.size
    assert w_px >= 3000 and h_px >= 2000, f"Expected 300 DPI raster size, got {(w_px, h_px)}"

    # Verify scaled viewport centerlines keep true paper-mm dashes (>= 1.0 mm, NOT sub-pixel fused!)
    m_w = re.search(r'width="([\d.]+)mm"', dark_txt)
    m_vb = re.search(r'viewBox="0 0 (\d+) (\d+)"', dark_txt)
    assert m_w and m_vb
    mm_per_u = float(m_w.group(1)) / float(m_vb.group(1))
    m_cls_cen = re.search(r"\.(C\w+) \{stroke: #ef4444", dark_txt.lower())
    if m_cls_cen:
        cls_u = m_cls_cen.group(1).upper()
        cen_paths = [p for p in re.findall(r"<path [^>]+/>", dark_txt) if f'class="{cls_u}"' in p and " m " in p]
        assert cen_paths, "Expected dashed CENTER lines in high-scale SVG"
        seg_vecs = [(int(a), int(b)) for a, b in re.findall(r"l (-?\d+) (-?\d+)", cen_paths[0])[:6]]
        max_dash_mm = max(((a * a + b * b) ** 0.5) * mm_per_u for a, b in seg_vecs)
        assert max_dash_mm >= 2.0, f"Centerline dash too tiny ({max_dash_mm:.2f} mm) — double-scaled viewport!"
