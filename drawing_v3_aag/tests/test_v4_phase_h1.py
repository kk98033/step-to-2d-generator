"""Self-contained synthetic unit & integration tests for V4 Phase H1:
- H1-1: Partial ELLIPSE slivers with huge major radius do NOT collapse adjacent views;
        ARC exact tight bbox in _entity_raw_bbox and _extract_primitive.
- H1-2: Segmented collinear rim border stripping on layer "0" with zone ticks;
        Empty-space bridge-line breaking without breaking shaft or rectangular outlines.
- H1-3: Unlabeled multi-blade rotor thin side/bottom view carrying internal %%C / Ø
        bore/hub dimensions classified as is_section=True with section_inference tag
        (while flat rectangular covers without internal diameter dims stay ortho).
- H1-4: _clean_mtext strips \\pxt5;, \\pxql;, \\pi1; cleanly with zero leaked tokens.
- H1-5: Staged non-destructive Phase H1 DB re-index updates notes_excerpt, callouts,
        view_topology (with section_inference), and tolerance_cases with zero row loss.
"""

from __future__ import annotations

import math
import sqlite3
from pathlib import Path

import ezdxf

from drawing_v3_aag.historical_v3.bom_store import _decode_dxf_mtext_preserve_newlines
from drawing_v3_aag.historical_v3.dxf_parser_v3 import DxfParserV3, _clean_mtext
from drawing_v3_aag.historical_v3.geometry_2d_infer_v3 import Geometry2DInferV3
from drawing_v3_aag.historical_v3.schema_store import HistoricalStore
from drawing_v3_aag.tools.reindex_v4_phase_h1 import reindex_database_phase_h1


def _add_rect(msp, x0: float, y0: float, x1: float, y1: float, layer: str = "0") -> None:
    msp.add_line((x0, y0), (x1, y0), dxfattribs={"layer": layer})
    msp.add_line((x1, y0), (x1, y1), dxfattribs={"layer": layer})
    msp.add_line((x1, y1), (x0, y1), dxfattribs={"layer": layer})
    msp.add_line((x0, y1), (x0, y0), dxfattribs={"layer": layer})


