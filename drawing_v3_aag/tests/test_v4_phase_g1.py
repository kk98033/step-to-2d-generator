"""Self-contained synthetic unit & integration tests for V4 Phase G1:
- C3-1: Recursive INSERT block expansion (nested blocks, cycle guard, frame/symbol filtering)
- C6/7-1 & C6/7-3: Paint/coating hatch vs real section disambiguation + tiny cluster pruning
- C3-5: CPK/FAI legend table exclusion from view clustering & process callouts
- Silhouette profile fingerprint per view (asymmetry, inner core density, 4x4 grid)
- C1-2 & C3-4: Dimension placement_side, clock_angle_deg, and normalized callout rel_pos/rel_tip
- SchemaStore additive migration (placement_side, clock_angle_deg) & staged Phase G1 re-index
"""

from __future__ import annotations

import math
import sqlite3
from pathlib import Path

import ezdxf

from drawing_v3_aag.historical_v3.dxf_parser_v3 import DxfParserV3
from drawing_v3_aag.historical_v3.geometry_2d_infer_v3 import Geometry2DInferV3
from drawing_v3_aag.historical_v3.schema_store import HistoricalStore
from drawing_v3_aag.tools.reindex_v4_phase_g1 import reindex_database_phase_g1


def _add_rect(msp, x0: float, y0: float, x1: float, y1: float, layer: str = "0") -> None:
    msp.add_line((x0, y0), (x1, y0), dxfattribs={"layer": layer})
    msp.add_line((x1, y0), (x1, y1), dxfattribs={"layer": layer})
    msp.add_line((x1, y1), (x0, y1), dxfattribs={"layer": layer})
    msp.add_line((x0, y1), (x0, y0), dxfattribs={"layer": layer})


def _add_basic_title_block(msp, x0: float, y0: float, x1: float, y1: float, layer: str = "FRAME") -> None:
    _add_rect(msp, x0, y0, x1, y1, layer=layer)
    w = x1 - x0
    h = y1 - y0
    msp.add_mtext("TITLE:", dxfattribs={"insert": (x0 + w * 0.55, y0 + h * 0.55), "char_height": max(0.4, h * 0.08), "layer": layer})
    msp.add_mtext("軸心零件", dxfattribs={"insert": (x0 + w * 0.72, y0 + h * 0.55), "char_height": max(0.4, h * 0.09), "layer": layer})
    msp.add_mtext("SCALE:", dxfattribs={"insert": (x0 + w * 0.55, y0 + h * 0.25), "char_height": max(0.3, h * 0.06), "layer": layer})
    msp.add_mtext("PART NO.", dxfattribs={"insert": (x0 + w * 0.25, y0 + h * 0.55), "char_height": max(0.3, h * 0.06), "layer": layer})
    msp.add_mtext("UNIT.", dxfattribs={"insert": (x0 + w * 0.55, y0 + h * 0.40), "char_height": max(0.3, h * 0.06), "layer": layer})


