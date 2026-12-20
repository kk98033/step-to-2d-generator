"""V5-M1 Verification Suite: Core DXF Parser + 2D View Topology Inference + Schema Store.

Covers:
  - Fix A: True DXF dimension nominals (`actual_measurement` / rendered block / `dimlfac`),
           `dim_orientation` (`LINEAR-H`/`LINEAR-V`/`ALIGNED`/`ANGULAR`/`DIAMETER`/`RADIUS`/`ORDINATE`),
           `decimal_places`, pattern counts (`2-`/`3-`/`8-`), and ISO comma decimal support.
  - Fix B: Strict `material_raw` boundary (never swallows next numbered note or dangling `/`)
           and full Engineering Notes item preservation (including implicit-dot sequential items).
  - Fix C: 4-tier `drawing_domain` separation & fine-grained `part_family` classification.
  - Fix D: Cosmetic / material hatch guard (`GREASE` / `測試DIE` / `烤漆` != `SECTION`).
  - Fix E: Rectangular spec / test / BOM grid-table guard (`Performance Test Condition` != `right` view)
           recorded into `view_topology["spec_tables"]`.
  - Fix F: Structured special-view topology:
           - `view_topology["stepped_section_spec"]` (`MULTI_LINE_SECTION`, normalized cut planes & direction)
           - `view_topology["auxiliary_views"]` (boxed `輔助視圖` / `AUXILIARY` split into disconnected clusters)
  - Schema: Backward-compatible SQLite migrations & persistence for `dim_orientation`,
            `decimal_places`, and `spec_tables_json`.
  - Optional real-DXF regression tests (skipped gracefully when local CAD fixtures are absent).
"""

from __future__ import annotations

import math
import os
import sqlite3
from pathlib import Path
from typing import Optional

import ezdxf
import pytest

from drawing_v3_aag.historical_v3.bom_store import extract_dxf_notes_items
from drawing_v3_aag.historical_v3.dxf_parser_v3 import (
    DrawingContextV3,
    DxfParserV3,
    _extract_material_from_raw,
)
from drawing_v3_aag.historical_v3.geometry_2d_infer_v3 import Geometry2DInferV3
from drawing_v3_aag.historical_v3.schema_store import HistoricalToleranceStoreV3


def _add_rect(msp, x0: float, y0: float, x1: float, y1: float, layer: str = "0") -> None:
    msp.add_line((x0, y0), (x1, y0), dxfattribs={"layer": layer})
    msp.add_line((x1, y0), (x1, y1), dxfattribs={"layer": layer})
    msp.add_line((x1, y1), (x0, y1), dxfattribs={"layer": layer})
    msp.add_line((x0, y1), (x0, y0), dxfattribs={"layer": layer})


def _add_raw_dim_with_block(
    doc,
    msp,
    *,
    dimtype: int,
    actual_measurement: Optional[float],
    block_mtext: str,
    raw_text: str = "",
    angle: float = 0.0,
    defpoint=(0.0, 0.0, 0.0),
    defpoint2=(0.0, 0.0, 0.0),
    defpoint3=(0.0, 0.0, 0.0),
    defpoint4=(0.0, 0.0, 0.0),
    text_midpoint=(10.0, 10.0, 0.0),
    dimstyle: str = "Standard",
    override: Optional[dict] = None,
):
    """Create a realistic AutoCAD/SolidWorks-like DIMENSION entity with anonymous *D block."""
    idx = len([b for b in doc.blocks if b.name.startswith("*D")]) + 1
    bname = f"*D{idx}"
    blk = doc.blocks.new(bname)
    blk.add_mtext(
        block_mtext,
        dxfattribs={"insert": (text_midpoint[0], text_midpoint[1]), "char_height": 2.5},
    )
    attribs = {
        "dimtype": dimtype,
        "geometry": bname,
        "text": raw_text,
        "angle": angle,
        "defpoint": defpoint,
        "defpoint2": defpoint2,
        "defpoint3": defpoint3,
        "defpoint4": defpoint4,
        "text_midpoint": text_midpoint,
        "dimstyle": dimstyle,
    }
    if actual_measurement is not None:
        attribs["actual_measurement"] = actual_measurement
    dim = msp.new_entity("DIMENSION", dxfattribs=attribs)
    if override:
        ov = dim.override()
        for k, v in override.items():
            ov[k] = v
        ov.commit()
    return dim


# =============================================================================
# Fix A: True DXF Dimension Nominals, Scale, Orientation, Decimals, Patterns
# =============================================================================