def test_h1_1_partial_ellipse_slivers_do_not_collapse_views(tmp_path: Path):
    """Tiny partial ELLIPSE slivers with huge major_axis must keep tight bboxes and NEVER bridge views."""
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()

    # View 1: Front 80x80 at [0..80, 0..80]
    _add_rect(msp, 0.0, 0.0, 80.0, 80.0, layer="0")
    msp.add_circle((40.0, 40.0), radius=28.0, dxfattribs={"layer": "0"})

    # View 2: Back 80x80 at [140..220, 0..80]
    _add_rect(msp, 140.0, 0.0, 220.0, 80.0, layer="0")
    msp.add_circle((180.0, 40.0), radius=28.0, dxfattribs={"layer": "0"})

    # View 3: Right side 20x80 at [280..300, 0..80]
    _add_rect(msp, 280.0, 0.0, 300.0, 80.0, layer="0")
    msp.add_line((290.0, 0.0), (290.0, 80.0), dxfattribs={"layer": "0"})

    # View 4: Bottom section 80x20 at [0..-80 -> y=-60..-40]
    _add_rect(msp, 0.0, -60.0, 80.0, -40.0, layer="0")
    msp.add_text("SECTION A-A", dxfattribs={"insert": (25.0, -68.0), "height": 3.0, "layer": "NOTES"})

    # Add tiny partial ELLIPSE slivers with giant major_axis (r_maj = 5000mm!)
    # whose real curve segment sits cleanly inside View 1 (around x=40, y=68)
    # Center far away at (40, -4932), major_axis=(0, 5000), t in [-0.0001, 0.0001] => ~1mm arc at (40, 68)
    e_sliver1 = msp.add_ellipse(
        center=(40.0, -4932.0),
        major_axis=(0.0, 5000.0),
        ratio=0.65,
        start_param=-0.0001,
        end_param=0.0001,
        dxfattribs={"layer": "0"},
    )
    # Also test mirrored extrusion (0, 0, -1) partial ellipse sitting inside View 2
    e_sliver2 = msp.add_ellipse(
        center=(180.0, 40.0),
        major_axis=(120.0, 0.0),
        ratio=0.40,
        start_param=1.55,
        end_param=1.59,
        dxfattribs={"layer": "0", "extrusion": (0.0, 0.0, -1.0)},
    )
    # And a genuine full closed circular ellipse (ratio=1.0) inside View 2 — stays CIRCLE
    msp.add_ellipse(
        center=(180.0, 40.0),
        major_axis=(12.0, 0.0),
        ratio=1.0,
        start_param=0.0,
        end_param=2.0 * math.pi,
        dxfattribs={"layer": "0"},
    )

    # Verify _entity_raw_bbox is tight for the giant-radius sliver (< 2 mm, NOT 10,000 mm!)
    rb1 = Geometry2DInferV3._entity_raw_bbox(e_sliver1)
    assert rb1 is not None
    assert (rb1[2] - rb1[0]) < 2.0 and (rb1[3] - rb1[1]) < 2.0
    assert 38.0 <= rb1[0] <= 42.0 and 66.0 <= rb1[1] <= 70.0

    rb2 = Geometry2DInferV3._entity_raw_bbox(e_sliver2)
    assert rb2 is not None
    assert (rb2[2] - rb2[0]) < 10.0 and (rb2[3] - rb2[1]) < 5.0
    # Under extrusion=(0,0,-1), minor_axis points to -Y so t~pi/2 lands near y = 40 - 48 = -8
    assert rb2[3] < 0.0

    dxf_path = tmp_path / "syn_partial_ellipse.dxf"
    doc.saveas(str(dxf_path))

    doc_r, ctx, dims = DxfParserV3().parse_file(str(dxf_path))
    infer = Geometry2DInferV3(doc_r.modelspace(), ctx, dims=dims)
    topo = infer.get_view_topology()

    assert topo["view_count"] == 4
    assert topo["has_front"] is True
    assert topo["has_back"] is True
    assert topo["has_section"] is True
    for v in topo["views"]:
        assert v["width"] <= 85.0 and v["height"] <= 85.0


def test_h1_1_arc_exact_tight_bbox():
    """ARC _entity_raw_bbox and _extract_primitive must compute exact tight bbox via cardinal angles."""
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()

    # 1. Tiny 0.2-deg arc with huge radius 2000mm -> must NOT yield 4000x4000 full-circle bbox!
    a_tiny = msp.add_arc(center=(0.0, 0.0), radius=2000.0, start_angle=43.0, end_angle=43.2)
    bb_tiny = Geometry2DInferV3._entity_raw_bbox(a_tiny)
    assert bb_tiny is not None
    assert (bb_tiny[2] - bb_tiny[0]) < 10.0
    assert (bb_tiny[3] - bb_tiny[1]) < 10.0
    assert bb_tiny[0] > 1400.0 and bb_tiny[1] > 1300.0

    # 2. Wrap-around arc crossing 0 deg: 350 -> 10 deg, R=100 at (0,0) -> xmax must reach exact 100.0
    a_wrap = msp.add_arc(center=(0.0, 0.0), radius=100.0, start_angle=350.0, end_angle=10.0)
    bb_wrap = Geometry2DInferV3._entity_raw_bbox(a_wrap)
    assert bb_wrap is not None
    assert abs(bb_wrap[2] - 100.0) < 1e-4
    assert bb_wrap[0] > 98.0
    assert abs(bb_wrap[1] - (-100.0 * math.sin(math.radians(10.0)))) < 1e-4
    assert abs(bb_wrap[3] - (100.0 * math.sin(math.radians(10.0)))) < 1e-4

    # 3. 270-deg arc 0 -> 270 deg, R=50 at (10, 20) -> includes 90 deg & 180 deg cardinals
    a_270 = msp.add_arc(center=(10.0, 20.0), radius=50.0, start_angle=0.0, end_angle=270.0)
    bb_270 = Geometry2DInferV3._entity_raw_bbox(a_270)
    assert bb_270 is not None
    assert abs(bb_270[0] - (-40.0)) < 1e-4
    assert abs(bb_270[1] - (-30.0)) < 1e-4
    assert abs(bb_270[2] - 60.0) < 1e-4
    assert abs(bb_270[3] - 70.0) < 1e-4

    # 4. Top-cap arc 45 -> 135 deg, R=100 at (0,0) -> includes ONLY 90 deg cardinal
    a_top = msp.add_arc(center=(0.0, 0.0), radius=100.0, start_angle=45.0, end_angle=135.0)
    bb_top = Geometry2DInferV3._entity_raw_bbox(a_top)
    assert bb_top is not None
    assert abs(bb_top[3] - 100.0) < 1e-4
    assert abs(bb_top[1] - 100.0 * math.sin(math.radians(45.0))) < 1e-4
    assert abs(bb_top[0] - (-100.0 * math.cos(math.radians(45.0)))) < 1e-4
    assert abs(bb_top[2] - (100.0 * math.cos(math.radians(45.0)))) < 1e-4

    # 5. Non-normalized negative start_angle (-5 -> 358 deg = true 3 deg sweep, NOT 360 deg!)
    a_nonnorm = msp.add_arc(center=(0.0, 0.0), radius=100.0, start_angle=-5.0, end_angle=358.0)
    bb_nn = Geometry2DInferV3._entity_raw_bbox(a_nonnorm)
    assert bb_nn is not None
    assert bb_nn[0] > 99.0 and bb_nn[2] < 100.0
    assert bb_nn[1] > -9.0 and bb_nn[3] < -3.0


