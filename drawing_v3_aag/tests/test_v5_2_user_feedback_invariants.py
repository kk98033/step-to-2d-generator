from __future__ import annotations

import pathlib

from drawing_v3_aag.engine.iso_layout_v5 import layout_full_notes_v5, layout_viewports_iso_cross_v5
from drawing_v3_aag.engine.v3_main import _resolve_gt_orientation


def test_resolve_gt_orientation_infers_horizontal_bottom_flange_thickness() -> None:
    case = {
        "dim_type": "LINEAR",
        "dimension_category": "LINEAR",
        "dim_orientation": "",
        "placement_side": "BOTTOM",
        "feature_role": "wall_thickness",
        "geometry_2d": {},
    }
    assert _resolve_gt_orientation(case) == "LINEAR-H"


def test_layout_full_notes_v5_compact_width_for_dense_notes() -> None:
    notes = [f"測試工程備註條目編號 {i}：表面處理與尺寸檢驗規範需符合 RoHS2.0 與標準製程要求。" for i in range(1, 17)]
    plan = layout_full_notes_v5(notes)
    assert plan["rendered_note_count"] == 16
    box = plan["avoid_box"]
    assert box is not None
    # Dense >=10 notes stay compact (<= 90mm right edge) so 5-view sheets can upscale cleanly
    assert box[2] <= 90.0


def test_iso_layout_v5_supports_gt_adjacent_vertical_section_ordering() -> None:
    # 5-view layout: LEFT + FRONT (+BOTTOM) + SECTION + BACK
    vnames = ["front", "back", "bottom", "left", "section"]
    sizes = [(105.0, 95.0), (105.0, 95.0), (95.0, 42.0), (22.0, 62.0), (34.0, 82.0)]
    notes_box = (10.0, 200.0, 78.0, 287.0)
    avoid = [(227.0, 10.0, 410.0, 48.0), (250.0, 269.0, 410.0, 287.0)]
    res = layout_viewports_iso_cross_v5(
        sizes,
        vnames,
        zone_x0=12.0,
        zone_y0=16.0,
        zone_x1=408.0,
        zone_y1=285.0,
        notes_box=notes_box,
        avoid_boxes=avoid,
        section_orientation="VERTICAL",
        section_view_direction="-X",
    )
    assert res is not None
    strat, centers = res
    assert strat == "ISO_3RD_ANGLE_CROSS"
    assert len(centers) == 5


def test_v3_renderer_monochrome_multi_solid_and_integrity() -> None:
    vr_path = pathlib.Path(__file__).resolve().parents[1] / "engine" / "v3_renderer.py"
    txt = vr_path.read_text(encoding="utf-8")
    assert "truncated for diff preview" not in txt
    assert '"VISIBLE_SOLID_1": "#ffffff"' in txt
    assert '"VISIBLE_SOLID_1": "#00e5ff"' not in txt


def test_draw_cpk_symbol_badge_renders_without_unpack_error() -> None:
    import ezdxf
    from drawing_v3_aag.engine.v3_renderer import _draw_cpk_symbol_badge

    doc = ezdxf.new("R2010")
    doc.layers.add("CPK_SYMBOL")
    msp = doc.modelspace()
    ents = _draw_cpk_symbol_badge(
        msp,
        (10.0, 20.0, 22.0, 24.0),
        "(18)",
        paper_scale=0.5,
        occupied_text_boxes=[(10.0, 20.0, 22.0, 24.0)],
        part_bbox=(0.0, 0.0, 80.0, 15.0),
    )
    assert len(ents) >= 2