def _build_synthetic_shaft_with_insert_and_legend(path: Path) -> Path:
    """Synthetic shaft inside nested INSERT blocks + CPK/FAI legend table + real process callouts."""
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()

    # Outer sheet border on layer '0' (50 x 36 mm scale sheet) + standard sheet margin zone texts
    _add_rect(msp, 400.0, 118.0, 450.0, 154.0, layer="0")
    msp.add_mtext("A", dxfattribs={"insert": (400.4, 136.0), "char_height": 0.3, "layer": "0"})
    msp.add_mtext("A", dxfattribs={"insert": (449.5, 136.0), "char_height": 0.3, "layer": "0"})
    msp.add_mtext("1", dxfattribs={"insert": (448.0, 118.5), "char_height": 0.3, "layer": "0"})
    msp.add_mtext("8", dxfattribs={"insert": (401.0, 153.2), "char_height": 0.3, "layer": "0"})
    _add_basic_title_block(msp, 424.0, 119.0, 449.0, 127.0, layer="0")

    # Sheet-spanning border block (>85% of sheet) — MUST be skipped
    blk_frame = doc.blocks.new("CUSTOM_WRAP_B1")
    _add_rect(blk_frame, 400.5, 118.5, 449.5, 153.5, layer="0")
    blk_frame.add_line((400.5, 127.0), (449.5, 127.0), dxfattribs={"layer": "0"})
    msp.add_blockref("CUSTOM_WRAP_B1", (0.0, 0.0), dxfattribs={"layer": "0"})

    # Tiny 2-entity symbol block — MUST be skipped
    blk_sym = doc.blocks.new("A$TINY_SYM")
    blk_sym.add_circle((0.0, 0.0), radius=0.6, dxfattribs={"layer": "0"})
    blk_sym.add_mtext("A", dxfattribs={"insert": (0.0, 0.0), "char_height": 0.4, "layer": "0"})
    msp.add_blockref("A$TINY_SYM", (405.0, 149.0), dxfattribs={"layer": "0"})

    # Nested shaft block (depth 2) on layer '尺寸線' with model entities on part layer 'PART_BODY'
    # Shaft spans x=408.0..429.4 (w=21.40), y=141.0..144.0 (h=3.00), with extra detail on right end
    blk_inner = doc.blocks.new("A$SHAFT_INNER")
    # Main shaft body lines
    blk_inner.add_line((0.0, 0.0), (21.4, 0.0), dxfattribs={"layer": "PART_BODY"})
    blk_inner.add_line((0.0, 3.0), (21.4, 3.0), dxfattribs={"layer": "PART_BODY"})
    blk_inner.add_line((0.0, 0.0), (0.0, 3.0), dxfattribs={"layer": "PART_BODY"})
    blk_inner.add_line((21.4, 0.0), (21.4, 3.0), dxfattribs={"layer": "PART_BODY"})
    # Left groove shoulder
    blk_inner.add_line((3.1, 0.0), (3.1, 3.0), dxfattribs={"layer": "PART_BODY"})
    # Right end dense grooves & taper steps (creates measurable right-side asymmetry)
    for rx in (18.5, 19.3, 19.9, 20.5, 21.0):
        blk_inner.add_line((rx, 0.0), (rx, 3.0), dxfattribs={"layer": "PART_BODY"})
    blk_inner.add_arc((20.2, 0.2), radius=0.2, start_angle=0.0, end_angle=90.0, dxfattribs={"layer": "PART_BODY"})
    blk_inner.add_arc((20.2, 2.8), radius=0.2, start_angle=270.0, end_angle=360.0, dxfattribs={"layer": "PART_BODY"})

    blk_outer = doc.blocks.new("A$SHAFT_OUTER")
    blk_outer.add_blockref("A$SHAFT_INNER", (0.0, 0.0), dxfattribs={"layer": "PART_BODY"})
    msp.add_blockref("A$SHAFT_OUTER", (408.0, 141.0), dxfattribs={"layer": "尺寸線"})

    # Cyclic block pair — MUST NOT hang or crash
    blk_c1 = doc.blocks.new("CYC_BLOCK_1")
    blk_c2 = doc.blocks.new("CYC_BLOCK_2")
    blk_c1.add_line((0.0, 0.0), (1.0, 0.0), dxfattribs={"layer": "0"})
    blk_c1.add_blockref("CYC_BLOCK_2", (0.0, 0.0))
    blk_c2.add_line((0.0, 0.0), (0.0, 1.0), dxfattribs={"layer": "0"})
    blk_c2.add_blockref("CYC_BLOCK_1", (0.0, 0.0))
    msp.add_blockref("CYC_BLOCK_1", (403.0, 150.0), dxfattribs={"layer": "0"})

    # CPK / FAI Legend Table right above Title Block (x=435..445, y=128..131.5)
    for ly in (128.4, 129.3, 130.2, 131.3):
        msp.add_line((435.0, ly), (445.0, ly), dxfattribs={"layer": "0"})
    msp.add_mtext("量測點", dxfattribs={"insert": (435.2, 130.8), "char_height": 0.35, "layer": "0"})
    msp.add_mtext("FAI量測", dxfattribs={"insert": (437.3, 130.8), "char_height": 0.35, "layer": "0"})
    msp.add_mtext("CPK", dxfattribs={"insert": (439.5, 130.8), "char_height": 0.35, "layer": "0"})
    msp.add_mtext("主要尺寸", dxfattribs={"insert": (441.0, 131.1), "char_height": 0.35, "layer": "0"})
    msp.add_mtext("次要尺寸", dxfattribs={"insert": (443.0, 131.1), "char_height": 0.35, "layer": "0"})
    for idx_r, ch_lbl in enumerate(("A", "B", "C", "D")):
        ry = 129.8 - idx_r * 0.85
        msp.add_mtext(ch_lbl, dxfattribs={"insert": (436.0, ry), "char_height": 0.32, "layer": "0"})
        msp.add_mtext("V", dxfattribs={"insert": (437.8, ry), "char_height": 0.32, "layer": "0"})

    # Real process callouts with leaders pointing to the shaft
    msp.add_leader([(412.0, 144.0), (414.0, 148.0)], dxfattribs={"layer": "DIM"})
    msp.add_mtext("Ra0.08S", dxfattribs={"insert": (414.2, 148.0), "char_height": 0.6, "layer": "DIM"})
    msp.add_leader([(428.0, 144.0), (426.0, 149.0)], dxfattribs={"layer": "DIM"})
    msp.add_mtext("NO BURR", dxfattribs={"insert": (426.2, 149.0), "char_height": 0.6, "layer": "DIM"})
    msp.add_leader([(419.0, 144.0), (418.0, 150.5)], dxfattribs={"layer": "DIM"})
    msp.add_mtext("15°~30° 斜壓花 P0.5", dxfattribs={"insert": (418.2, 150.5), "char_height": 0.6, "layer": "DIM"})

    # Dimensions on the shaft (TOP, BOTTOM, LEFT, RIGHT)
    d_len = msp.add_linear_dim(base=(418.7, 136.5), p1=(408.0, 141.0), p2=(429.4, 141.0), angle=0.0, override={"dimtxt": 0.8})
    d_len.render()
    d_step = msp.add_linear_dim(base=(409.5, 146.5), p1=(408.0, 144.0), p2=(411.1, 144.0), angle=0.0, override={"dimtxt": 0.8})
    d_step.render()
    d_od_l = msp.add_linear_dim(base=(404.5, 142.5), p1=(408.0, 141.0), p2=(408.0, 144.0), angle=90.0, text="%%C<>", override={"dimtxt": 0.8})
    d_od_l.render()
    d_od_r = msp.add_linear_dim(base=(433.5, 142.5), p1=(429.4, 141.0), p2=(429.4, 144.0), angle=90.0, text="%%C<>", override={"dimtxt": 0.8})
    d_od_r.render()

    doc.saveas(str(path))
    return path