def test_h1_1_ellipse_zero_end_param_and_zero_ratio_edge_cases():
    """ELLIPSE falsy zero values (end_param=0.0, start=end=0.0, ratio=0.0) must NEVER fall back to 2*pi or 1.0."""
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()

    # 1. Tiny partial arc ending at exact end_param == 0.0 (start=-0.001, end=0.0) with huge R=5000
    e_end0 = msp.add_ellipse(
        center=(0.0, 0.0),
        major_axis=(5000.0, 0.0),
        ratio=0.5,
        start_param=-0.001,
        end_param=0.0,
    )
    res_end0 = Geometry2DInferV3._ellipse_sample_geometry(e_end0)
    assert res_end0 is not None
    mode, bbox, _c, _r, _pts, poly_len, span_eff = res_end0
    assert mode == "POLY"
    assert abs(span_eff - 0.001) < 1e-6
    assert (bbox[2] - bbox[0]) < 1.0 and (bbox[3] - bbox[1]) < 5.0
    assert bbox[0] > 4999.0 and poly_len < 5.0

    # 2. Degenerate zero-span ellipse (start=0.0, end=0.0) -> skipped (None)
    e_deg = msp.add_ellipse(
        center=(10.0, 20.0),
        major_axis=(100.0, 0.0),
        ratio=1.0,
        start_param=0.0,
        end_param=0.0,
    )
    assert Geometry2DInferV3._ellipse_sample_geometry(e_deg) is None
    assert Geometry2DInferV3._entity_raw_bbox(e_deg) is None

    # 3. Degenerate flat ellipse (ratio=0.0, full sweep) -> flat chord POLY along major axis, NOT full CIRCLE!
    e_flat = msp.add_ellipse(
        center=(0.0, 0.0),
        major_axis=(50.0, 0.0),
        ratio=0.0,
        start_param=0.0,
        end_param=2.0 * math.pi,
    )
    # Force exact 0.0 in case ezdxf clamps on construction
    e_flat.dxf.ratio = 0.0
    res_flat = Geometry2DInferV3._ellipse_sample_geometry(e_flat)
    assert res_flat is not None
    f_mode, f_bbox, *_ = res_flat
    assert f_mode == "POLY"
    assert abs(f_bbox[0] - (-50.0)) < 1.0 and abs(f_bbox[2] - 50.0) < 1.0
    assert (f_bbox[3] - f_bbox[1]) < 1e-3


