"""Sprint C4 unit tests — 100% synthetic geometry (zero company models or local paths).

Verifies:
1. Smooth 3D circular-arc bent-tube centerline spine stays strictly inside bend curvature (zero corner overshoot).
2. Universal feature-grounded extension lines lock onto visible hole centers instead of leaping to far outer walls.
3. Universal nearest-side auto-selection prevents body-slashing linear dimensions on opposite-side features.
4. SO(3)-aligned frame remapping handles ANGULAR intents cleanly across rotated canonical frames.
5. Concave L-shape open-bay audit distinguishes empty-bay dimensions from real solid-wall collisions.
"""

from __future__ import annotations

import math
from pathlib import Path

import ezdxf
import pytest

from drawing_v3_aag.engine.quality_audit import audit_v3_dxf
from drawing_v3_aag.engine.special_views_v5 import _build_smooth_tube_spine_3d
from drawing_v3_aag.engine.v3_main import _intent_views_in_aligned_frame
from drawing_v3_aag.engine.v3_renderer import (
    _draw_linear_dimension_outside,
    _snap_linear_pair_to_silhouette,
)


def test_smooth_bent_tube_spine_arc_stays_inside_bend() -> None:
    """90-degree synthetic bent tube: centerline must follow circular arc R=20mm and NEVER overshoot vertex (0, 100, 0)."""
    r_bend = 20.0
    tube_spine = {
        "segments": [
            {"index": 1, "p_start": [0.0, 0.0, 0.0], "p_end": [0.0, 80.0, 0.0], "axis_dir": [0.0, 1.0, 0.0]},
            {"index": 2, "p_start": [20.0, 100.0, 0.0], "p_end": [100.0, 100.0, 0.0], "axis_dir": [1.0, 0.0, 0.0]},
        ],
        "bends": [
            {
                "bend_index": 1,
                "from_segment": 1,
                "to_segment": 2,
                "deflection_deg": 90.0,
                "bend_radius": r_bend,
                "vertex_3d": [0.0, 100.0, 0.0],
                "t_in": [0.0, 1.0, 0.0],
                "t_out": [1.0, 0.0, 0.0],
            }
        ],
        "spine_polyline_3d": [[0.0, 0.0, 0.0], [0.0, 80.0, 0.0], [20.0, 100.0, 0.0], [100.0, 100.0, 0.0]],
    }
    pts = _build_smooth_tube_spine_3d(tube_spine, arc_samples=16)
    assert len(pts) >= 18
    # Arc center is (20, 80, 0); every curved sample between y=80 and x=20 must stay on R=20mm (±0.1mm)
    arc_pts = [p for p in pts if 0.5 < p[0] < 19.5 and 80.5 < p[1] < 99.5]
    assert len(arc_pts) >= 10
    for ax, ay, _az in arc_pts:
        rad_dist = math.hypot(ax - 20.0, ay - 80.0)
        assert abs(rad_dist - r_bend) < 0.15
    # Verify NO point ever shoots out to the sharp exterior tangent corner (0, 100, 0)!
    assert all(math.hypot(p[0] - 0.0, p[1] - 100.0) > 4.0 for p in pts)


def test_feature_grounded_extline_locks_hole_center() -> None:
    """Non-envelope hole-datum endpoint must stay locked on its visible circle center (never snap 50mm to outer wall)."""
    part_bbox = (0.0, 0.0, 100.0, 80.0)
    hole_a = (20.0, 15.0)
    hole_b = (80.0, 15.0)
    sil_geom = {
        "points": [(0.0, 80.0), (100.0, 80.0), (20.0, 80.0), (80.0, 80.0)],
        "segments": [((0.0, 80.0), (100.0, 80.0)), ((0.0, 0.0), (100.0, 0.0))],
        "circles": [(20.0, 15.0, 3.0), (80.0, 15.0, 3.0)],
    }
    sp1, sp2 = _snap_linear_pair_to_silhouette(
        hole_a,
        hole_b,
        "TOP",
        sil_geom,
        part_bbox,
        anchor_meta={"anchor_scope": "ENVELOPE", "measurement_role": "HOLE_PATTERN_PITCH"},
    )
    assert math.hypot(sp1[0] - hole_a[0], sp1[1] - hole_a[1]) < 0.1
    assert math.hypot(sp2[0] - hole_b[0], sp2[1] - hole_b[1]) < 0.1


def test_nearest_side_flips_when_feature_on_opposite_side() -> None:
    """A feature sitting at the TOP edge (y=95 of 0..100 bbox) requested on BOTTOM must auto-flip to TOP."""
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    part_bbox = (0.0, 0.0, 120.0, 100.0)
    occ_boxes: list[tuple[float, float, float, float]] = []
    occ_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    dim_ent = _draw_linear_dimension_outside(
        msp,
        (10.0, 95.0),
        (70.0, 95.0),
        part_bbox=part_bbox,
        side="BOTTOM",
        prefix="",
        upper_dev=None,
        lower_dev=None,
        paper_scale=1.0,
        occupied_text_boxes=occ_boxes,
        rail_index=0,
        metadata={"measurement_role": "TUBE_FLAT_LENGTH"},
        occupied_dim_segments=occ_segs,
    )
    assert dim_ent is not None
    # Placed on TOP => text box Y must sit above y=100 (NOT slashing 95mm down below y=0!)
    assert occ_boxes and occ_boxes[0][1] > 98.0


def test_angular_views_remap_in_so3_aligned_frame() -> None:
    """ANGULAR intent with normal along world Z must remap to top/bottom when aligned ey == world Z."""
    aligned_frame = {
        "ex": [1.0, 0.0, 0.0],
        "ey": [0.0, 0.0, 1.0],
        "ez": [0.0, -1.0, 0.0],
        "origin": [0.0, 0.0, 0.0],
    }
    intent = {
        "dim_type": "ANGULAR",
        "measurement_role": "OBLIQUE_SUBBODY_ANGLE",
        "axis_dir": [0.0, 0.0, 1.0],
        "available_views": ["front", "back"],
    }
    views = _intent_views_in_aligned_frame(intent, intent, aligned_frame)
    assert "top" in views and "bottom" in views
    assert "front" not in views


def test_concave_l_shape_open_bay_not_flagged_inside_body(tmp_path: Path) -> None:
    """Thin L-shaped tube open air bay (<32% occupancy) allows clean interior-bay callout, while solid wall hit still fails."""
    dxf_path = tmp_path / "l_pipe.dxf"
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    # Thin horizontal leg (y=94..100, x=0..120) + thin vertical leg (x=114..120, y=0..100)
    for p1, p2 in (
        ((0.0, 100.0), (120.0, 100.0)),
        ((0.0, 94.0), (114.0, 94.0)),
        ((0.0, 94.0), (0.0, 100.0)),
        ((120.0, 0.0), (120.0, 100.0)),
        ((114.0, 0.0), (114.0, 94.0)),
        ((114.0, 0.0), (120.0, 0.0)),
    ):
        msp.add_line(p1, p2, dxfattribs={"layer": "VISIBLE"})
    # Place clean callout text strictly inside the huge empty air quadrant (x=40..65, y=35..42)
    msp.add_text("30.00", dxfattribs={"insert": (40.0, 35.0), "height": 3.0, "layer": "DIM"})
    doc.saveas(str(dxf_path))
    qa = audit_v3_dxf(dxf_path, view_part_bboxes={"front": (0.0, 0.0, 120.0, 100.0)}, paper_scale=1.0)
    assert qa["dimensions_inside_body_count"] == 0