def _build_synthetic_coated_cover_dxf(path: Path) -> Path:
    """Stamped cover: 94.8 x 76.7 flat face with green/DIM paint hatch + thin right side profile."""
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()

    _add_rect(msp, 200.0, 30.0, 520.0, 240.0, layer="圖框")
    _add_basic_title_block(msp, 390.0, 35.0, 515.0, 82.0, layer="圖框")

    # Main flat front view (94.8 x 76.7)
    _add_rect(msp, 300.0, 95.0, 394.8, 171.7, layer="0")
    msp.add_circle((347.4, 133.3), radius=21.0, dxfattribs={"layer": "0"})
    # Cosmetic coating hatch on DIM layer (green ACI color=3) + coating callout
    h = msp.add_hatch(dxfattribs={"layer": "DIM", "color": 3})
    h.set_pattern_fill("ANSI31", scale=2.0)
    h.paths.add_polyline_path([(302.0, 97.0), (392.8, 97.0), (392.8, 169.7), (302.0, 169.7)], is_closed=True)
    msp.add_leader([(388.0, 102.0), (402.0, 90.0)], dxfattribs={"layer": "DIM"})
    msp.add_mtext("單面黑色烤漆(無鹵)", dxfattribs={"insert": (403.0, 89.0), "char_height": 2.5, "layer": "DIM"})

    # Thin right side profile (2.4 x 76.7)
    _add_rect(msp, 450.0, 95.0, 452.4, 171.7, layer="0")
    msp.add_line((451.2, 95.0), (451.2, 171.7), dxfattribs={"layer": "0"})

    # Dimensions
    d1 = msp.add_linear_dim(base=(347.4, 80.0), p1=(300.0, 95.0), p2=(394.8, 95.0), angle=0.0, override={"dimtxt": 3.0})
    d1.render()
    d2 = msp.add_linear_dim(base=(451.2, 184.0), p1=(450.0, 171.7), p2=(452.4, 171.7), angle=0.0, override={"dimtxt": 3.0})
    d2.render()

    doc.saveas(str(path))
    return path


