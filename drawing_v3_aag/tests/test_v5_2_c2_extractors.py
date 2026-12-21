"""Sprint C2 Unit Tests — Universal Aligned-Frame Extractors, Through-vs-Blind Hole Classifier,
Internal Cutout Windows / U-Slots, Oblique Sub-Bodies, and Heatpipe Thermal-Zone Engine.

All geometry tests use purely synthetic OpenCASCADE B-Rep shapes (no company STEP files needed)
so the suite runs anywhere and enforces 100% geometric generality.
"""

from __future__ import annotations

import math

from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_Transform
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCC.Core.gp import gp_Ax1, gp_Ax2, gp_Dir, gp_Pnt, gp_Trsf

from drawing_v3_aag.engine.brep_aag import BRepAAG
from drawing_v3_aag.engine.datum_coordinate_extractor import extract_datum_coordinates
from drawing_v3_aag.engine.heatpipe_thermal_zones import extract_heatpipe_thermal_zones
from drawing_v3_aag.engine.primitive_extractors import (
    extract_all_primitives,
    extract_internal_cutout_windows,
)


def _rotate_z(shape, deg: float):
    trsf = gp_Trsf()
    trsf.SetRotation(gp_Ax1(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), math.radians(deg))
    return BRepBuilderAPI_Transform(shape, trsf, True).Shape()


def test_rotated_plate_aligned_datum_coords_exact():
    """A plate rotated 11.5° in world XY must yield exact orthogonal hole coords in canonical_frame."""
    box = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 0), 80.0, 60.0, 3.0).Shape()
    # 4 corner Ø3.30 holes at (8,8), (72,8), (8,52), (72,52) -> spans 64.0 and 44.0
    # plus 2 inner Ø1.60 holes at (20, 22) and (60, 40) -> exact offsets 12.0, 14.0, 52.0, 32.0
    holes = [
        (8.0, 8.0, 1.65), (72.0, 8.0, 1.65), (8.0, 52.0, 1.65), (72.0, 52.0, 1.65),
        (20.0, 22.0, 0.80), (60.0, 40.0, 0.80),
    ]
    sh = box
    for hx, hy, hr in holes:
        cyl = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hx, hy, -1.0), gp_Dir(0, 0, 1)), hr, 5.0).Shape()
        sh = BRepAlgoAPI_Cut(sh, cyl).Shape()

    ang_deg = 11.5
    sh_rot = _rotate_z(sh, ang_deg)
    aag = BRepAAG(sh_rot)
    pr = extract_all_primitives(aag, shape=sh_rot)

    ca, sa = math.cos(math.radians(ang_deg)), math.sin(math.radians(ang_deg))
    frame = {"ex": [ca, sa, 0.0], "ey": [-sa, ca, 0.0], "ez": [0.0, 0.0, 1.0]}
    dc = extract_datum_coordinates(aag, pr["cylinders"], pr["hole_patterns"], canonical_frame=frame)
    vals = [round(c["distance"], 2) for c in dc["coordinates"]]

    for expected in (64.0, 44.0, 12.0, 14.0, 52.0, 32.0):
        assert any(abs(v - expected) <= 0.05 for v in vals), f"Missing {expected} in {sorted(set(vals))}"
    # Verify real 3D feature anchors are preserved (not flattened onto a single line!)
    has_distinct_anchors = any(
        math.hypot(
            c["anchor_p2_3d"][0] - c["anchor_p1_3d"][0],
            c["anchor_p2_3d"][1] - c["anchor_p1_3d"][1],
        ) > c["distance"] + 0.5
        for c in dc["coordinates"]
        if c["role"] == "DATUM_HOLE_COORD"
    )
    assert has_distinct_anchors, "anchor_p1_3d/anchor_p2_3d must preserve true 3D hole centers!"


def test_through_m2_tap_vs_blind_hole_separation():
    """6 through Ø1.60 holes (M2*P0.4 tap drill) and 2 blind Ø2.00 depth-2.0mm holes must separate cleanly."""
    sh = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 0), 60.0, 40.0, 3.0).Shape()
    # 4 through Ø1.60 holes (M2*P0.4)
    for hx, hy in ((10, 10), (50, 10), (10, 30), (50, 30)):
        c = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hx, hy, -1.0), gp_Dir(0, 0, 1)), 0.80, 5.0).Shape()
        sh = BRepAlgoAPI_Cut(sh, c).Shape()
    # 2 blind Ø2.00 holes sunk 2.0mm from Z=3.0 down to Z=1.0 (closed planar bottom cap!)
    for hx, hy in ((25, 20), (35, 20)):
        c = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hx, hy, 1.0), gp_Dir(0, 0, 1)), 1.00, 3.0).Shape()
        sh = BRepAlgoAPI_Cut(sh, c).Shape()

    aag = BRepAAG(sh)
    pr = extract_all_primitives(aag, shape=sh)
    pats = pr["hole_patterns"]
    through_m2 = [p for p in pats if p.get("is_through") and p.get("metric_tap_hint") == "M2*P0.4"]
    blind_2mm = [p for p in pats if p.get("is_blind") and abs(float(p.get("blind_depth_mm") or 0.0) - 2.0) <= 0.1]
    assert len(through_m2) == 1 and through_m2[0]["count"] == 4, f"Expected 4 through M2 holes, got {pats}"
    assert len(blind_2mm) == 1 and blind_2mm[0]["count"] == 2, f"Expected 2 blind 2.0mm holes, got {pats}"