def test_h1_2_segmented_rim_border_stripping_on_layer_0(tmp_path: Path):
    """Segmented outer sheet border + zone ticks on layer '0' must be stripped while preserving internal views."""
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()

    # Outer sheet border [0..400, 0..280] broken into 8 short collinear segments per edge on layer "0"
    for i in range(8):
        x0, x1 = i * 50.0, (i + 1) * 50.0
        msp.add_line((x0, 0.0), (x1, 0.0), dxfattribs={"layer": "0"})
        msp.add_line((x0, 280.0), (x1, 280.0), dxfattribs={"layer": "0"})
        # Rim zone tick marks inside 2.5% outer margin
        if i > 0:
            msp.add_line((x0, 0.0), (x0, 5.0), dxfattribs={"layer": "0"})
            msp.add_line((x0, 275.0), (x0, 280.0), dxfattribs={"layer": "0"})
    for j in range(7):
        y0, y1 = j * 40.0, (j + 1) * 40.0
        msp.add_line((0.0, y0), (0.0, y1), dxfattribs={"layer": "0"})
        msp.add_line((400.0, y0), (400.0, y1), dxfattribs={"layer": "0"})
        if j > 0:
            msp.add_line((0.0, y0), (5.0, y0), dxfattribs={"layer": "0"})
            msp.add_line((395.0, y0), (400.0, y0), dxfattribs={"layer": "0"})

    # Two separate internal part views well inside the border
    _add_rect(msp, 60.0, 90.0, 140.0, 170.0, layer="0")
    msp.add_circle((100.0, 130.0), radius=24.0, dxfattribs={"layer": "0"})
    msp.add_circle((100.0, 130.0), radius=10.0, dxfattribs={"layer": "0"})

    _add_rect(msp, 210.0, 90.0, 230.0, 170.0, layer="0")
    msp.add_line((216.0, 90.0), (216.0, 170.0), dxfattribs={"layer": "0"})
    msp.add_line((224.0, 90.0), (224.0, 170.0), dxfattribs={"layer": "0"})

    dxf_path = tmp_path / "syn_segmented_border.dxf"
    doc.saveas(str(dxf_path))

    doc_r, ctx, dims = DxfParserV3().parse_file(str(dxf_path))
    infer = Geometry2DInferV3(doc_r.modelspace(), ctx, dims=dims)
    topo = infer.get_view_topology()

    assert topo["view_count"] == 2
    widths = sorted(round(v["width"], 1) for v in topo["views"])
    assert widths == [20.0, 80.0]


def test_h1_2_empty_space_bridge_line_broken_without_breaking_shaft(tmp_path: Path):
    """Isolated empty-space bridge line between two dense views is broken, while single-view shaft stays intact."""
    # Part A: Two dense views bridged by one isolated line across 60mm whitespace
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    _add_rect(msp, 0.0, 0.0, 50.0, 50.0, layer="0")
    for k in range(5):
        msp.add_line((45.0, 20.0 + k * 2.0), (50.0, 20.0 + k * 2.0), dxfattribs={"layer": "0"})
    _add_rect(msp, 110.0, 0.0, 160.0, 50.0, layer="0")
    for k in range(5):
        msp.add_line((110.0, 20.0 + k * 2.0), (115.0, 20.0 + k * 2.0), dxfattribs={"layer": "0"})
    # Stray isolated bridge line spanning x=50 -> x=110 at y=25
    msp.add_line((50.0, 25.0), (110.0, 25.0), dxfattribs={"layer": "0"})

    p_bridge = tmp_path / "syn_bridge.dxf"
    doc.saveas(str(p_bridge))
    doc_r, ctx, dims = DxfParserV3().parse_file(str(p_bridge))
    topo = Geometry2DInferV3(doc_r.modelspace(), ctx, dims=dims).get_view_topology()
    assert topo["view_count"] == 2
    assert all(abs(v["width"] - 50.0) < 0.2 for v in topo["views"])

    # Part B: Single-view long shaft (40 x 4 mm) with parallel top/bottom walls MUST remain 1 intact view
    doc_s = ezdxf.new("R2010")
    msp_s = doc_s.modelspace()
    _add_rect(msp_s, 0.0, 0.0, 40.0, 4.0, layer="0")
    msp_s.add_line((5.0, 0.0), (5.0, 4.0), dxfattribs={"layer": "0"})
    msp_s.add_line((35.0, 0.0), (35.0, 4.0), dxfattribs={"layer": "0"})
    p_shaft = tmp_path / "syn_shaft_intact.dxf"
    doc_s.saveas(str(p_shaft))
    doc_sr, ctx_s, dims_s = DxfParserV3().parse_file(str(p_shaft))
    topo_s = Geometry2DInferV3(doc_sr.modelspace(), ctx_s, dims=dims_s).get_view_topology()
    assert topo_s["view_count"] == 1
    assert abs(topo_s["views"][0]["width"] - 40.0) < 0.1
    assert abs(topo_s["views"][0]["height"] - 4.0) < 0.1