def test_fix_a_aligned_nominal_scale_orientation_decimals_patterns(tmp_path: Path):
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()

    # 1. Oblique ALIGNED dim (actual=28.3061, dx=25.274 -> old get_measurement gave 25.274!)
    _add_raw_dim_with_block(
        doc,
        msp,
        dimtype=33,  # ALIGNED
        actual_measurement=28.306095,
        block_mtext=r"\A1;28.31",
        defpoint2=(0.0, 0.0, 0.0),
        defpoint3=(25.274, 12.746, 0.0),
        text_midpoint=(12.0, 10.0, 0.0),
    )
    # 2. Vertical ALIGNED dim (actual=104.4023, dx=0.002 -> old get_measurement gave 0.0021!)
    _add_raw_dim_with_block(
        doc,
        msp,
        dimtype=33,  # ALIGNED
        actual_measurement=104.402327,
        block_mtext=r"\A1;104.40",
        defpoint2=(10.0, 0.0, 0.0),
        defpoint3=(10.002, 104.402, 0.0),
        text_midpoint=(18.0, 52.0, 0.0),
    )
    # 3. Vertical ALIGNED dim 8.00 (old get_measurement gave 0.0002!)
    _add_raw_dim_with_block(
        doc,
        msp,
        dimtype=161,  # ALIGNED + user text pos
        actual_measurement=7.9999998,
        block_mtext=r"\A1;8.00",
        defpoint2=(20.0, 0.0, 0.0),
        defpoint3=(20.0002, 8.0, 0.0),
        text_midpoint=(25.0, 4.0, 0.0),
    )
    # 4. Small oblique ALIGNED dim 0.30 +0.05/-0.00 (old get_measurement gave 0.156!)
    _add_raw_dim_with_block(
        doc,
        msp,
        dimtype=161,
        actual_measurement=0.300312,
        block_mtext=r"\A1;0.30{\H1.5;\S+0.05^ -0.00;}",
        defpoint2=(30.0, 0.0, 0.0),
        defpoint3=(30.156, 0.256, 0.0),
        text_midpoint=(32.0, 2.0, 0.0),
    )
    # 5. Precision 3-decimal diameter drawn as horizontal LINEAR: Ø5.000 +0.012/0.000
    _add_raw_dim_with_block(
        doc,
        msp,
        dimtype=160,  # LINEAR
        actual_measurement=5.000292,
        block_mtext=r"\A1;%%C5.000{\H1.5;\S+0.012^  0.000;}",
        angle=0.0,
        defpoint2=(40.0, 0.0, 0.0),
        defpoint3=(45.0003, 0.0, 0.0),
        text_midpoint=(42.5, 5.0, 0.0),
        override={"dimdec": 3, "dimpost": "%%C<>", "dimtol": 1, "dimtp": 0.012, "dimtm": 0.0},
    )
    # 6. ANGULAR dim 153.2°±0.5° (1 decimal place, radians in actual_measurement)
    _add_raw_dim_with_block(
        doc,
        msp,
        dimtype=34,  # ANGULAR
        actual_measurement=math.radians(153.2379),
        block_mtext=r"\A1;153.2°{\H2.0;±0.5°}",
        defpoint=(50.0, 0.0, 0.0),
        defpoint2=(60.0, 0.0, 0.0),
        defpoint3=(42.0, 4.0, 0.0),
        defpoint4=(55.0, 8.0, 0.0),
        text_midpoint=(52.0, 12.0, 0.0),
    )
    # 7. Already-scaled DIMLFAC=0.125 (AutoCAD writes 15.0 into actual_measurement!)
    _add_raw_dim_with_block(
        doc,
        msp,
        dimtype=160,
        actual_measurement=15.0,
        block_mtext=r"\A1;15.00",
        angle=0.0,
        defpoint2=(0.0, 20.0, 0.0),
        defpoint3=(120.0, 20.0, 0.0),
        text_midpoint=(60.0, 25.0, 0.0),
        override={"dimlfac": 0.125},
    )
    # 8. Pattern counts: 2-1.20, 3-Ø5.50, 8-<>
    _add_raw_dim_with_block(
        doc,
        msp,
        dimtype=160,
        actual_measurement=1.2,
        block_mtext=r"\A1;2-1.20",
        angle=0.0,
        defpoint2=(0.0, 40.0, 0.0),
        defpoint3=(1.2, 40.0, 0.0),
        text_midpoint=(0.6, 44.0, 0.0),
        override={"dimpost": "2-<>"},
    )
    _add_raw_dim_with_block(
        doc,
        msp,
        dimtype=35,  # DIAMETER
        actual_measurement=5.5,
        block_mtext=r"\A1;3-%%C5.50{\H1.5;\S+0.10^ -0.00;}",
        defpoint=(70.0, 40.0, 0.0),
        defpoint4=(75.5, 40.0, 0.0),
        text_midpoint=(78.0, 44.0, 0.0),
        override={"dimpost": "3-%%C<>"},
    )
    _add_raw_dim_with_block(
        doc,
        msp,
        dimtype=160,
        actual_measurement=3.2,
        raw_text="8-<>",
        block_mtext=r"\A1;8-3.20{\H1.5;\S 0.00^ -0.10;}",
        angle=90.0,
        defpoint2=(80.0, 0.0, 0.0),
        defpoint3=(80.0, 3.2, 0.0),
        text_midpoint=(84.0, 1.6, 0.0),
    )
    # 9. ISO comma decimal rendered text (e.g. ezdxf ISO-25 '21,4')
    _add_raw_dim_with_block(
        doc,
        msp,
        dimtype=160,
        actual_measurement=None,
        raw_text="<>",
        block_mtext="21,4",
        angle=0.0,
        defpoint2=(0.0, 60.0, 0.0),
        defpoint3=(21.4, 60.0, 0.0),
        text_midpoint=(10.7, 64.0, 0.0),
    )

    p = tmp_path / "syn_fix_a.dxf"
    doc.saveas(str(p))

    parser = DxfParserV3()
    _, _, dims = parser.parse_file(str(p))
    assert len(dims) == 11

    by_nom = {(d.nominal_value, d.dim_orientation): d for d in dims}
    assert (28.31, "ALIGNED") in by_nom
    assert by_nom[(28.31, "ALIGNED")].decimal_places == 2

    assert (104.4, "LINEAR-V") in by_nom
    assert by_nom[(104.4, "LINEAR-V")].decimal_places == 2

    assert (8.0, "LINEAR-V") in by_nom
    assert (0.3, "ALIGNED") in by_nom
    assert by_nom[(0.3, "ALIGNED")].upper_dev == pytest.approx(0.05)

    d5 = by_nom[(5.0, "LINEAR-H")]
    assert d5.dimension_category == "DIAMETER"
    assert d5.decimal_places == 3
    assert d5.upper_dev == pytest.approx(0.012)
    assert d5.lower_dev == pytest.approx(0.0)

    d_ang = by_nom[(153.2, "ANGULAR")]
    assert d_ang.decimal_places == 1
    assert d_ang.upper_dev == pytest.approx(0.5)

    assert (15.0, "LINEAR-H") in by_nom  # DIMLFAC=0.125 not double-scaled!
    assert by_nom[(1.2, "LINEAR-H")].pattern_count == 2
    assert by_nom[(5.5, "DIAMETER")].pattern_count == 3
    assert by_nom[(3.2, "LINEAR-V")].pattern_count == 8
    assert (21.4, "LINEAR-H") in by_nom
    assert by_nom[(21.4, "LINEAR-H")].decimal_places == 1