def _build_synthetic_coated_dish_with_section_and_shards(path: Path) -> Path:
    """Stamped dish: front & back coated 69.1 x 69.6 faces + thin right + bottom Section E-E + tiny shards."""
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()

    _add_rect(msp, -100.0, 0.0, 250.0, 250.0, layer="圖框")
    _add_basic_title_block(msp, 95.0, 5.0, 245.0, 60.0, layer="圖框")

    # View 1: FRONT flat face [-26.7..42.4, 95.7..165.3] (69.1 x 69.6) with DIM paint hatch
    _add_rect(msp, -26.7, 95.7, 42.4, 165.3, layer="0")
    msp.add_circle((7.85, 130.5), radius=21.0, dxfattribs={"layer": "0"})
    hf = msp.add_hatch(dxfattribs={"layer": "DIM", "color": 256})
    hf.set_pattern_fill("ANSI31", scale=2.0)
    hf.paths.add_polyline_path([(-26.0, 96.0), (42.0, 96.0), (42.0, 165.0), (-26.0, 165.0)], is_closed=True)
    msp.add_mtext("單面黑色烤漆(無鹵)", dxfattribs={"insert": (-34.0, 152.0), "char_height": 2.5, "layer": "DIM"})

    # View 2: Thin RIGHT profile [93.0..94.7, 95.7..165.3] (1.7 x 69.6)
    _add_rect(msp, 93.0, 95.7, 94.7, 165.3, layer="0")
    msp.add_line((93.85, 95.7), (93.85, 165.3), dxfattribs={"layer": "0"})

    # View 3: BACK flat face [126.8..195.9, 95.7..165.3] (69.1 x 69.6) with DIM paint hatch
    _add_rect(msp, 126.8, 95.7, 195.9, 165.3, layer="0")
    msp.add_circle((161.35, 130.5), radius=21.0, dxfattribs={"layer": "0"})
    hb = msp.add_hatch(dxfattribs={"layer": "DIM", "color": 256})
    hb.set_pattern_fill("ANSI31", scale=2.0)
    hb.paths.add_polyline_path([(150.0, 120.0), (180.0, 120.0), (180.0, 145.0), (150.0, 145.0)], is_closed=True)

    # View 4: TRUE Section E-E below front (2 solid islands across a center hole bridged by ONE layer='0' hatch)
    _add_rect(msp, -26.7, 31.5, -14.0, 33.0, layer="0")
    _add_rect(msp, 28.0, 31.5, 42.4, 33.0, layer="0")
    hs = msp.add_hatch(dxfattribs={"layer": "0", "color": 2})
    hs.set_pattern_fill("ANSI31", scale=0.8)
    hs.paths.add_polyline_path([(-26.7, 31.5), (-14.0, 31.5), (-14.0, 33.0), (-26.7, 33.0)], is_closed=True)
    hs.paths.add_polyline_path([(28.0, 31.5), (42.4, 31.5), (42.4, 33.0), (28.0, 33.0)], is_closed=True)
    msp.add_text("Section E-E", dxfattribs={"insert": (-5.0, 21.0), "height": 3.0, "layer": "SECTION"})

    # 3 stray tiny 3-4 mm hatched artifact shards with ZERO attached dimensions — MUST be pruned
    for sx in (-70.0, -55.0, -40.0):
        _add_rect(msp, sx, 60.0, sx + 3.5, 61.5, layer="0")
        h_tiny = msp.add_hatch(dxfattribs={"layer": "0"})
        h_tiny.set_pattern_fill("ANSI31", scale=0.5)
        h_tiny.paths.add_polyline_path([(sx, 60.0), (sx + 3.5, 60.0), (sx + 3.5, 61.5), (sx, 61.5)], is_closed=True)

    # Dimensions on front, back, section
    d_f = msp.add_linear_dim(base=(7.8, 78.0), p1=(-26.7, 95.7), p2=(42.4, 95.7), angle=0.0, override={"dimtxt": 3.0})
    d_f.render()
    d_s = msp.add_linear_dim(base=(-36.0, 32.2), p1=(-26.7, 31.5), p2=(-26.7, 33.0), angle=90.0, override={"dimtxt": 2.5})
    d_s.render()
    d_b = msp.add_diameter_dim(center=(161.35, 130.5), radius=21.0, angle=35.0, override={"dimtxt": 3.0})
    d_b.render()

    doc.saveas(str(path))
    return path


