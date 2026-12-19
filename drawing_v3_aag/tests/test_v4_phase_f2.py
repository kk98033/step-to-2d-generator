"""Self-contained unit & integration tests for V4 Phase F2:
- GAP-08 + GAP-15: 2D view separation & ISO/CNS third-angle view topology
- GAP-06: Spatial CPK hexagon (<A>) & FAI circle ((B)) symbol association
- GAP-07: Local process callout extraction with LEADER/MIF decoding
- GAP-10: General tolerance table parsing (RANGE/TOLERANCE & ISO 2768)
- SchemaStore additive migration, read helpers, and staged non-destructive re-index
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import ezdxf
import pytest

from drawing_v3_aag.historical_v3.dxf_parser_v3 import DxfParserV3
from drawing_v3_aag.historical_v3.geometry_2d_infer_v3 import Geometry2DInferV3
from drawing_v3_aag.historical_v3.schema_store import HistoricalStore, HistoricalToleranceStoreV3
from drawing_v3_aag.tools.reindex_v4_phase_f2 import reindex_database_phase_f2


def _add_rect(msp, x0: float, y0: float, x1: float, y1: float, layer: str = "0") -> None:
    msp.add_line((x0, y0), (x1, y0), dxfattribs={"layer": layer})
    msp.add_line((x1, y0), (x1, y1), dxfattribs={"layer": layer})
    msp.add_line((x1, y1), (x0, y1), dxfattribs={"layer": layer})
    msp.add_line((x0, y1), (x0, y0), dxfattribs={"layer": layer})


def _add_hexagon(msp, cx: float, cy: float, w: float = 7.6, h: float = 4.6, layer: str = "NOTES") -> None:
    hw, hh = w * 0.5, h * 0.5
    dx = hw * 0.65
    pts = [
        (cx - dx, cy - hh),
        (cx - hw, cy),
        (cx - dx, cy + hh),
        (cx + dx, cy + hh),
        (cx + hw, cy),
        (cx + dx, cy - hh),
    ]
    msp.add_lwpolyline(pts, close=True, dxfattribs={"layer": layer})


def _build_synthetic_4view_impeller_dxf(path: Path) -> Path:
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()

    # Sheet border on a non-ASCII mojibake-like layer name to test dynamic frame detection
    frame_layer = "\uf307frame"
    _add_rect(msp, -160.0, -70.0, 380.0, 315.0, layer=frame_layer)

    # Title block (bottom-right)
    _add_rect(msp, 150.0, -65.0, 375.0, -5.0, layer=frame_layer)
    msp.add_mtext("TITLE:", dxfattribs={"insert": (290.0, -28.0), "char_height": 3.8, "layer": frame_layer})
    msp.add_mtext("葉輪組件", dxfattribs={"insert": (325.0, -32.0), "char_height": 4.5, "layer": frame_layer})
    msp.add_mtext("PART NO.", dxfattribs={"insert": (220.0, -28.0), "char_height": 3.5, "layer": frame_layer})
    msp.add_mtext("SCALE:", dxfattribs={"insert": (290.0, -54.0), "char_height": 2.5, "layer": frame_layer})
    msp.add_mtext("UNIT.", dxfattribs={"insert": (290.0, -45.0), "char_height": 2.5, "layer": frame_layer})

    # General tolerance table (2-column RANGE | TOLERANCE)
    tol_rows = [
        ("RANGE", "TOLERANCE", -58.0),
        ("30 BELOW", "%%P0.1", -49.5),
        ("31~50", "%%P0.15", -41.0),
        ("51~100", "%%P0.2", -32.5),
        ("101~200", "%%P0.25", -24.0),
        ("201 ABOVE", "%%P0.3", -15.5),
    ]
    for rlbl, tlbl, ry in tol_rows:
        msp.add_mtext(rlbl, dxfattribs={"insert": (160.0, ry), "char_height": 3.5, "layer": frame_layer})
        msp.add_mtext(tlbl, dxfattribs={"insert": (195.0, ry), "char_height": 3.5, "layer": frame_layer})

    # Revisions table (top-right)
    msp.add_mtext("REVISIONS", dxfattribs={"insert": (245.0, 304.0), "char_height": 3.5, "layer": frame_layer})
    msp.add_mtext("REV.", dxfattribs={"insert": (170.0, 295.0), "char_height": 3.0, "layer": frame_layer})
    msp.add_mtext("DESCRIPTION", dxfattribs={"insert": (220.0, 295.0), "char_height": 3.0, "layer": frame_layer})
    msp.add_mtext("Initial Release", dxfattribs={"insert": (220.0, 286.0), "char_height": 3.0, "layer": frame_layer})

    # Main NOTES block (top-left) + legend symbols XX (must be ignored for CPK/callouts)
    msp.add_mtext(
        "Notes:\\P1. 所有尺寸須執行首件尺寸量測.\\P2. 為關鍵尺寸, 需進行CPK檢驗.\\P3. 材質: PBT+30%GF.",
        dxfattribs={"insert": (-145.0, 298.0), "char_height": 3.8, "layer": "NOTES"},
    )
    _add_hexagon(msp, -135.0, 282.0, layer="NOTES")
    msp.add_mtext("XX", dxfattribs={"insert": (-135.0, 282.0), "char_height": 2.5, "layer": "NOTES"})
    msp.add_circle((-85.0, 275.0), radius=2.5, dxfattribs={"layer": "NOTES"})
    msp.add_mtext("XX", dxfattribs={"insert": (-85.0, 275.0), "char_height": 2.5, "layer": "NOTES"})

    # View 1: FRONT circular view (center=(75, 170), r=55)
    msp.add_circle((75.0, 170.0), radius=55.0, dxfattribs={"layer": "0"})
    msp.add_circle((75.0, 170.0), radius=20.0, dxfattribs={"layer": "0"})
    msp.add_circle((75.0, 170.0), radius=8.0, dxfattribs={"layer": "0"})
    msp.add_line((20.0, 170.0), (130.0, 170.0), dxfattribs={"layer": "CEN"})

    # View 2: RIGHT side profile (x=180..202, y=115..225)
    _add_rect(msp, 180.0, 115.0, 202.0, 225.0, layer="0")
    msp.add_line((191.0, 115.0), (191.0, 225.0), dxfattribs={"layer": "0"})

    # View 3: BACK circular twin (center=(295, 170), r=55)
    msp.add_circle((295.0, 170.0), radius=55.0, dxfattribs={"layer": "0"})
    msp.add_circle((295.0, 170.0), radius=18.0, dxfattribs={"layer": "0"})
    msp.add_circle((295.0, 170.0), radius=10.0, dxfattribs={"layer": "0"})

    # View 4: SECTION below front (x=20..130, y=15..37) + ANSI31 HATCH + E-E SECTION label
    _add_rect(msp, 20.0, 15.0, 130.0, 37.0, layer="0")
    _add_rect(msp, 55.0, 18.0, 95.0, 34.0, layer="0")
    hatch = msp.add_hatch(dxfattribs={"layer": "0"})
    hatch.set_pattern_fill("ANSI31", scale=1.0)
    hatch.paths.add_polyline_path([(55.0, 18.0), (95.0, 18.0), (95.0, 34.0), (55.0, 34.0)], is_closed=True)
    msp.add_text("E-E SECTION", dxfattribs={"insert": (60.0, -5.0), "height": 4.0, "layer": "SECTION"})

    # Revision delta triangle (should NOT become a fake view or CPK marker)
    msp.add_lwpolyline([(-105.0, 150.0), (-95.0, 150.0), (-100.0, 158.0)], close=True, dxfattribs={"layer": "DIM"})
    msp.add_mtext("02", dxfattribs={"insert": (-100.0, 153.0), "char_height": 3.0, "layer": "DIM"})

    # Dimensions across FRONT, BACK, SECTION
    # 1) FRONT diameter Ø110 with FAI circle (G) nearby
    d_od = msp.add_diameter_dim(center=(75.0, 170.0), radius=55.0, angle=50.0, override={"dimtxt": 4.0})
    d_od.render()
    tm_od = d_od.dimension.dxf.text_midpoint
    msp.add_circle((tm_od.x + 12.0, tm_od.y + 8.0), radius=2.5, dxfattribs={"layer": "NOTES"})
    msp.add_mtext("G", dxfattribs={"insert": (tm_od.x + 12.0, tm_od.y + 8.0), "char_height": 2.5, "layer": "NOTES"})

    # 2) BACK diameter Ø20
    d_back = msp.add_diameter_dim(center=(295.0, 170.0), radius=10.0, angle=30.0, override={"dimtxt": 3.5})
    d_back.render()

    # 3) SECTION height 22.0 with CPK hexagon <A> nearby
    d_sec_h = msp.add_linear_dim(base=(148.0, 26.0), p1=(130.0, 15.0), p2=(130.0, 37.0), angle=90.0, override={"dimtxt": 3.5})
    d_sec_h.render()
    tm_sh = d_sec_h.dimension.dxf.text_midpoint
    _add_hexagon(msp, tm_sh.x + 10.0, tm_sh.y, layer="NOTES")
    msp.add_mtext("A", dxfattribs={"insert": (tm_sh.x + 10.0, tm_sh.y), "char_height": 2.5, "layer": "NOTES"})

    # 4) SECTION bore linear %%C40 with FAI circle (C) nearby
    d_sec_b = msp.add_linear_dim(
        base=(75.0, 5.0), p1=(55.0, 18.0), p2=(95.0, 18.0), angle=0.0, text="%%C<>", override={"dimtxt": 3.5}
    )
    d_sec_b.render()
    tm_sb = d_sec_b.dimension.dxf.text_midpoint
    msp.add_circle((tm_sb.x - 10.0, tm_sb.y), radius=2.5, dxfattribs={"layer": "NOTES"})
    msp.add_mtext("C", dxfattribs={"insert": (tm_sb.x - 10.0, tm_sb.y), "char_height": 2.5, "layer": "NOTES"})

    # 5) GD&T TOLERANCE frame with circle (E) right beside it (must NOT falsely attach to far dim!)
    msp.new_entity("TOLERANCE", dxfattribs={"insert": (10.0, 62.0), "content": "r%%v0.05%%vA"})
    msp.add_circle((4.0, 62.0), radius=2.5, dxfattribs={"layer": "NOTES"})
    msp.add_mtext("E", dxfattribs={"insert": (4.0, 62.0), "char_height": 2.5, "layer": "NOTES"})

    # Local process callouts with LEADER arrows (including Big5 \M+2 MIF escape: 鏡=C3E8, 面=ADB1)
    msp.add_leader([(90.0, 180.0), (135.0, 232.0)], dxfattribs={"layer": "DIM"})
    msp.add_mtext(
        "反光點深度0.5mm (\\M+2C3E8\\M+2ADB1處理)",
        dxfattribs={"insert": (137.0, 232.0), "char_height": 4.0, "layer": "DIM"},
    )
    msp.add_leader([(295.0, 150.0), (265.0, 92.0)], dxfattribs={"layer": "DIM"})
    msp.add_mtext("12*補土槽", dxfattribs={"insert": (258.0, 90.0), "char_height": 4.0, "layer": "DIM"})

    doc.saveas(str(path))
    return path


def _build_synthetic_6view_housing_dxf(path: Path) -> Path:
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()

    # 6 orthographic faces in third-angle projection + 1 hatched section view
    # FRONT center: [100..220, 100..200] (120 x 100)
    _add_rect(msp, 100.0, 100.0, 220.0, 200.0)
    msp.add_circle((160.0, 150.0), radius=35.0)
    # TOP above front: [100..220, 230..255]
    _add_rect(msp, 100.0, 230.0, 220.0, 255.0)
    # BOTTOM below front: [100..220, 45..70]
    _add_rect(msp, 100.0, 45.0, 220.0, 70.0)
    # LEFT of front: [45..70, 100..200]
    _add_rect(msp, 45.0, 100.0, 70.0, 200.0)
    # RIGHT of front: [250..275, 100..200]
    _add_rect(msp, 250.0, 100.0, 275.0, 200.0)
    # BACK further right (twin of front): [310..430, 100..200]
    _add_rect(msp, 310.0, 100.0, 430.0, 200.0)
    msp.add_circle((370.0, 150.0), radius=35.0)
    # SECTION below bottom: [100..220, -25..0]
    _add_rect(msp, 100.0, -25.0, 220.0, 0.0)
    hatch = msp.add_hatch()
    hatch.set_pattern_fill("ANSI31", scale=1.0)
    hatch.paths.add_polyline_path([(105.0, -20.0), (135.0, -20.0), (135.0, -5.0), (105.0, -5.0)], is_closed=True)
    msp.add_text("SECTION A-A", dxfattribs={"insert": (140.0, -40.0), "height": 4.0, "layer": "SECTION"})

    # Add INSERT-based CPK hexagon & FAI circle blocks
    blk_hex = doc.blocks.new("SYM_CPK_01")
    _add_hexagon(blk_hex, 0.0, 0.0, w=6.0, h=4.0, layer="0")
    blk_hex.add_mtext("01", dxfattribs={"insert": (0.0, 0.0), "char_height": 2.2})

    blk_cir = doc.blocks.new("SYM_FAI_02")
    blk_cir.add_circle((0.0, 0.0), radius=2.2)
    blk_cir.add_mtext("02", dxfattribs={"insert": (0.0, 0.0), "char_height": 2.0})

    d1 = msp.add_linear_dim(base=(160.0, 212.0), p1=(100.0, 200.0), p2=(220.0, 200.0), angle=0.0, override={"dimtxt": 3.5})
    d1.render()
    msp.add_blockref("SYM_CPK_01", (d1.dimension.dxf.text_midpoint.x - 10.0, d1.dimension.dxf.text_midpoint.y))

    d2 = msp.add_linear_dim(base=(262.0, 212.0), p1=(250.0, 200.0), p2=(275.0, 200.0), angle=0.0, override={"dimtxt": 3.5})
    d2.render()
    msp.add_blockref("SYM_FAI_02", (d2.dimension.dxf.text_midpoint.x + 8.0, d2.dimension.dxf.text_midpoint.y))

    # Horizontal ISO 2768 style general tolerance table
    iso_ranges = [("0~6", "±0.1", 310.0), ("6~30", "±0.2", 345.0), ("30~120", "±0.3", 385.0), (">120", "±0.5", 425.0)]
    for rl, tl, rx in iso_ranges:
        msp.add_mtext(rl, dxfattribs={"insert": (rx, -35.0), "char_height": 3.0})
        msp.add_mtext(tl, dxfattribs={"insert": (rx, -44.0), "char_height": 3.0})

    doc.saveas(str(path))
    return path


def test_gap08_gap15_view_separation_and_topology(tmp_path: Path):
    dxf_path = _build_synthetic_4view_impeller_dxf(tmp_path / "syn_impeller.dxf")
    parser = DxfParserV3()
    doc, ctx, dims = parser.parse_file(str(dxf_path))
    infer = Geometry2DInferV3(doc.modelspace(), ctx)
    topo = infer.get_view_topology()

    assert topo["view_count"] == 4
    assert topo["has_front"] is True
    assert topo["has_right"] is True
    assert topo["has_back"] is True
    assert topo["has_section"] is True
    assert topo["is_all_faces_housing"] is False
    assert len(topo["view_bboxes"]) == 4

    # Verify DIAMETER dims (whose defpoint2/3 are [0,0]) route to front/back, NOT section!
    by_nom = {round(d.nominal_value, 1): infer.infer_dimension(d, dims) for d in dims}
    assert by_nom[110.0]["view_type"] == "front"
    assert by_nom[20.0]["view_type"] == "back"
    assert by_nom[22.0]["view_type"] == "section"
    assert by_nom[40.0]["view_type"] == "section"


def test_gap15_all_faces_housing_and_insert_cpk_symbols(tmp_path: Path):
    dxf_path = _build_synthetic_6view_housing_dxf(tmp_path / "syn_housing.dxf")
    parser = DxfParserV3()
    doc, ctx, dims = parser.parse_file(str(dxf_path))
    infer = Geometry2DInferV3(doc.modelspace(), ctx)
    topo = infer.get_view_topology()

    assert topo["view_count"] == 7
    assert topo["has_front"] is True
    assert topo["has_back"] is True
    assert topo["has_top"] is True
    assert topo["has_bottom"] is True
    assert topo["has_left"] is True
    assert topo["has_right"] is True
    assert topo["has_section"] is True
    assert topo["is_all_faces_housing"] is True

    # Verify INSERT block CPK hexagon & FAI circle association
    by_nom = {round(d.nominal_value, 1): d for d in dims}
    assert by_nom[120.0].is_critical_cpk is True
    assert by_nom[120.0].cpk_symbol == "<01>"
    assert by_nom[25.0].is_critical_cpk is True
    assert by_nom[25.0].cpk_symbol == "(02)"

    # Verify horizontal ISO 2768 general tolerance table parsing
    assert [r["range_label"] for r in ctx.general_tolerance_table] == ["0~6", "6~30", "30~120", ">120"]
    assert [r["tol_mm"] for r in ctx.general_tolerance_table] == [0.1, 0.2, 0.3, 0.5]


def test_gap06_gap07_gap10_spatial_cpk_callouts_and_tolerance_table(tmp_path: Path):
    dxf_path = _build_synthetic_4view_impeller_dxf(tmp_path / "syn_impeller_full.dxf")
    parser = DxfParserV3()
    doc, ctx, dims = parser.parse_file(str(dxf_path))
    infer = Geometry2DInferV3(doc.modelspace(), ctx)

    # GAP-06: Spatial CPK hexagon & FAI circle association (and GD&T frame exclusion!)
    by_nom = {round(d.nominal_value, 1): d for d in dims}
    assert by_nom[22.0].is_critical_cpk is True
    assert by_nom[22.0].cpk_symbol == "<A>"
    assert by_nom[40.0].is_critical_cpk is True
    assert by_nom[40.0].cpk_symbol == "(C)"
    assert by_nom[110.0].is_critical_cpk is True
    assert by_nom[110.0].cpk_symbol == "(G)"
    # Back dim Ø20 has no marker; GD&T (E) must not leak onto it
    assert by_nom[20.0].is_critical_cpk is False
    assert by_nom[20.0].cpk_symbol == ""

    # GAP-07: Local process callouts with MIF decoding, leader_tip, and view_type
    callouts = ctx.process_callouts
    assert len(callouts) == 2
    by_txt = {c["text"]: c for c in callouts}
    assert "反光點深度0.5mm (鏡面處理)" in by_txt
    assert by_txt["反光點深度0.5mm (鏡面處理)"]["view_type"] == "front"
    assert by_txt["反光點深度0.5mm (鏡面處理)"]["leader_tip"] == [90.0, 180.0]
    assert "12*補土槽" in by_txt
    assert by_txt["12*補土槽"]["view_type"] == "back"
    assert by_txt["12*補土槽"]["leader_tip"] == [295.0, 150.0]

    # GAP-10: Two-column RANGE | TOLERANCE table sorted ascending
    assert len(ctx.general_tolerance_table) == 5
    assert ctx.general_tolerance_table[0] == {"range_label": "30 BELOW", "tol_label": "±0.1", "tol_mm": 0.1}
    assert ctx.general_tolerance_table[-1] == {"range_label": "201 ABOVE", "tol_label": "±0.3", "tol_mm": 0.3}


def test_schema_store_migration_read_helpers_and_staged_reindex(tmp_path: Path):
    dxf_path = _build_synthetic_4view_impeller_dxf(tmp_path / "syn_impeller_db.dxf")
    db_path = tmp_path / "legacy_pre_f2.db"

    # Build a legacy pre-F2 database lacking view_topology_json, general_tolerance_table_json, cpk_symbol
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
            view_count INTEGER DEFAULT 1,
            dim_count INTEGER DEFAULT 4,
            notes_excerpt TEXT,
            process_callouts_json TEXT DEFAULT '[]',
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
        """
    )

    # Seed with actual handles from synthetic DXF to verify handle-matched non-destructive update
    _, _, dims = DxfParserV3().parse_file(str(dxf_path))
    conn.execute(
        "INSERT INTO drawings (drawing_file, dxf_path, part_number, title_raw, part_family, material_process, view_count, dim_count) "
        "VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
        (dxf_path.name, str(dxf_path), "SYN001", "葉輪組件", "BLADE_IMPELLER", "PLASTIC_INJECTION", len(dims)),
    )
    for i, d in enumerate(dims):
        conn.execute(
            "INSERT INTO tolerance_cases (case_id, drawing_file, entity_handle, dim_type, dimension_category, nominal_value, "
            "is_critical_cpk, cpk_marker, tol_mode, drawing_domain, part_family, material_process, feature_role, view_type, "
            "evidence_tier, confidence, retrieval_eligible) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, '', 'NONE', 'CORE_MECHANICAL', 'BLADE_IMPELLER', 'PLASTIC_INJECTION', 'outer_diameter', 'SECTION', 'AUTO_2D_HIGH', 0.9, 1)",
            (f"c_{i}", dxf_path.name, d.entity_handle, d.dim_type, d.dimension_category, d.nominal_value),
        )
    conn.execute("INSERT INTO bom_documents VALUES ('b1', 'test_bom')")
    conn.commit()
    conn.close()

    # Run staged non-destructive Phase F2 re-index
    report = reindex_database_phase_f2(db_path, workers=1)
    assert report["swapped"] is True
    assert report["parsed_ok"] == 1
    assert report["parse_errors"] == 0
    assert Path(str(db_path) + ".bak_pre_f2").is_file()
    assert not Path(str(db_path) + ".f2_staging.db").exists()

    # Verify HistoricalStore read helpers & zero loss of bom_documents
    store = HistoricalStore(db_path)
    assert isinstance(store, HistoricalToleranceStoreV3)
    meta = store.get_drawing_metadata(dxf_path.name)
    assert meta is not None
    assert meta["view_count"] == 4
    assert meta["view_topology"]["has_front"] is True
    assert meta["view_topology"]["has_back"] is True
    assert meta["view_topology"]["has_section"] is True
    assert len(meta["general_tolerance_table"]) == 5
    assert len(meta["process_callouts"]) == 2

    d_meta, cases = store.get_drawing_cases(dxf_path.name, include_general_tol=True)
    assert d_meta is not None
    assert d_meta["view_topology"]["view_count"] == 4
    assert len(cases) == len(dims)
    by_nom = {round(c["nominal_value"], 1): c for c in cases}
    assert by_nom[22.0]["cpk_symbol"] == "<A>"
    assert by_nom[22.0]["is_critical_cpk"] == 1
    assert by_nom[22.0]["view_type"] == "section"
    assert by_nom[110.0]["cpk_symbol"] == "(G)"
    assert by_nom[110.0]["view_type"] == "front"
    assert by_nom[20.0]["view_type"] == "back"

    # Extra unrelated tables preserved intact
    c2 = sqlite3.connect(str(db_path))
    assert c2.execute("SELECT COUNT(*) FROM bom_documents").fetchone()[0] == 1
    c2.close()