# =============================================================================
# Fix B: Strict material_raw Boundary & Full Notes Preservation
# =============================================================================


def test_fix_b_material_boundary_and_full_notes(tmp_path: Path):
    # Direct boundary unit assertions
    assert _extract_material_from_raw(r"6.材料: C1020\P7.加註生產廠商及可辨識之生產日期.") == "C1020"
    assert _extract_material_from_raw("6.材料: C1020 7.加註生產廠商") == "C1020"
    assert _extract_material_from_raw(r"5.材料:AL1100\P6.表面處理: 無電解鎳") == "AL1100"
    assert _extract_material_from_raw("6.射出材質: PBT+30%GF(BK)(無鹵),並附材質證明/安規證明.") == "PBT+30%GF(BK)(無鹵)"
    assert _extract_material_from_raw("MATERIAL: SUS304 / ") == "SUS304"

    # Full 21-item Notes block including an item missing its period ('20底座組合版次...')
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    lines = ["Notes:"]
    for i in range(1, 20):
        if i == 6:
            lines.append("6.材料: C1020/")
        else:
            lines.append(f"{i}.工程備註項目第{i}條規格需求.")
    lines.append("20底座組合版次分別置於中心塑料一頂針上")
    lines.append("21.最終備註項目要求.")
    msp.add_mtext(r"\P".join(lines), dxfattribs={"insert": (0.0, 0.0), "layer": "NOTES"})

    p = tmp_path / "syn_fix_b.dxf"
    doc.saveas(str(p))

    parser = DxfParserV3()
    doc_r, ctx, _ = parser.parse_file(str(p))
    assert ctx.material_raw == "C1020"
    assert "7." not in ctx.material_raw
    assert not ctx.material_raw.endswith("/")

    items = extract_dxf_notes_items(doc=doc_r)
    labels = [it["item_label"] for it in items]
    assert labels == [str(i) for i in range(1, 22)]
    assert len(ctx.notes_items) == 21
    assert "21." in ctx.notes_excerpt


# =============================================================================
# Fix C: 4-Tier Domain & Fine-Grained Part Family Classification
# =============================================================================


@pytest.mark.parametrize(
    "title,expected_domain,expected_family",
    [
        ("泡棉", "NON_MECHANICAL", None),
        ("導電泡棉", "NON_MECHANICAL", None),
        ("麥拉", "NON_MECHANICAL", None),
        ("膠帶", "NON_MECHANICAL", None),
        ("導熱墊", "NON_MECHANICAL", None),
        ("散熱膏", "NON_MECHANICAL", None),
        ("標籤", "NON_MECHANICAL", None),
        ("外箱條碼", "NON_MECHANICAL", None),
        ("托盤", "NON_MECHANICAL", None),
        ("紙箱", "NON_MECHANICAL", None),
        ("PCB", "NON_MECHANICAL", None),
        ("定子", "NON_MECHANICAL", None),
        ("線材", "NON_MECHANICAL", None),
        ("彈簧", "STANDARD_HARDWARE", None),
        ("螺絲", "STANDARD_HARDWARE", None),
        ("墊片", "STANDARD_HARDWARE", None),
        ("扣環", "STANDARD_HARDWARE", None),
        ("散熱器組合_1", "ASSEMBLY_MODULE", "ASSEMBLY"),
        ("風扇成品", "ASSEMBLY_MODULE", "ASSEMBLY"),
        ("散熱模組", "ASSEMBLY_MODULE", "ASSEMBLY"),
        ("導熱管", "CORE_MECHANICAL", "HEATPIPE"),
        ("均溫板", "CORE_MECHANICAL", "VAPOR_CHAMBER"),
        ("散熱片", "CORE_MECHANICAL", "FIN_STACK"),
        ("鋁鰭片", "CORE_MECHANICAL", "FIN_STACK"),
        ("水冷板", "CORE_MECHANICAL", "COLDPLATE"),
        ("銅塊", "CORE_MECHANICAL", "COLDPLATE"),
        ("上蓋", "CORE_MECHANICAL", "COVER"),
        ("外殼", "CORE_MECHANICAL", "CASING"),
        ("底座", "CORE_MECHANICAL", "CASING"),
        ("扇葉", "CORE_MECHANICAL", "BLADE_IMPELLER"),
        ("軸心", "CORE_MECHANICAL", "SHAFT"),
        ("動壓軸承", "CORE_MECHANICAL", "BEARING"),
        ("固定座", "CORE_MECHANICAL", "BRACKET"),
    ],
)
def test_fix_c_domain_and_part_family_matrix(title: str, expected_domain: str, expected_family: Optional[str]):
    parser = DxfParserV3()
    ctx = DrawingContextV3(drawing_file="SYNTH.dxf", dxf_path="SYNTH.dxf", title_raw=title)
    parser._classify_part_family(ctx, "", [title])
    parser._classify_drawing_domain(ctx)
    assert ctx.drawing_domain == expected_domain
    if expected_family is not None:
        assert ctx.part_family == expected_family


# =============================================================================
# Fix D, E, F: Cosmetic Hatch Guard + Spec Table Guard + Stepped Section & Aux Box
# =============================================================================