def test_c3_1_recursive_insert_expansion_and_legend_exclusion(tmp_path: Path):
    dxf_path = _build_synthetic_shaft_with_insert_and_legend(tmp_path / "syn_shaft_insert.dxf")
    parser = DxfParserV3()
    doc, ctx, dims = parser.parse_file(str(dxf_path))
    infer = Geometry2DInferV3(doc.modelspace(), ctx, dims)
    topo = infer.get_view_topology()

    # Legend table detected & excluded from view clustering and process_callouts
    assert ctx.legend_table_bbox is not None
    assert topo["view_count"] == 1
    v0 = topo["views"][0]
    assert v0["view_type"] == "front"
    assert abs(v0["width"] - 21.4) <= 0.1
    assert abs(v0["height"] - 3.0) <= 0.1

    # All dims route to the single front view with valid placement_side
    results = [infer.infer_dimension(d, dims) for d in dims]
    assert all(r["view_type"] == "front" for r in results)
    sides_by_nom = {round(d.nominal_value, 1): r["placement_side"] for d, r in zip(dims, results)}
    assert sides_by_nom[21.4] == "BOTTOM"
    assert sides_by_nom[3.1] == "TOP"
    # Two Ø3.0 dims: left & right
    od_sides = sorted(r["placement_side"] for d, r in zip(dims, results) if abs(d.nominal_value - 3.0) < 0.1)
    assert od_sides == ["LEFT", "RIGHT"]

    # Process callouts: legend terms excluded, real callouts kept with rel_pos & rel_tip
    callout_texts = {c["text"] for c in ctx.process_callouts}
    for forbidden in ("主要尺寸", "次要尺寸", "CPK", "FAI量測", "量測點"):
        assert forbidden not in callout_texts
    assert {"Ra0.08S", "NO BURR", "15°~30° 斜壓花 P0.5"} <= callout_texts
    for c in ctx.process_callouts:
        assert c["view_type"] == "front"
        assert isinstance(c.get("rel_pos"), list) and len(c["rel_pos"]) == 2
        assert isinstance(c.get("rel_tip"), list) and len(c["rel_tip"]) == 2

    # Silhouette profile captures right-end groove/step asymmetry
    sp = v0["silhouette_profile"]
    assert abs(sp["aspect"] - (21.4 / 3.0)) < 0.05
    assert sp["has_outer_circle"] is False
    assert sp["x_centroid_norm"] > 0.55
    assert sp["left_half_density_ratio"] < 0.45
    assert len(sp["grid_4x4"]) == 16
    assert abs(sum(sp["grid_4x4"]) - 1.0) < 0.01