def test_h1_3_unlabeled_rotor_side_cross_section_classifier(tmp_path: Path):
    """Thin orthogonal companion to a circular multi-blade rotor with internal %%C dims -> is_section=True."""
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()

    # Circular FRONT rotor view centered at (50, 50), OD = 60mm, with 20 radial blades (ZERO section labels/hatches)
    msp.add_circle((50.0, 50.0), radius=30.0, dxfattribs={"layer": "0"})
    msp.add_circle((50.0, 50.0), radius=14.0, dxfattribs={"layer": "0"})
    msp.add_circle((50.0, 50.0), radius=11.0, dxfattribs={"layer": "0"})
    for k in range(20):
        ang = 2.0 * math.pi * k / 20.0
        msp.add_line(
            (50.0 + 14.0 * math.cos(ang), 50.0 + 14.0 * math.sin(ang)),
            (50.0 + 30.0 * math.cos(ang), 50.0 + 30.0 * math.sin(ang)),
            dxfattribs={"layer": "0"},
        )

    # Thin RIGHT cross-section view (6 x 60 mm) at [115..121, 20..80] — NO label, NO hatch
    _add_rect(msp, 115.0, 20.0, 121.0, 80.0, layer="0")
    msp.add_line((117.0, 36.0), (121.0, 36.0), dxfattribs={"layer": "0"})
    msp.add_line((117.0, 64.0), (121.0, 64.0), dxfattribs={"layer": "0"})
    msp.add_line((117.0, 39.0), (117.0, 61.0), dxfattribs={"layer": "0"})

    # Thin BOTTOM profile view (60 x 6 mm) at [20..80, -16..-10] carrying only outer OD %%C60
    _add_rect(msp, 20.0, -16.0, 80.0, -10.0, layer="0")
    msp.add_line((20.0, -13.0), (80.0, -13.0), dxfattribs={"layer": "0"})

    # Internal %%C bore/hub diameters (< 0.70 * 60 = 42mm) + internal axial step on the RIGHT view
    d_hub = msp.add_linear_dim(
        base=(130.0, 50.0), p1=(117.0, 36.0), p2=(117.0, 64.0), angle=90.0, text="%%C<>", override={"dimtxt": 2.5}
    )
    d_hub.render()
    d_bore = msp.add_linear_dim(
        base=(138.0, 50.0), p1=(117.0, 39.0), p2=(117.0, 61.0), angle=90.0, text="%%C<>", override={"dimtxt": 2.5}
    )
    d_bore.render()
    d_step = msp.add_linear_dim(
        base=(119.0, 88.0), p1=(117.0, 50.0), p2=(121.0, 50.0), angle=0.0, override={"dimtxt": 2.5}
    )
    d_step.render()

    # Outer OD %%C60 on the BOTTOM view (NOT internal -> bottom stays ortho)
    d_od = msp.add_linear_dim(
        base=(50.0, -24.0), p1=(20.0, -16.0), p2=(80.0, -16.0), angle=0.0, text="%%C<>", override={"dimtxt": 2.5}
    )
    d_od.render()

    dxf_path = tmp_path / "syn_unlabeled_rotor.dxf"
    doc.saveas(str(dxf_path))

    doc_r, ctx, dims = DxfParserV3().parse_file(str(dxf_path))
    infer = Geometry2DInferV3(doc_r.modelspace(), ctx, dims=dims)
    topo = infer.get_view_topology()

    assert topo["view_count"] == 3
    assert topo["has_front"] is True
    assert topo["has_section"] is True
    sec_views = [v for v in topo["views"] if v["is_section"]]
    assert len(sec_views) == 1
    assert sec_views[0]["section_inference"] == "unlabeled_rotor_internal_dims"
    assert abs(sec_views[0]["width"] - 6.0) < 0.2 and abs(sec_views[0]["height"] - 60.0) < 0.2

    # Circular plan view MUST stay front (never turned into section)
    front_views = [v for v in topo["views"] if v["view_type"] == "front"]
    assert len(front_views) == 1 and front_views[0]["is_section"] is False