def test_fix_d_grease_and_test_die_hatches_not_section(tmp_path: Path):
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()

    # Main front view (120 x 80) + right side view (20 x 80) so front is unambiguously primary
    _add_rect(msp, 0.0, 140.0, 120.0, 220.0, layer="0")
    msp.add_circle((60.0, 180.0), radius=15.0, dxfattribs={"layer": "0"})
    _add_rect(msp, 160.0, 140.0, 180.0, 220.0, layer="0")
    msp.add_line((170.0, 140.0), (170.0, 220.0), dxfattribs={"layer": "0"})

    # Bottom view (120 x 70) with thermal GREASE hatch (NOT a section!)
    _add_rect(msp, 0.0, 20.0, 120.0, 90.0, layer="0")
    h1 = msp.add_hatch(dxfattribs={"layer": "0"})
    h1.set_pattern_fill("ANSI31", scale=2.0)
    h1.paths.add_polyline_path([(30.0, 35.0), (70.0, 35.0), (70.0, 67.0), (30.0, 67.0)], is_closed=True)
    msp.add_mtext("(GREASE) 40x32mm T=0.2mm", dxfattribs={"insert": (35.0, 28.0), "char_height": 2.5, "layer": "DIM"})

    # Separate test DIE diagram (50 x 35) with ANSI31 hatch & label above (NOT a section!)
    _add_rect(msp, 220.0, 20.0, 270.0, 55.0, layer="0")
    h2 = msp.add_hatch(dxfattribs={"layer": "0"})
    h2.set_pattern_fill("ANSI31", scale=2.0)
    h2.paths.add_polyline_path([(225.0, 24.0), (265.0, 24.0), (265.0, 51.0), (225.0, 51.0)], is_closed=True)
    msp.add_text("測試DIE尺寸與備註", dxfattribs={"insert": (215.0, 82.0), "height": 3.0, "layer": "DIM"})

    p = tmp_path / "syn_fix_d.dxf"
    doc.saveas(str(p))

    parser = DxfParserV3()
    doc_r, ctx, dims = parser.parse_file(str(p))
    g2d = Geometry2DInferV3(doc_r.modelspace(), ctx, dims=dims)
    topo = g2d.get_view_topology()

    assert topo["has_section"] is False
    assert all(not v["is_section"] for v in topo["views"])
    assert any(v["view_type"] == "bottom" for v in topo["views"])


def test_fix_e_and_f_spec_table_and_boxed_auxiliary_views(tmp_path: Path):
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()

    # Main orthographic views: front (100 x 80) + bottom (100 x 14) + left (14 x 80)
    _add_rect(msp, 0.0, 0.0, 100.0, 80.0, layer="0")
    msp.add_line((0.0, 40.0), (100.0, 40.0), dxfattribs={"layer": "0"})
    _add_rect(msp, 0.0, -50.0, 100.0, -36.0, layer="0")
    _add_rect(msp, -50.0, 0.0, -36.0, 80.0, layer="0")
    d_main = msp.add_linear_dim(base=(50.0, -12.0), p1=(0.0, 0.0), p2=(100.0, 0.0), angle=0.0)
    d_main.render()

    # Top-right rectangular Performance Test Condition spec table (should NOT become 'right' view!)
    tx0, ty0, tx1, ty1 = 180.0, 10.0, 340.0, 90.0
    for ry in (10.0, 26.0, 42.0, 58.0, 74.0, 90.0):
        msp.add_line((tx0, ry), (tx1, ry), dxfattribs={"layer": "0"})
    for cx in (180.0, 200.0, 280.0, 340.0):
        msp.add_line((cx, ty0), (cx, ty1), dxfattribs={"layer": "0"})
    table_texts = [
        ("Performance Test Condition", 220.0, 82.0),
        ("Heater", 210.0, 66.0),
        ("30x30mm", 290.0, 66.0),
        ("Cooling Length", 210.0, 50.0),
        ("80mm", 290.0, 50.0),
        ("Test Criteria", 210.0, 34.0),
        ("<=5C", 290.0, 34.0),
        ("1", 185.0, 66.0),
        ("2", 185.0, 50.0),
    ]
    for s, x, y in table_texts:
        msp.add_text(s, dxfattribs={"insert": (x, y), "height": 2.5, "layer": "0"})

    # Boxed auxiliary views above main front view (red closed LWPOLYLINE + '輔助視圖' + 2 disconnected views)
    msp.add_lwpolyline(
        [(0.0, 120.0), (160.0, 120.0), (160.0, 250.0), (0.0, 250.0)],
        close=True,
        dxfattribs={"layer": "0", "color": 1},
    )
    msp.add_text("輔助視圖", dxfattribs={"insert": (20.0, 185.0), "height": 3.5, "layer": "0"})
    # Internal aux cluster 1 (upper)
    _add_rect(msp, 20.0, 215.0, 140.0, 235.0, layer="0")
    msp.add_line((20.0, 225.0), (140.0, 225.0), dxfattribs={"layer": "0"})
    # Internal aux cluster 2 (lower, disconnected by 25mm gap)
    _add_rect(msp, 20.0, 140.0, 130.0, 170.0, layer="0")
    msp.add_line((20.0, 155.0), (130.0, 155.0), dxfattribs={"layer": "0"})
    d_aux = msp.add_linear_dim(base=(75.0, 130.0), p1=(20.0, 140.0), p2=(130.0, 140.0), angle=0.0)
    d_aux.render()

    p = tmp_path / "syn_fix_ef.dxf"
    doc.saveas(str(p))

    parser = DxfParserV3()
    doc_r, ctx, dims = parser.parse_file(str(p))
    g2d = Geometry2DInferV3(doc_r.modelspace(), ctx, dims=dims)
    topo = g2d.get_view_topology()

    # Spec table excluded from views & recorded in spec_tables
    assert topo["has_right"] is False
    assert len(topo["spec_tables"]) == 1
    assert "Performance Test Condition" in topo["spec_tables"][0]["title"]

    # Boxed auxiliary view split into 2 clusters & excluded from fake 'top' view
    assert topo["has_top"] is False
    assert topo["has_auxiliary"] is True
    assert len(topo["auxiliary_views"]) == 2
    assert topo["view_count"] == 3  # front, bottom, left

    # Aux dimension resolves to 'auxiliary'
    aux_dims = [d for d in dims if abs(d.nominal_value - 110.0) < 0.2]
    assert len(aux_dims) == 1
    assert g2d.infer_dimension(aux_dims[0], dims)["view_type"] == "auxiliary"