def test_c6_7_paint_hatch_disambiguation_and_tiny_cluster_pruning(tmp_path: Path):
    # Case 1: Stamped cover with green/DIM paint hatch -> front + right (2 clean views, NO section)
    cover_path = _build_synthetic_coated_cover_dxf(tmp_path / "syn_coated_cover.dxf")
    doc1, ctx1, dims1 = DxfParserV3().parse_file(str(cover_path))
    inf1 = Geometry2DInferV3(doc1.modelspace(), ctx1, dims1)
    topo1 = inf1.get_view_topology()

    assert topo1["view_count"] == 2
    assert topo1["has_front"] is True
    assert topo1["has_right"] is True
    assert topo1["has_section"] is False
    v_front = next(v for v in topo1["views"] if v["view_type"] == "front")
    v_right = next(v for v in topo1["views"] if v["view_type"] == "right")
    assert v_front["width"] > 90.0 and v_front["is_section"] is False
    assert v_right["width"] < 5.0 and v_right["height"] > 70.0

    # Case 2: Double-sided coated dish + Section E-E + 3 stray tiny shards -> 4 clean views
    dish_path = _build_synthetic_coated_dish_with_section_and_shards(tmp_path / "syn_coated_dish.dxf")
    doc2, ctx2, dims2 = DxfParserV3().parse_file(str(dish_path))
    inf2 = Geometry2DInferV3(doc2.modelspace(), ctx2, dims2)
    topo2 = inf2.get_view_topology()

    assert topo2["view_count"] == 4
    vtypes2 = sorted(v["view_type"] for v in topo2["views"])
    assert vtypes2 == ["back", "front", "right", "section"]
    sec_views = [v for v in topo2["views"] if v["is_section"]]
    assert len(sec_views) == 1
    assert sec_views[0]["width"] > 60.0 and sec_views[0]["height"] < 4.0


def test_silhouette_profile_dome_front_vs_busy_hub_back_and_clock_angles(tmp_path: Path):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()

    # Smooth circular FRONT view (center=(100, 100), R=50): only outer ring + 1 small center dot
    msp.add_circle((100.0, 100.0), radius=50.0, dxfattribs={"layer": "0"})
    msp.add_circle((100.0, 100.0), radius=46.0, dxfattribs={"layer": "0"})
    msp.add_line((50.0, 100.0), (54.0, 100.0), dxfattribs={"layer": "0"})

    # Busy open-hub BACK view (center=(260, 100), R=50): outer ring + dense internal hub rings & radial ribs
    msp.add_circle((260.0, 100.0), radius=50.0, dxfattribs={"layer": "0"})
    for r in (24.0, 18.0, 14.0, 10.0, 6.0):
        msp.add_circle((260.0, 100.0), radius=r, dxfattribs={"layer": "0"})
    for deg in range(0, 360, 30):
        rad = math.radians(deg)
        msp.add_line(
            (260.0 + 6.0 * math.cos(rad), 100.0 + 6.0 * math.sin(rad)),
            (260.0 + 24.0 * math.cos(rad), 100.0 + 24.0 * math.sin(rad)),
            dxfattribs={"layer": "0"},
        )

    # Diameter & Radius dimensions at known clock angles on FRONT view (center=(100, 100))
    d_ur = msp.add_diameter_dim(center=(100.0, 100.0), radius=50.0, angle=45.0, override={"dimtxt": 3.5})
    d_ur.render()
    # Explicitly place text_midpoint at exact 45° (upper-right) and 225° (lower-left)
    d_ur.dimension.dxf.text_midpoint = (145.0, 145.0)
    d_ll = msp.add_radius_dim(center=(100.0, 100.0), radius=46.0, angle=225.0, override={"dimtxt": 3.5})
    d_ll.render()
    d_ll.dimension.dxf.text_midpoint = (55.0, 55.0)

    # Small DETAIL view (5x5) explicitly labeled DETAIL A — MUST NOT be pruned!
    _add_rect(msp, 100.0, 20.0, 105.0, 25.0, layer="0")
    msp.add_text("DETAIL A", dxfattribs={"insert": (100.0, 15.0), "height": 2.5, "layer": "NOTES"})

    p = tmp_path / "syn_silhouette_clock.dxf"
    doc.saveas(str(p))

    doc_r, ctx, dims = DxfParserV3().parse_file(str(p))
    inf = Geometry2DInferV3(doc_r.modelspace(), ctx, dims)
    topo = inf.get_view_topology()

    assert topo["view_count"] == 3
    by_type = {v["view_type"]: v for v in topo["views"]}
    assert "detail" in by_type

    sp_smooth = min((v for v in topo["views"] if v["view_type"] != "detail"), key=lambda v: v["geom_count"])["silhouette_profile"]
    sp_busy = max((v for v in topo["views"] if v["view_type"] != "detail"), key=lambda v: v["geom_count"])["silhouette_profile"]
    assert sp_smooth["has_outer_circle"] is True
    assert sp_busy["has_outer_circle"] is True
    assert sp_busy["inner_core_density_ratio"] > sp_smooth["inner_core_density_ratio"] + 0.30
    assert len(sp_busy["grid_4x4"]) == 16 and abs(sum(sp_busy["grid_4x4"]) - 1.0) < 0.01

    # Verify exact clock_angle_deg for diameter (~45°) & radius (~225°)
    inferred = [inf.infer_dimension(d, dims) for d in dims]
    angles = sorted(r["clock_angle_deg"] for r in inferred)
    assert abs(angles[0] - 45.0) <= 1.0
    assert abs(angles[1] - 225.0) <= 1.0
    assert all(r["placement_side"] in ("TOP", "BOTTOM", "LEFT", "RIGHT") for r in inferred)