def test_h1_4_clean_mtext_strips_paragraph_control_codes():
    """_clean_mtext must strip \\pxt5;, \\pxql;, \\pi1;, \\pl2,t2; cleanly without leaking tokens."""
    assert _clean_mtext(r"{\pxt5;LABEL TEXT 100}") == "LABEL TEXT 100"
    assert _clean_mtext(r"\pxql;\fArial|b0;NOTE:\P1. DEBURR ALL EDGES\~OK") == "NOTE: 1. DEBURR ALL EDGES OK"
    assert _clean_mtext(r"\pi1;\pt4,8;SURFACE FINISH Ra0.8") == "SURFACE FINISH Ra0.8"
    assert _clean_mtext(r"{\pxi-2,l2,t2;1. RoHS COMPLIANT\P2. NO BURR}") == "1. RoHS COMPLIANT 2. NO BURR"
    for sample in (
        r"\pxt5;SAMPLE CALLOUT",
        r"{\pxql;LEFT ALIGNED}",
        r"\pi1;INDENTED ITEM",
    ):
        cleaned = _clean_mtext(sample)
        assert "xt5;" not in cleaned
        assert "xql;" not in cleaned
        assert "i1;" not in cleaned

    # Twin bug in bom_store._decode_dxf_mtext_preserve_newlines:
    # Must strip \pxt...;, \pxql;, \pt...;, \pi...; BEFORE \P newline replacement
    raw_notes = (
        r"\pxt1.8078;{\fArial|b0;NOTES:\P1. DEBURR ALL EDGES}\P"
        r"\pt8.5434;2. SURFACE FINISH Ra0.8\P"
        r"\pxql;\pi-2,l2;3. RoHS 2.0 COMPLIANT"
    )
    decoded_notes = _decode_dxf_mtext_preserve_newlines(raw_notes)
    for forbidden in ("xt1.8078;", "t8.5434;", "xql;", "i-2,l2;"):
        assert forbidden not in decoded_notes
    lines = decoded_notes.splitlines()
    assert lines == [
        "NOTES:",
        "1. DEBURR ALL EDGES",
        "2. SURFACE FINISH Ra0.8",
        "3. RoHS 2.0 COMPLIANT",
    ]