def test_fix_f_stepped_section_spec_extraction(tmp_path: Path):
    doc = ezdxf.new("R2018")
    doc.layers.new("SECTION", dxfattribs={"color": 6, "linetype": "CONTINUOUS"})
    msp = doc.modelspace()

    # Front view (160 x 80)
    _add_rect(msp, 100.0, 100.0, 260.0, 180.0, layer="0")
    msp.add_circle((140.0, 140.0), radius=12.0, dxfattribs={"layer": "0"})
    msp.add_circle((220.0, 145.0), radius=12.0, dxfattribs={"layer": "0"})

    # Section view F-F below front view
    _add_rect(msp, 100.0, 30.0, 260.0, 42.0, layer="0")
    h = msp.add_hatch(dxfattribs={"layer": "0"})
    h.set_pattern_fill("ANSI31", scale=2.0)
    h.paths.add_polyline_path([(102.0, 31.0), (130.0, 31.0), (130.0, 41.0), (102.0, 41.0)], is_closed=True)
    msp.add_mtext("SECTION F-F", dxfattribs={"insert": (170.0, 15.0), "char_height": 3.5, "layer": "SECTION"})

    # Multi-segment stepped cutting line across front view (4 steps / 8 turns, with a 3mm bore-center break)
    cut_segs = [
        ((80.0, 160.0), (130.0, 160.0)),
        ((130.0, 160.0), (130.0, 130.0)),
        ((130.0, 130.0), (170.0, 130.0)),
        ((170.0, 130.0), (170.0, 165.0)),
        ((170.0, 165.0), (200.0, 165.0)),
        ((200.0, 165.0), (200.0, 140.0)),
        ((200.0, 140.0), (218.0, 140.0)),  # 3mm bore break
        ((221.0, 140.0), (240.0, 140.0)),
        ((240.0, 140.0), (240.0, 110.0)),
        ((240.0, 110.0), (280.0, 110.0)),
    ]
    for p1, p2 in cut_segs:
        msp.add_line(p1, p2, dxfattribs={"layer": "SECTION"})

    # Arrow LEADERs pointing +Y (tip at cutting line, tail below) + 'F' labels
    msp.add_leader([(80.0, 160.0), (80.0, 142.0)], dxfattribs={"layer": "SECTION"})
    msp.add_leader([(280.0, 110.0), (280.0, 92.0)], dxfattribs={"layer": "SECTION"})
    msp.add_mtext("F", dxfattribs={"insert": (75.0, 146.0), "char_height": 3.5, "layer": "SECTION"})
    msp.add_mtext("F", dxfattribs={"insert": (282.0, 96.0), "char_height": 3.5, "layer": "SECTION"})

    p = tmp_path / "syn_fix_f_stepped.dxf"
    doc.saveas(str(p))

    parser = DxfParserV3()
    doc_r, ctx, dims = parser.parse_file(str(p))
    g2d = Geometry2DInferV3(doc_r.modelspace(), ctx, dims=dims)
    topo = g2d.get_view_topology()

    assert topo["has_section"] is True
    assert topo["has_stepped_section"] is True
    assert len(topo["stepped_section_spec"]) == 1
    spec = topo["stepped_section_spec"][0]
    assert spec["section_label"] == "F-F"
    assert spec["kind"] == "MULTI_LINE_SECTION"
    assert spec["host_view_type"] == "front"
    assert spec["cut_axis"] == "HORIZONTAL"
    assert spec["view_direction"] == "+Y"
    assert spec["turn_count"] == 8
    assert spec["step_count"] == 4
    assert spec["cut_plane_count"] == 5
    # Verify normalized Y levels: (160-100)/80=0.75, (130-100)/80=0.375, etc.
    y_norms = [cp["axis_pos_norm"] for cp in spec["cut_planes_norm"]]
    assert y_norms == pytest.approx([0.75, 0.375, 0.8125, 0.5, 0.125], abs=1e-3)


def test_iso_corner_view_classified_as_iso_not_right(tmp_path: Path):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    # Front (0..100, 0..80) + Top (0..100, 120..140) + Right (140..160, 0..80)
    msp.add_lwpolyline([(0, 0), (100, 0), (100, 80), (0, 80)], close=True)
    msp.add_lwpolyline([(0, 120), (100, 120), (100, 140), (0, 140)], close=True)
    msp.add_lwpolyline([(140, 0), (160, 0), (160, 80), (140, 80)], close=True)
    d1 = msp.add_linear_dim(base=(50, -15), p1=(0, 0), p2=(100, 0), angle=0)
    d1.render()

    # Top-right 0-dim 3D Isometric wireframe (high oblique ratio >= 0.70, outside ortho cross)
    ox, oy = 210.0, 130.0
    iso_pts = [
        (ox, oy + 20), (ox + 45, oy), (ox + 90, oy + 20), (ox + 45, oy + 40),
        (ox, oy + 50), (ox + 45, oy + 30), (ox + 90, oy + 50), (ox + 45, oy + 70),
    ]
    iso_edges = [
        (0, 1), (1, 2), (2, 3), (3, 0),
        (4, 5), (5, 6), (6, 7), (7, 4),
        (0, 4), (1, 5), (2, 6), (3, 7),
        (0, 5), (1, 6), (2, 7), (3, 4),
    ]
    for a, b in iso_edges:
        msp.add_line(iso_pts[a], iso_pts[b])

    dxf_path = tmp_path / "syn_iso_view.dxf"
    doc.saveas(str(dxf_path))
    p_doc, ctx, dims = DxfParserV3().parse_file(str(dxf_path))
    vt = Geometry2DInferV3(p_doc.modelspace(), ctx, dims=dims).get_view_topology()

    vtypes = [v["view_type"] for v in vt["views"]]
    assert vt["has_iso"] is True
    assert vtypes.count("iso") == 1
    assert vtypes.count("right") == 1
    iso_v = [v for v in vt["views"] if v["view_type"] == "iso"][0]
    assert iso_v["is_iso"] is True
    assert iso_v["oblique_ratio"] >= 0.30