def test_internal_cutout_window_and_edge_uslot_coords():
    """Large hollow frame cutout (105x57) and thin-sheet edge U-slots (22mm at x=39.6) must extract cleanly."""
    # 1. Hollow frame: 130 x 80 x 4.0 with 105.0 x 57.0 central rectangular window
    outer = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 0), 130.0, 80.0, 4.0).Shape()
    win = BRepPrimAPI_MakeBox(gp_Pnt(12.5, 11.5, -1.0), 105.0, 57.0, 6.0).Shape()
    frame_sh = BRepAlgoAPI_Cut(outer, win).Shape()
    res_f = extract_internal_cutout_windows(BRepAAG(frame_sh))
    w_dists = [round(w["distance"], 2) for w in res_f["windows"]]
    assert any(abs(d - 105.0) <= 0.1 for d in w_dists), f"Missing 105.0 cutout in {w_dists}"
    assert any(abs(d - 57.0) <= 0.1 for d in w_dists), f"Missing 57.0 cutout in {w_dists}"

    # 2. Thin 1.0mm plate (126.8 x 97.8) with 22.0mm U-slot from x=17.6 to x=39.6
    plate = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 0), 126.8, 97.8, 1.0).Shape()
    slot1 = BRepPrimAPI_MakeBox(gp_Pnt(17.6, -1.0, -1.0), 22.0, 15.0, 3.0).Shape()
    slot2 = BRepPrimAPI_MakeBox(gp_Pnt(87.2, -1.0, -1.0), 22.0, 15.0, 3.0).Shape()
    plate_sh = BRepAlgoAPI_Cut(BRepAlgoAPI_Cut(plate, slot1).Shape(), slot2).Shape()
    res_p = extract_internal_cutout_windows(BRepAAG(plate_sh))
    slot_w = [round(w["distance"], 2) for w in res_p["windows"]]
    coord_d = [round(u["distance"], 2) for u in res_p["u_slot_coords"]]
    assert any(abs(d - 22.0) <= 0.1 for d in slot_w), f"Missing 22.0 U-slot width in {slot_w}"
    assert any(abs(d - 39.6) <= 0.1 for d in coord_d), f"Missing 39.6 U-slot coord in {coord_d}"
    assert any(abs(d - 87.2) <= 0.1 for d in coord_d), f"Missing 87.2 U-slot coord in {coord_d}"


def test_dual_extreme_z_steps_and_heatpipe_standalone_thermal_zones():
    """Mid-level Z-step from opposite outer datum and standalone heatpipe thermal zones must work generically."""
    # Stepped plate: baseplate 0..1.5, large plateau 1.5..6.0, mid shelf 1.5..3.5 (distance from top 6.0 = 2.5!)
    b1 = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 0), 100.0, 80.0, 1.5).Shape()
    b2 = BRepPrimAPI_MakeBox(gp_Pnt(10, 10, 1.5), 60.0, 50.0, 4.5).Shape()
    b3 = BRepPrimAPI_MakeBox(gp_Pnt(72, 20, 1.5), 20.0, 30.0, 2.0).Shape()  # top at z=3.5 -> 2.5mm below z=6.0
    sh = BRepAlgoAPI_Fuse(BRepAlgoAPI_Fuse(b1, b2).Shape(), b3).Shape()
    aag = BRepAAG(sh)
    pr = extract_all_primitives(aag, shape=sh)
    dc = extract_datum_coordinates(aag, pr["cylinders"], pr["hole_patterns"])
    z_vals = [round(z["distance"], 2) for z in dc["z_steps"]]
    assert any(abs(v - 2.5) <= 0.1 for v in z_vals), f"Missing opposite-datum Z-step 2.5 in {z_vals}"

    # Standalone heatpipe thermal zone snapping with synthetic spine & reference metadata
    syn_spine = {
        "segments": [
            {"segment_index": 1, "kind": "ROUND_TUBE", "length": 100.0, "radius": 4.0, "p_start": (0, 0, 0), "p_end": (0, 0, 100), "axis_dir": (0, 0, 1)},
            {"segment_index": 2, "kind": "FLATTENED_TUBE", "length": 65.0, "thickness": 6.0, "p_start": (20, 0, 100), "p_end": (85, 0, 100), "axis_dir": (1, 0, 0)},
        ],
        "end_roles": {
            "dead_end": {"point_3d": [85.0, 0.0, 100.0], "outward_dir": [1.0, 0.0, 0.0], "inward_dir": [-1.0, 0.0, 0.0], "segment_index": 2, "taper_shoulder_mm": 11.5},
            "datum_end": {"point_3d": [0.0, 0.0, 0.0], "outward_dir": [0.0, 0.0, -1.0], "inward_dir": [0.0, 0.0, 1.0], "segment_index": 1},
        },
    }
    ref_meta = {
        "cases": [
            {"raw_text": "<>加熱區", "nominal_value": 30.0, "view_type": "front"},
            {"raw_text": "80散熱區", "nominal_value": 80.0, "view_type": "front"},
            {"raw_text": "", "nominal_value": 25.0, "view_type": "front"},
            {"raw_text": "", "nominal_value": 30.0, "view_type": "front"},
        ],
        "process_callouts": [{"text": "QIN : 38W"}],
    }
    tz = extract_heatpipe_thermal_zones(aag, syn_spine, reference_drawing=ref_meta)
    assert tz is not None
    assert tz["heating_zone"]["length_mm"] == 30.0
    assert tz["heating_zone"]["qin_text"] == "QIN : 38W"
    assert tz["cooling_zone"]["length_mm"] == 80.0
    assert len(tz["thermocouples"]) == 2