def test_h1_5_staged_reindex_phase_h1_updates_notes_and_section(tmp_path: Path):
    """Phase H1 staged re-index refreshes notes_excerpt, callouts, view_topology, and tolerance_cases safely."""
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()

    # Build a synthetic rotor with \pxt5; in NOTES and process callout
    msp.add_circle((50.0, 50.0), radius=25.0, dxfattribs={"layer": "0"})
    msp.add_circle((50.0, 50.0), radius=12.0, dxfattribs={"layer": "0"})
    for k in range(18):
        ang = 2.0 * math.pi * k / 18.0
        msp.add_line(
            (50.0 + 12.0 * math.cos(ang), 50.0 + 12.0 * math.sin(ang)),
            (50.0 + 25.0 * math.cos(ang), 50.0 + 25.0 * math.sin(ang)),
            dxfattribs={"layer": "0"},
        )
    _add_rect(msp, 105.0, 25.0, 111.0, 75.0, layer="0")
    msp.add_line((107.0, 38.0), (111.0, 38.0), dxfattribs={"layer": "0"})
    msp.add_line((107.0, 62.0), (111.0, 62.0), dxfattribs={"layer": "0"})

    d1 = msp.add_linear_dim(
        base=(122.0, 50.0), p1=(107.0, 38.0), p2=(107.0, 62.0), angle=90.0, text="%%C<>", override={"dimtxt": 2.5}
    )
    d1.render()
    d2 = msp.add_linear_dim(
        base=(130.0, 50.0), p1=(107.0, 42.0), p2=(107.0, 58.0), angle=90.0, text="%%C<>", override={"dimtxt": 2.5}
    )
    d2.render()

    msp.add_mtext(
        r"{\pxt5;NOTES:\P1. NO BURR ALLOWED\P2. MATERIAL PBT}",
        dxfattribs={"insert": (-40.0, 95.0), "char_height": 2.5, "layer": "NOTES"},
    )
    msp.add_leader([(50.0, 75.0), (65.0, 88.0)], dxfattribs={"layer": "DIM"})
    msp.add_mtext(r"\pxt5;NO BURR", dxfattribs={"insert": (66.0, 88.0), "char_height": 2.5, "layer": "DIM"})

    dxf_path = tmp_path / "syn_h1_reindex.dxf"
    doc.saveas(str(dxf_path))

    db_path = tmp_path / "h1_test.db"
    store = HistoricalStore(db_path)
    _, _, dims = DxfParserV3().parse_file(str(dxf_path))
    store.upsert_drawing(
        {
            "drawing_file": dxf_path.name,
            "dxf_path": str(dxf_path),
            "part_number": "SYN_ROTOR_H1",
            "part_family": "BLADE_IMPELLER",
            "drawing_domain": "CORE_MECHANICAL",
            "view_count": 1,
            "dim_count": len(dims),
            "notes_excerpt": "xt5;OLD STALE NOTE",
            "process_callouts": [{"text": "xt5;NO BURR", "x": 66.0, "y": 88.0}],
            "view_topology": {},
        }
    )
    store.upsert_cases_batch(
        [
            {
                "case_id": f"c_{i}",
                "drawing_file": dxf_path.name,
                "entity_handle": d.entity_handle,
                "dim_type": d.dim_type,
                "dimension_category": d.dimension_category,
                "nominal_value": d.nominal_value,
                "tol_mode": "NONE",
                "drawing_domain": "CORE_MECHANICAL",
                "part_family": "BLADE_IMPELLER",
                "feature_role": "bore_id",
                "view_type": "right",
                "evidence_tier": "AUTO_2D_HIGH",
                "confidence": 0.9,
                "retrieval_eligible": True,
            }
            for i, d in enumerate(dims)
        ]
    )

    rep = reindex_database_phase_h1(db_path, workers=1)
    assert rep["swapped"] is True
    assert rep["integrity_check"] == "ok"
    assert rep["parse_errors"] == 0
    assert Path(str(db_path) + ".bak_pre_h1").is_file()
    assert not Path(str(db_path) + ".h1_staging.db").exists()

    meta = HistoricalStore(db_path).get_drawing_metadata(dxf_path.name)
    assert meta is not None
    assert meta["view_count"] == 2
    assert meta["view_topology"]["has_section"] is True
    assert any(v.get("section_inference") == "unlabeled_rotor_internal_dims" for v in meta["view_topology"]["views"])
    assert "xt5;" not in (meta.get("notes_excerpt") or "")
    assert all("xt5;" not in (c.get("text") or "") for c in (meta.get("process_callouts") or []))

    conn = sqlite3.connect(str(db_path))
    vtypes = [r[0] for r in conn.execute("SELECT view_type FROM tolerance_cases").fetchall()]
    conn.close()
    assert all(vt == "section" for vt in vtypes)