def test_boxed_special_detail_isolated_from_ortho_views(tmp_path: Path):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    # Standard Front + Right views
    msp.add_lwpolyline([(0, 0), (120, 0), (120, 90), (0, 90)], close=True)
    msp.add_lwpolyline([(160, 0), (200, 0), (200, 90), (160, 90)], close=True)
    d_f = msp.add_linear_dim(base=(60, -15), p1=(0, 0), p2=(120, 0), angle=0)
    d_f.render()

    # Boxed special detail frame ("測試DIE尺寸與備註") sitting bottom-right with internal 45x30 DIE rect & dims
    msp.add_lwpolyline([(240, -140), (360, -140), (360, -30), (240, -30)], close=True)
    msp.add_text("測試DIE尺寸與備註", dxfattribs={"insert": (255, -45), "height": 4.0})
    msp.add_lwpolyline([(275, -110), (320, -110), (320, -80), (275, -80)], close=True)
    msp.add_line((275, -110), (320, -80))
    msp.add_line((275, -80), (320, -110))
    d_die_w = msp.add_linear_dim(base=(297.5, -122), p1=(275, -110), p2=(320, -110), angle=0)
    d_die_w.render()
    d_die_h = msp.add_linear_dim(base=(332, -95), p1=(320, -110), p2=(320, -80), angle=90)
    d_die_h.render()

    dxf_path = tmp_path / "syn_boxed_die.dxf"
    doc.saveas(str(dxf_path))
    p_doc, ctx, dims = DxfParserV3().parse_file(str(dxf_path))
    g2d = Geometry2DInferV3(p_doc.modelspace(), ctx, dims=dims)
    vt = g2d.get_view_topology()

    assert [v["view_type"] for v in vt["views"]].count("right") == 1
    assert len(vt["auxiliary_views"]) == 1
    assert vt["auxiliary_views"][0]["view_type"] == "detail"
    assert vt["auxiliary_views"][0]["is_detail"] is True

    # Ensure DIE 45.0 / 30.0 dims attach to the boxed detail, NEVER leaking to RIGHT view!
    die_vtypes = {
        round(d.nominal_value, 1): g2d.infer_dimension(d, dims)["view_type"]
        for d in dims
        if round(d.nominal_value, 1) in (30.0, 45.0)
    }
    assert die_vtypes == {30.0: "detail", 45.0: "detail"}


def test_spec_table_extracts_structured_rows_and_decodes_dxf_symbols(tmp_path: Path):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    # Main part view so table is not the sole cluster
    msp.add_lwpolyline([(0, 0), (100, 0), (100, 70), (0, 70)], close=True)
    d1 = msp.add_linear_dim(base=(50, -12), p1=(0, 0), p2=(100, 0), angle=0)
    d1.render()

    # Spec table grid at x=[160..320], y=[0..60] (5 rows x 3 cols)
    x0, x1 = 160.0, 320.0
    for y in (0.0, 12.0, 24.0, 36.0, 48.0, 60.0):
        msp.add_line((x0, y), (x1, y))
    for x in (160.0, 178.0, 260.0, 320.0):
        msp.add_line((x, 0.0), (x, 60.0))
    msp.add_text("Performance Test Condition", dxfattribs={"insert": (190, 52), "height": 3.0})
    msp.add_text("1", dxfattribs={"insert": (165, 40), "height": 2.5})
    msp.add_text("Heater Power", dxfattribs={"insert": (182, 40), "height": 2.5})
    msp.add_text("Qin:38W", dxfattribs={"insert": (266, 40), "height": 2.5})
    msp.add_text("2", dxfattribs={"insert": (165, 28), "height": 2.5})
    msp.add_text("Cooling Length", dxfattribs={"insert": (182, 28), "height": 2.5})
    msp.add_text("80.00mm", dxfattribs={"insert": (266, 28), "height": 2.5})
    msp.add_text("3", dxfattribs={"insert": (165, 16), "height": 2.5})
    msp.add_text("Test Room Temp", dxfattribs={"insert": (182, 16), "height": 2.5})
    msp.add_text("25%%P3%%DC", dxfattribs={"insert": (266, 16), "height": 2.5})
    msp.add_text("4", dxfattribs={"insert": (165, 4), "height": 2.5})
    msp.add_text("Test Criteria", dxfattribs={"insert": (182, 4), "height": 2.5})
    msp.add_text("<=5%%DC", dxfattribs={"insert": (266, 4), "height": 2.5})

    dxf_path = tmp_path / "syn_spec_table.dxf"
    doc.saveas(str(dxf_path))
    p_doc, ctx, dims = DxfParserV3().parse_file(str(dxf_path))
    vt = Geometry2DInferV3(p_doc.modelspace(), ctx, dims=dims).get_view_topology()

    assert len(vt["spec_tables"]) == 1
    st = vt["spec_tables"][0]
    assert st["title"] == "Performance Test Condition"
    assert len(st["rows"]) == 4
    assert st["rows"][0] == ["1. Heater Power", "Qin:38W"]
    assert st["rows"][2] == ["3. Test Room Temp", "25±3°C"]
    assert st["rows"][3] == ["4. Test Criteria", "<=5°C"]


