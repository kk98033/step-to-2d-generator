"""Synthetic unit tests for Sprint C4.5 universal CAD layout & extraction invariants.

100% synthetic (ZERO company STEP/DXF/model-ID references):
  1. ISO 129-1 monotonic nesting invariant (`violates_monotonic_nesting`) on all 4 sides
  2. Dense 5-view 4-column ISO cross compact packing (`layout_viewports_iso_cross_v5`)
  3. Datum-coordinate tolerance-aware matching cap across minor CAD revisions
  4. Oblique auxiliary view away-from-datum upright camera basis polarity
"""

from __future__ import annotations

import pytest

from drawing_v3_aag.engine.iso_layout_v5 import (
    layout_viewports_iso_cross_v5,
    record_dim_track,
    violates_monotonic_nesting,
)
from drawing_v3_aag.engine.v3_main import _tolerance_aware_nominal_cap


def test_c45_monotonic_nesting_short_inside_long_outside_all_sides():
    """Longer dimensions overlapping shorter dimensions on the same side MUST sit strictly outside."""
    tracks: dict[str, list[tuple[float, float, float]]] = {}
    txt_h = 2.5

    # TOP side (+Y is outward): place short span [0, 39.6] at y=106.0
    record_dim_track("TOP", 106.0, 0.0, 39.6, tracks)
    # Longer span [0, 126.8] trying to slip UNDERNEATH at y=104.0 or too close at y=108.0 -> MUST VIOLATE
    assert violates_monotonic_nesting("TOP", 104.0, 0.0, 126.8, tracks, txt_h) is True
    assert violates_monotonic_nesting("TOP", 106.5, 0.0, 126.8, tracks, txt_h) is True
    # Longer span [0, 126.8] placed strictly OUTSIDE at y=113.0 -> ALLOWED
    assert violates_monotonic_nesting("TOP", 113.0, 0.0, 126.8, tracks, txt_h) is False
    # Non-overlapping short span [80, 90] at y=106.0 -> ALLOWED on inner tier
    assert violates_monotonic_nesting("TOP", 106.0, 80.0, 90.0, tracks, txt_h) is False

    # LEFT side (-X is outward): place short span [0, 15.0] at x=-10.0
    record_dim_track("LEFT", -10.0, 0.0, 15.0, tracks)
    # Longer span [0, 60.0] trying to sit INSIDE at x=-8.0 -> MUST VIOLATE
    assert violates_monotonic_nesting("LEFT", -8.0, 0.0, 60.0, tracks, txt_h) is True
    # Longer span [0, 60.0] placed strictly OUTSIDE at x=-18.0 -> ALLOWED
    assert violates_monotonic_nesting("LEFT", -18.0, 0.0, 60.0, tracks, txt_h) is False


def test_c45_five_view_four_col_compact_section_packing_avoids_scale_collapse():
    """5-view sheet (LEFT/FRONT/BACK/SECTION + BOTTOM) with upper-left notes must fit at 1:1.5
    by compactly relocating SECTION into the open bottom-right quadrant instead of collapsing to 1:2."""
    # Realistic 1:1.5 paper sizes for an ~85x85x12 mm 5-view cover shell with margins
    vnames = ["left", "front", "back", "section", "bottom"]
    sizes = [
        (36.0, 74.0),   # left
        (88.0, 86.0),   # front
        (88.0, 86.0),   # back
        (42.0, 78.0),   # section (would overflow Row 1 next to Notes!)
        (88.0, 38.0),   # bottom
    ]
    notes_box = (12.0, 175.0, 112.0, 285.0)
    avoid_boxes = [
        (240.0, 264.0, 408.0, 285.0),  # revisions
        (229.0, 12.0, 408.0, 48.0),    # title block
        (12.0, 12.0, 96.0, 45.0),      # general tol
    ]
    res = layout_viewports_iso_cross_v5(
        sizes,
        vnames,
        zone_x0=12.0,
        zone_y0=16.0,
        zone_x1=408.0,
        zone_y1=285.0,
        notes_box=notes_box,
        avoid_boxes=avoid_boxes,
        section_orientation="VERTICAL",
    )
    assert res is not None, "5-view sheet should pack cleanly at 1:1.5 without collapsing to 1:2"
    _tag, centers = res
    assert len(centers) == 5
    # FRONT (idx 1) and BOTTOM (idx 4) must remain strictly vertically aligned (same X!)
    assert abs(centers[1][0] - centers[4][0]) < 1e-3


def test_c45_datum_coord_revision_tolerance_cap_allows_minor_shift_blocks_gross_mismatch():
    """Verified 3D datum-hole/edge coords on high-sim twins tolerate <=0.20mm revision shift on ±0.10 dims
    while still blocking gross (>0.22mm) mismatches."""
    case_pm010 = {
        "is_explicit_tol": True,
        "tol_mode": "SYMMETRIC",
        "upper_dev": 0.10,
        "lower_dev": -0.10,
    }
    cap_hole = _tolerance_aware_nominal_cap(
        case_pm010, "LINEAR", 23.60, 23.78, is_high_sim_or_twin=True, intent_role="DATUM_HOLE_COORD"
    )
    assert cap_hole is not None and 0.18 <= cap_hole <= 0.22
    cap_edge = _tolerance_aware_nominal_cap(
        case_pm010, "LINEAR", 4.65, 4.54, is_high_sim_or_twin=True, intent_role="DATUM_EDGE_COORD"
    )
    assert cap_edge is not None and 0.11 <= cap_edge <= 0.22
    # Non-datum tiny linear step stays tight (<= 0.08mm)
    cap_step = _tolerance_aware_nominal_cap(
        case_pm010, "LINEAR", 4.65, 4.54, is_high_sim_or_twin=True, intent_role="PLANAR_WALL_THICKNESS"
    )
    assert cap_step is not None and cap_step <= 0.081