def test_schema_store_g1_migration_upsert_and_staged_reindex(tmp_path: Path):
    dxf_path = _build_synthetic_shaft_with_insert_and_legend(tmp_path / "syn_shaft_db.dxf")
    db_path = tmp_path / "pre_g1.db"

    # Build a pre-G1 DB missing placement_side and clock_angle_deg, plus extra BOM/notes tables
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE drawings (
            drawing_file TEXT PRIMARY KEY,
            dxf_path TEXT,
            step_path TEXT,
            svg_path TEXT,
            part_number TEXT,
            title_raw TEXT,
            drawing_domain TEXT DEFAULT 'CORE_MECHANICAL',
            drawing_domain_reason TEXT DEFAULT '',
            part_family TEXT,
            part_family_confidence REAL DEFAULT 0.9,
            material_raw TEXT,
            material_process TEXT,
            drawn_by TEXT,
            has_cpk_notes INTEGER DEFAULT 0,
            view_count INTEGER DEFAULT 2,
            dim_count INTEGER DEFAULT 4,
            notes_excerpt TEXT,
            process_callouts_json TEXT DEFAULT '[]',
            view_topology_json TEXT DEFAULT '{}',
            general_tolerance_table_json TEXT DEFAULT '[]',
            extracted_at TEXT
        );
        CREATE TABLE tolerance_cases (
            case_id TEXT PRIMARY KEY,
            drawing_file TEXT NOT NULL,
            entity_handle TEXT,
            dim_type TEXT,
            dimension_category TEXT,
            nominal_value REAL NOT NULL,
            prefix TEXT,
            pattern_count INTEGER DEFAULT 1,
            raw_text TEXT,
            is_reference INTEGER DEFAULT 0,
            is_critical_cpk INTEGER DEFAULT 0,
            cpk_marker TEXT,
            cpk_symbol TEXT DEFAULT '',
            tol_mode TEXT,
            fit_class TEXT,
            upper_dev REAL,
            lower_dev REAL,
            tol_span REAL,
            tol_source TEXT,
            is_explicit_tol INTEGER DEFAULT 1,
            drawing_domain TEXT DEFAULT 'CORE_MECHANICAL',
            part_family TEXT,
            material_process TEXT,
            feature_role TEXT,
            feature_subtype TEXT,
            view_type TEXT,
            evidence_tier TEXT NOT NULL,
            confidence REAL NOT NULL,
            retrieval_eligible INTEGER NOT NULL DEFAULT 1,
            evidence_json TEXT DEFAULT '[]',
            aag_match_json TEXT DEFAULT '{}',
            geometry_2d_json TEXT DEFAULT '{}'
        );
        CREATE TABLE bom_documents (bom_id TEXT PRIMARY KEY, name TEXT);
        CREATE TABLE drawing_notes_items (item_id INTEGER PRIMARY KEY, text TEXT);
        """
    )
    _, _, dims = DxfParserV3().parse_file(str(dxf_path))
    conn.execute(
        "INSERT INTO drawings (drawing_file, dxf_path, part_number, title_raw, part_family, material_process, view_count, dim_count) "
        "VALUES (?, ?, ?, ?, ?, ?, 2, ?)",
        (dxf_path.name, str(dxf_path), "SYN_SHAFT_01", "軸心", "SHAFT", "STEEL_TURNED", len(dims)),
    )
    for i, d in enumerate(dims):
        conn.execute(
            "INSERT INTO tolerance_cases (case_id, drawing_file, entity_handle, dim_type, dimension_category, nominal_value, "
            "is_critical_cpk, cpk_marker, tol_mode, drawing_domain, part_family, material_process, feature_role, view_type, "
            "evidence_tier, confidence, retrieval_eligible) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, '', 'NONE', 'CORE_MECHANICAL', 'SHAFT', 'STEEL_TURNED', 'overall_length', 'left', 'AUTO_2D_HIGH', 0.9, 1)",
            (f"c_{i}", dxf_path.name, d.entity_handle, d.dim_type, d.dimension_category, d.nominal_value),
        )
    conn.execute("INSERT INTO bom_documents VALUES ('bom_1', 'sample_bom')")
    conn.execute("INSERT INTO drawing_notes_items VALUES (1, 'sample_note')")
    conn.commit()
    conn.close()

    # Run staged non-destructive Phase G1 re-index
    report = reindex_database_phase_g1(db_path, workers=1)
    assert report["swapped"] is True
    assert report["integrity_check"] == "ok"
    assert report["parsed_ok"] == 1
    assert report["parse_errors"] == 0
    assert Path(str(db_path) + ".bak_pre_g1").is_file()
    assert not Path(str(db_path) + ".g1_staging.db").exists()

    # Verify HistoricalStore readback & new columns
    store = HistoricalStore(db_path)
    meta = store.get_drawing_metadata(dxf_path.name)
    assert meta is not None
    assert meta["view_count"] == 1
    assert "silhouette_profile" in meta["view_topology"]["views"][0]
    assert all("rel_pos" in c for c in meta["process_callouts"])

    d_meta, cases = store.get_drawing_cases(dxf_path.name, include_general_tol=True)
    assert d_meta is not None
    assert len(cases) == len(dims)
    for c in cases:
        assert c["view_type"] == "front"
        assert c["placement_side"] in ("TOP", "BOTTOM", "LEFT", "RIGHT")
        assert isinstance(c["clock_angle_deg"], float)

    # Verify direct upsert_cases_batch persists placement_side & clock_angle_deg
    store.upsert_cases_batch(
        [
            {
                "case_id": "c_extra",
                "drawing_file": dxf_path.name,
                "entity_handle": "H999",
                "dim_type": "DIAMETER",
                "dimension_category": "DIAMETER",
                "nominal_value": 4.2,
                "tol_mode": "SYMMETRIC",
                "upper_dev": 0.02,
                "lower_dev": -0.02,
                "tol_span": 0.04,
                "drawing_domain": "CORE_MECHANICAL",
                "part_family": "SHAFT",
                "material_process": "STEEL_TURNED",
                "feature_role": "shaft_od",
                "view_type": "front",
                "placement_side": "TOP",
                "clock_angle_deg": 62.5,
                "evidence_tier": "AUTO_2D_HIGH",
                "confidence": 0.92,
                "retrieval_eligible": True,
            }
        ]
    )
    _, cases_after = store.get_drawing_cases(dxf_path.name, include_general_tol=True)
    extra = next(c for c in cases_after if c["case_id"] == "c_extra")
    assert extra["placement_side"] == "TOP"
    assert extra["clock_angle_deg"] == 62.5

    # Extra tables untouched (zero row loss)
    c2 = sqlite3.connect(str(db_path))
    assert c2.execute("SELECT COUNT(*) FROM bom_documents").fetchone()[0] == 1
    assert c2.execute("SELECT COUNT(*) FROM drawing_notes_items").fetchone()[0] == 1
    c2.close()