def test_cpk_hungarian_matching_prevents_stacked_dim_swap(tmp_path: Path):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    # 3 tightly stacked horizontal dims (rows y=35, y=30.5, y=26 -> 3.20, 2.50, 3.00)
    for y_row, val in ((35.0, 3.20), (30.5, 2.50), (26.0, 3.00)):
        d = msp.add_linear_dim(base=(100.0, y_row), p1=(90.0, 10.0), p2=(90.0 + val, 10.0), angle=0)
        d.set_text(f"{val:.2f}")
        d.render()
    # 3 FAI balloons directly left of each row (13 -> 3.20, 12 -> 2.50, 11 -> 3.00)
    for y_row, lbl in ((35.0, "13"), (30.5, "12"), (26.0, "11")):
        msp.add_circle((84.0, y_row), radius=1.5)
        msp.add_text(lbl, dxfattribs={"insert": (83.2, y_row - 0.7), "height": 1.6})

    # 2 tightly stacked vertical dims (cols x=20, x=24.8 -> 57.10, 11.13)
    d_v1 = msp.add_linear_dim(base=(20.0, 50.0), p1=(40.0, 20.0), p2=(40.0, 77.10), angle=90)
    d_v1.set_text("57.10")
    d_v1.render()
    d_v2 = msp.add_linear_dim(base=(24.8, 56.0), p1=(40.0, 50.0), p2=(40.0, 61.13), angle=90)
    d_v2.set_text("11.13")
    d_v2.render()
    # Balloons directly below each vertical column (07 -> 57.10, 06 -> 11.13)
    msp.add_circle((20.0, 37.0), radius=1.5)
    msp.add_text("07", dxfattribs={"insert": (19.2, 36.3), "height": 1.6})
    msp.add_circle((24.8, 43.0), radius=1.5)
    msp.add_text("06", dxfattribs={"insert": (24.0, 42.3), "height": 1.6})

    dxf_path = tmp_path / "syn_cpk_stacked.dxf"
    doc.saveas(str(dxf_path))
    _, _, dims = DxfParserV3().parse_file(str(dxf_path))
    assigned = {d.cpk_marker: round(d.nominal_value, 2) for d in dims if d.is_critical_cpk}
    assert assigned["13"] == 3.20
    assert assigned["12"] == 2.50
    assert assigned["11"] == 3.00
    assert assigned["07"] == 57.10
    assert assigned["06"] == 11.13


# =============================================================================
# Schema Store: Backward-Compatible Migration & New Column Persistence
# =============================================================================


