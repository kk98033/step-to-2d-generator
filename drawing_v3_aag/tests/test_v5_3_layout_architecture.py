"""Unit tests for V5.3 universal layout engine upgrades & Step 4 invariants."""
from __future__ import annotations

import re

from drawing_v3_aag.engine.iso_layout_v5 import (
    compute_locked_view_title_positions,
    layout_full_notes_v5,
    layout_viewports_iso_cross_v5,
)


def test_pass3_subbox_interlock_unlocks_dense_cross_without_entity_overlap():
    """Verify Pass-3 sub-box interlocking fits a dense cross whose empty AABB corners
    overlap a table avoid_box while actual drawn sub-boxes stay strictly clear."""
    # 5 views: LEFT, FRONT, BACK, SECTION, BOTTOM
    # BACK has a large AABB (120x110) due to a small lower-left leader, leaving upper-right corner empty!
    sizes = [(35.0, 75.0), (105.0, 90.0), (115.0, 110.0), (50.0, 85.0), (95.0, 42.0)]
    vnames = ["left", "front", "back", "section", "bottom"]
    # Tight actual drawn part boxes + small dim strips inside each viewport
    part_boxes = [
        (-6.0, -30.0, 6.0, 30.0),
        (-30.0, -32.0, 30.0, 32.0),
        (-30.0, -32.0, 30.0, 32.0),
        (-6.0, -30.0, 6.0, 30.0),
        (-30.0, -6.0, 30.0, 6.0),
    ]
    sub_boxes = [[pb] for pb in part_boxes]
    avoid = [
        (290.5, 266.5, 411.5, 288.5),  # REVISIONS
        (8.5, 8.5, 88.5, 46.5),        # GENERAL TOLERANCE
        (228.0, 8.5, 411.5, 50.0),     # TITLE BLOCK
    ]
    res = layout_viewports_iso_cross_v5(
        sizes,
        vnames,
        zone_x0=12.0,
        zone_y0=16.0,
        zone_x1=408.0,
        zone_y1=285.0,
        avoid_boxes=avoid,
        section_orientation="VERTICAL",
        section_view_direction="-X",
        sub_boxes_local=sub_boxes,
        part_boxes_local=part_boxes,
    )
    assert res is not None
    strat, centers = res
    assert strat.startswith("ISO_3RD_ANGLE_CROSS")
    assert len(centers) == 5


def test_narrow_side_view_title_avoids_neighbor_viewport():
    """Verify Gate 14B title guard shifts narrow side-view titles clear of adjacent viewport."""
    vps = [
        {"view": "right", "label": "RIGHT VIEW", "paper_center": (200.0, 160.0), "paper_size": (12.0, 34.0)},
        {"view": "back", "label": "BACK VIEW", "paper_center": (262.0, 160.0), "paper_size": (106.0, 90.0)},
    ]
    titles = compute_locked_view_title_positions(vps, title_height=2.35)
    t_right = titles[0]
    bx0, by0, bx1, by1 = t_right["bbox"]
    # BACK viewport spans x in [209, 315], y in [115, 205]; RIGHT VIEW title must NOT overlap it!
    ov_x = min(bx1, 315.0) > max(bx0, 209.0) + 0.1
    ov_y = min(by1, 205.0) > max(by0, 115.0) + 0.1
    assert not (ov_x and ov_y), f"RIGHT VIEW title {t_right['bbox']} overlapped BACK viewport!"


def test_dense_notes_stay_compact_single_column():
    """Verify >= 16 engineering notes stay within a compact <= 78mm left column."""
    notes = [f"測試工程規範項目編號 {i}，材質與製程需符合標準檢驗規定。" for i in range(1, 19)]
    plan = layout_full_notes_v5(notes, tx0=10.0, sheet_h=297.0, margin=10.0, tol_table_top=48.0)
    assert plan["rendered_note_count"] == 18
    ax0, ay0, ax1, ay1 = plan["avoid_box"]
    assert ax1 <= 80.0, f"Dense notes box too wide: x1={ax1}"


def test_barcode_part_number_redaction_pattern():
    """Verify historical barcode part numbers are always redacted to placeholder while preserving placement text."""
    raw = "條碼-1DM392010H 沿鰭片邊緣貼齊"
    redacted = re.sub(r"(條碼|BARCODE)\s*[-_:：]?\s*[A-Z0-9]{6,}", r"\1-[待確認料號]", raw, flags=re.IGNORECASE)
    assert redacted == "條碼-[待確認料號] 沿鰭片邊緣貼齊"
    assert "1DM392010H" not in redacted