def test_schema_store_v5_m1_migration_and_persistence(tmp_path: Path):
    db_path = tmp_path / "legacy_v4.db"
    # Seed a legacy pre-V5 SQLite schema without dim_orientation / decimal_places / spec_tables_json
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
            part_family TEXT,
            part_family_confidence REAL DEFAULT 0.0,
            material_raw TEXT,
            material_process TEXT,
            drawn_by TEXT,
            has_cpk_notes INTEGER DEFAULT 0,
            view_count INTEGER DEFAULT 0,
            dim_count INTEGER DEFAULT 0,
            notes_excerpt TEXT,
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
            tol_mode TEXT,
            fit_class TEXT,
            upper_dev REAL,
            lower_dev REAL,
            tol_span REAL,
            tol_source TEXT,
            is_explicit_tol INTEGER DEFAULT 1,
            part_family TEXT,
            material_process TEXT,
            feature_role TEXT,
            feature_subtype TEXT,
            evidence_tier TEXT NOT NULL,
            confidence REAL NOT NULL,
            retrieval_eligible INTEGER NOT NULL DEFAULT 0,
            evidence_json TEXT,
            aag_match_json TEXT,
            geometry_2d_json TEXT
        );
        INSERT INTO drawings (drawing_file, part_number, part_family) VALUES ('LEGACY-001.dxf', 'LEGACY-001', 'SHAFT');
        """
    )
    conn.commit()
    conn.close()

    # Initialize store -> must run safe ALTER TABLE migrations without losing legacy row
    store = HistoricalToleranceStoreV3(db_path)
    with sqlite3.connect(str(db_path)) as c2:
        d_cols = {r[1] for r in c2.execute("PRAGMA table_info(drawings)").fetchall()}
        tc_cols = {r[1] for r in c2.execute("PRAGMA table_info(tolerance_cases)").fetchall()}
    assert "spec_tables_json" in d_cols
    assert "dim_orientation" in tc_cols
    assert "decimal_places" in tc_cols

    assert store.get_drawing_metadata("LEGACY-001.dxf") is not None

    # Persist V5 drawing with spec_tables + V5 cases with dim_orientation & decimal_places
    spec_tables = [{"title": "Performance Test Condition", "row_count": 10, "col_count": 5}]
    store.upsert_drawing(
        {
            "drawing_file": "SYNTH-V5.dxf",
            "part_number": "SYNTH-V5",
            "drawing_domain": "CORE_MECHANICAL",
            "part_family": "HEATPIPE",
            "material_raw": "C1020",
            "material_process": "COPPER_FORMED",
            "view_topology": {"view_count": 3, "spec_tables": spec_tables},
        }
    )
    store.insert_tolerance_cases(
        [
            {
                "case_id": "V5_CASE_1",
                "drawing_file": "SYNTH-V5.dxf",
                "entity_handle": "H1",
                "dim_type": "LINEAR",
                "dimension_category": "DIAMETER",
                "nominal_value": 5.0,
                "prefix": "Ø",
                "dim_orientation": "LINEAR-H",
                "decimal_places": 3,
                "drawing_domain": "CORE_MECHANICAL",
                "part_family": "HEATPIPE",
                "feature_role": "bore_id",
                "evidence_tier": "AUTO_2D_HIGH",
                "confidence": 0.9,
                "retrieval_eligible": 1,
            },
            # Legacy caller omitting dim_orientation and decimal_places
            {
                "case_id": "V5_CASE_LEGACY_CALLER",
                "drawing_file": "SYNTH-V5.dxf",
                "entity_handle": "H2",
                "dim_type": "ALIGNED",
                "dimension_category": "LINEAR",
                "nominal_value": 28.31,
                "drawing_domain": "CORE_MECHANICAL",
                "part_family": "HEATPIPE",
                "feature_role": "length_span",
                "evidence_tier": "AUTO_2D_HIGH",
                "confidence": 0.85,
                "retrieval_eligible": 1,
            },
        ]
    )

    meta, cases = store.get_drawing_cases("SYNTH-V5.dxf", include_general_tol=True)
    assert meta is not None
    assert meta["spec_tables"] == spec_tables
    by_id = {c["case_id"]: c for c in cases}
    assert by_id["V5_CASE_1"]["dim_orientation"] == "LINEAR-H"
    assert by_id["V5_CASE_1"]["decimal_places"] == 3
    assert by_id["V5_CASE_LEGACY_CALLER"]["dim_orientation"] == ""
    assert by_id["V5_CASE_LEGACY_CALLER"]["decimal_places"] == 2


# =============================================================================
# Optional Real-DXF Regression Verification (env-configured; skips in clean CI)
# =============================================================================


def _env_dxf_path(env_key: str) -> Optional[Path]:
    raw = os.environ.get(env_key, "").strip()
    if not raw:
        return None
    p = Path(raw)
    return p if p.is_file() else None


def test_real_dxf_heatpipe_nominals_spec_table_and_aux_views():
    path = _env_dxf_path("V5_REAL_DXF_HEATPIPE")
    if path is None:
        pytest.skip("Set V5_REAL_DXF_HEATPIPE to run local heatpipe DXF regression")

    parser = DxfParserV3()
    doc, ctx, dims = parser.parse_file(str(path))
    g2d = Geometry2DInferV3(doc.modelspace(), ctx, dims=dims)
    topo = g2d.get_view_topology()

    assert ctx.drawing_domain == "CORE_MECHANICAL"
    assert ctx.part_family == "HEATPIPE"
    assert ctx.material_raw == "C1020"
    assert len(ctx.notes_items) == 13

    noms = sorted(round(d.nominal_value, 2) for d in dims)
    for expected in (8.00, 24.43, 28.09, 28.31, 58.57, 104.40):
        assert any(abs(n - expected) <= 0.02 for n in noms), f"Missing nominal {expected} in {noms}"
    assert all(d.nominal_value >= 0.1 for d in dims)  # zero catastrophic 0.0021 / 0.0002 zeroing

    # Spec table separated, boxed auxiliary views split
    assert topo["has_right"] is False
    assert topo["has_top"] is False
    assert len(topo["spec_tables"]) == 1
    assert topo["has_auxiliary"] is True
    assert len(topo["auxiliary_views"]) == 2
    assert topo["view_count"] == 3


def test_real_dxf_casing_stepped_section_and_precision_dims():
    path = _env_dxf_path("V5_REAL_DXF_CASING")
    if path is None:
        pytest.skip("Set V5_REAL_DXF_CASING to run local casing DXF regression")

    parser = DxfParserV3()
    doc, ctx, dims = parser.parse_file(str(path))
    g2d = Geometry2DInferV3(doc.modelspace(), ctx, dims=dims)
    topo = g2d.get_view_topology()

    assert ctx.drawing_domain == "CORE_MECHANICAL"
    assert ctx.part_family == "CASING"
    assert "7." not in ctx.material_raw
    numbered_labels = {it["item_label"] for it in ctx.notes_items if it["item_label"].isdigit()}
    assert {str(i) for i in range(1, 22)}.issubset(numbered_labels)

    # Verify precision 3-decimal Ø5.000 +0.012/0.000, aligned 0.30 & 2.00, and pattern counts
    assert any(
        abs(d.nominal_value - 5.0) <= 1e-3 and d.decimal_places == 3 and d.dimension_category == "DIAMETER"
        for d in dims
    )
    assert any(d.dim_type == "ALIGNED" and abs(d.nominal_value - 0.30) <= 1e-2 for d in dims)
    assert any(d.dim_type == "ALIGNED" and abs(d.nominal_value - 2.00) <= 1e-2 for d in dims)
    assert any(d.pattern_count == 2 and abs(d.nominal_value - 1.20) <= 1e-2 for d in dims)
    assert any(d.pattern_count == 3 and abs(d.nominal_value - 5.50) <= 1e-2 for d in dims)
    assert any(d.pattern_count == 3 and abs(d.nominal_value - 2.50) <= 1e-2 for d in dims)
    assert any(d.pattern_count == 3 and abs(d.nominal_value - 3.70) <= 1e-2 for d in dims)

    assert topo["has_section"] is True
    assert topo["has_stepped_section"] is True
    assert len(topo["stepped_section_spec"]) >= 1
    spec = topo["stepped_section_spec"][0]
    assert spec["cut_axis"] == "HORIZONTAL"
    assert spec["view_direction"] == "+Y"
    assert spec["step_count"] >= 4


def test_real_dxf_assembly_cosmetic_hatch_guard():
    path = _env_dxf_path("V5_REAL_DXF_ASSEMBLY")
    if path is None:
        pytest.skip("Set V5_REAL_DXF_ASSEMBLY to run local assembly DXF regression")

    parser = DxfParserV3()
    doc, ctx, dims = parser.parse_file(str(path))
    g2d = Geometry2DInferV3(doc.modelspace(), ctx, dims=dims)
    topo = g2d.get_view_topology()

    assert ctx.drawing_domain == "ASSEMBLY_MODULE"
    assert topo["has_section"] is False
    assert all(not v["is_section"] for v in topo["views"])
    assert any(d.dim_type == "ALIGNED" and abs(d.nominal_value - 59.40) <= 1e-2 for d in dims)
    assert any(d.dim_type == "ALIGNED" and abs(d.nominal_value - 100.00) <= 1e-2 for d in dims)


@pytest.mark.parametrize(
    "env_key,exp_family,exp_mat,exp_notes_n",
    [
        ("V5_REAL_DXF_FINSTACK", "FIN_STACK", "AL1100", 12),
        ("V5_REAL_DXF_COVER", "COVER", "PBT+30%GF(BK)(無鹵)(全新料)", 16),
    ],
)
def test_real_dxf_material_and_notes_cleanliness(env_key: str, exp_family: str, exp_mat: str, exp_notes_n: int):
    path = _env_dxf_path(env_key)
    if path is None:
        pytest.skip(f"Set {env_key} to run local DXF regression")

    parser = DxfParserV3()
    _, ctx, _ = parser.parse_file(str(path))
    assert ctx.drawing_domain == "CORE_MECHANICAL"
    assert ctx.part_family == exp_family
    assert ctx.material_raw == exp_mat
    numbered_labels = {it["item_label"] for it in ctx.notes_items if it["item_label"].isdigit()}
    assert {str(i) for i in range(1, exp_notes_n + 1)}.issubset(numbered_labels)
