"""V5-M6A Unit Tests: 14-Gate Quality Audit (`quality_audit.py`).

Proves that ALL 5 new V5-M6A gates (Gates 10-14) strictly FAIL on defective DXFs
and strictly PASS on clean engineering DXFs:
  - Gate 10: `unanchored_extline_count`
  - Gate 11: `void_leader_count`
  - Gate 12: `collinear_dim_overlap_count`
  - Gate 13: `dimline_text_hit_count`
  - Gate 14: `orphan_centerline_and_title_mismatch_count`
"""

from __future__ import annotations

from pathlib import Path

import ezdxf

from drawing_v3_aag.engine.quality_audit import APPID, audit_v3_dxf


def _new_clean_doc() -> ezdxf.document.Drawing:
    doc = ezdxf.new("R2018")
    doc.units = ezdxf.units.MM
    if APPID not in doc.appids:
        doc.appids.add(APPID)
    for lyr, color, ltype in (
        ("VISIBLE", 7, "CONTINUOUS"),
        ("HIDDEN", 8, "DASHED"),
        ("CENTER", 1, "CENTER"),
        ("DIM", 3, "CONTINUOUS"),
        ("CALLOUT", 3, "CONTINUOUS"),
        ("BORDER", 5, "CONTINUOUS"),
    ):
        if ltype not in doc.linetypes:
            if ltype == "DASHED":
                doc.linetypes.add("DASHED", pattern=[0.6, 0.4, -0.2])
            elif ltype == "CENTER":
                doc.linetypes.add("CENTER", pattern=[1.2, 0.7, -0.15, 0.2, -0.15])
        if lyr not in doc.layers:
            doc.layers.add(lyr, color=color, linetype=ltype)
    return doc


def _add_visible_plate(msp, x0: float = 0.0, y0: float = 0.0, x1: float = 80.0, y1: float = 50.0) -> None:
    msp.add_line((x0, y0), (x1, y0), dxfattribs={"layer": "VISIBLE"})
    msp.add_line((x1, y0), (x1, y1), dxfattribs={"layer": "VISIBLE"})
    msp.add_line((x1, y1), (x0, y1), dxfattribs={"layer": "VISIBLE"})
    msp.add_line((x0, y1), (x0, y0), dxfattribs={"layer": "VISIBLE"})


def _add_linear_dim(msp, p1, p2, base, angle: float = 0.0, dimtxt: float = 2.5):
    dim = msp.add_linear_dim(
        base=base,
        p1=p1,
        p2=p2,
        angle=angle,
        dimstyle="EZDXF",
        override={"dimtxt": dimtxt, "dimasz": 2.2, "dimtad": 1, "dimclrd": 3, "dimclre": 3, "dimclrt": 3},
        dxfattribs={"layer": "DIM"},
    )
    dim.render()
    return dim


# ---------------------------------------------------------------------------
# Gate 10: unanchored_extline_count
# ---------------------------------------------------------------------------


def test_gate10_unanchored_extline_fails_on_void_and_passes_when_anchored(tmp_path: Path):
    # BAD DXF: linear dim anchored at (120, 90) -> (160, 90) in empty black void (far from [0,80]x[0,50])
    doc_bad = _new_clean_doc()
    msp_b = doc_bad.modelspace()
    _add_visible_plate(msp_b, 0.0, 0.0, 80.0, 50.0)
    _add_linear_dim(msp_b, (120.0, 90.0), (160.0, 90.0), base=(140.0, 102.0), angle=0.0)
    p_bad = tmp_path / "gate10_bad.dxf"
    doc_bad.saveas(str(p_bad))
    res_bad = audit_v3_dxf(p_bad, view_part_bboxes={"front": (0.0, 0.0, 80.0, 50.0)}, paper_scale=1.0)
    assert res_bad["unanchored_extline_count"] >= 2
    assert res_bad["gate_results"]["gate_10_anchored_extlines"] is False
    assert res_bad["passed"] is False

    # CLEAN DXF: linear dim anchored directly onto top corners (0, 50) -> (80, 50)
    doc_ok = _new_clean_doc()
    msp_ok = doc_ok.modelspace()
    _add_visible_plate(msp_ok, 0.0, 0.0, 80.0, 50.0)
    _add_linear_dim(msp_ok, (0.0, 50.0), (80.0, 50.0), base=(40.0, 62.0), angle=0.0)
    p_ok = tmp_path / "gate10_ok.dxf"
    doc_ok.saveas(str(p_ok))
    res_ok = audit_v3_dxf(p_ok, view_part_bboxes={"front": (0.0, 0.0, 80.0, 50.0)}, paper_scale=1.0)
    assert res_ok["unanchored_extline_count"] == 0
    assert res_ok["gate_results"]["gate_10_anchored_extlines"] is True
    assert res_ok["passed"] is True
    assert res_ok["gates_total"] == 14
    assert res_ok["gates_passed_count"] == 14


# ---------------------------------------------------------------------------
# Gate 11: void_leader_count
# ---------------------------------------------------------------------------


def test_gate11_void_leader_fails_on_void_and_passes_when_grounded(tmp_path: Path):
    # BAD DXF 1: native LEADER tip floating in void at (130, 85)
    doc_bad = _new_clean_doc()
    msp_b = doc_bad.modelspace()
    _add_visible_plate(msp_b, 0.0, 0.0, 80.0, 50.0)
    msp_b.add_leader([(130.0, 85.0), (145.0, 95.0), (160.0, 95.0)], dxfattribs={"layer": "CALLOUT"})
    p_bad = tmp_path / "gate11_bad_leader.dxf"
    doc_bad.saveas(str(p_bad))
    res_bad = audit_v3_dxf(p_bad, view_part_bboxes={"front": (0.0, 0.0, 80.0, 50.0)}, paper_scale=1.0)
    assert res_bad["void_leader_count"] == 1
    assert res_bad["gate_results"]["gate_11_grounded_leaders"] is False
    assert res_bad["passed"] is False

    # BAD DXF 2: rendered CALLOUT leader + arrowhead tip floating at (40, 25) inside hollow void away from walls
    doc_bad2 = _new_clean_doc()
    msp_b2 = doc_bad2.modelspace()
    _add_visible_plate(msp_b2, 0.0, 0.0, 80.0, 50.0)
    msp_b2.add_solid([(40.0, 25.0), (42.0, 27.0), (43.0, 25.5), (43.0, 25.5)], dxfattribs={"layer": "CALLOUT"})
    msp_b2.add_line((40.0, 25.0), (92.0, 62.0), dxfattribs={"layer": "CALLOUT"})
    msp_b2.add_line((92.0, 62.0), (112.0, 62.0), dxfattribs={"layer": "CALLOUT"})
    msp_b2.add_text("VOID NOTE", dxfattribs={"insert": (93.0, 63.0), "height": 2.2, "layer": "CALLOUT"})
    p_bad2 = tmp_path / "gate11_bad_callout.dxf"
    doc_bad2.saveas(str(p_bad2))
    res_bad2 = audit_v3_dxf(p_bad2, view_part_bboxes={"front": (0.0, 0.0, 80.0, 50.0)}, paper_scale=1.0)
    assert res_bad2["void_leader_count"] == 1
    assert res_bad2["passed"] is False

    # CLEAN DXF: native LEADER tip grounded right on visible edge (80, 40)
    doc_ok = _new_clean_doc()
    msp_ok = doc_ok.modelspace()
    _add_visible_plate(msp_ok, 0.0, 0.0, 80.0, 50.0)
    msp_ok.add_leader([(80.0, 40.0), (92.0, 58.0), (108.0, 58.0)], dxfattribs={"layer": "CALLOUT"})
    p_ok = tmp_path / "gate11_ok.dxf"
    doc_ok.saveas(str(p_ok))
    res_ok = audit_v3_dxf(p_ok, view_part_bboxes={"front": (0.0, 0.0, 80.0, 50.0)}, paper_scale=1.0)
    assert res_ok["void_leader_count"] == 0
    assert res_ok["gate_results"]["gate_11_grounded_leaders"] is True
    assert res_ok["passed"] is True


# ---------------------------------------------------------------------------
# Gate 12: collinear_dim_overlap_count
# ---------------------------------------------------------------------------


def test_gate12_collinear_dim_overlap_fails_on_overlap_and_passes_when_stacked(tmp_path: Path):
    # BAD DXF: two horizontal linear dims on same side at y=60.0 and y=60.6 with overlapping X spans [0, 50] & [10, 80]
    doc_bad = _new_clean_doc()
    msp_b = doc_bad.modelspace()
    _add_visible_plate(msp_b, 0.0, 0.0, 80.0, 50.0)
    msp_b.add_line((10.0, 50.0), (10.0, 40.0), dxfattribs={"layer": "VISIBLE"})
    msp_b.add_line((50.0, 50.0), (50.0, 40.0), dxfattribs={"layer": "VISIBLE"})
    _add_linear_dim(msp_b, (0.0, 50.0), (50.0, 50.0), base=(25.0, 60.0), angle=0.0, dimtxt=2.5)
    _add_linear_dim(msp_b, (10.0, 50.0), (80.0, 50.0), base=(45.0, 60.6), angle=0.0, dimtxt=2.5)
    p_bad = tmp_path / "gate12_bad.dxf"
    doc_bad.saveas(str(p_bad))
    res_bad = audit_v3_dxf(p_bad, view_part_bboxes={"front": (0.0, 0.0, 80.0, 50.0)}, paper_scale=1.0)
    assert res_bad["collinear_dim_overlap_count"] == 1
    assert res_bad["gate_results"]["gate_12_no_collinear_dim_overlap"] is False
    assert res_bad["passed"] is False

    # CLEAN DXF: properly stacked at y=60.0 (inner) and y=68.0 (outer, delta=8.0 >= 2.6*2.5)
    doc_ok = _new_clean_doc()
    msp_ok = doc_ok.modelspace()
    _add_visible_plate(msp_ok, 0.0, 0.0, 80.0, 50.0)
    msp_ok.add_line((10.0, 50.0), (10.0, 40.0), dxfattribs={"layer": "VISIBLE"})
    msp_ok.add_line((50.0, 50.0), (50.0, 40.0), dxfattribs={"layer": "VISIBLE"})
    _add_linear_dim(msp_ok, (0.0, 50.0), (50.0, 50.0), base=(25.0, 60.0), angle=0.0, dimtxt=2.5)
    _add_linear_dim(msp_ok, (10.0, 50.0), (80.0, 50.0), base=(45.0, 68.0), angle=0.0, dimtxt=2.5)
    p_ok = tmp_path / "gate12_ok.dxf"
    doc_ok.saveas(str(p_ok))
    res_ok = audit_v3_dxf(p_ok, view_part_bboxes={"front": (0.0, 0.0, 80.0, 50.0)}, paper_scale=1.0)
    assert res_ok["collinear_dim_overlap_count"] == 0
    assert res_ok["gate_results"]["gate_12_no_collinear_dim_overlap"] is True
    assert res_ok["passed"] is True


# ---------------------------------------------------------------------------
# Gate 13: dimline_text_hit_count
# ---------------------------------------------------------------------------


def test_gate13_dimline_text_hit_fails_when_slicing_text_and_passes_when_clear(tmp_path: Path):
    # BAD DXF: dim line at y=60 slices right through standalone text placed at (20, 58.8) (like HEATPIPE 103.00 slicing "斷"!)
    doc_bad = _new_clean_doc()
    msp_b = doc_bad.modelspace()
    _add_visible_plate(msp_b, 0.0, 0.0, 80.0, 50.0)
    _add_linear_dim(msp_b, (0.0, 50.0), (80.0, 50.0), base=(40.0, 60.0), angle=0.0)
    msp_b.add_text("斷面", dxfattribs={"insert": (16.0, 58.5), "height": 3.0, "layer": "0"})
    p_bad = tmp_path / "gate13_bad.dxf"
    doc_bad.saveas(str(p_bad))
    res_bad = audit_v3_dxf(p_bad, view_part_bboxes={"front": (0.0, 0.0, 80.0, 50.0)}, paper_scale=1.0)
    assert res_bad["dimline_text_hit_count"] >= 1
    assert res_bad["gate_results"]["gate_13_no_dimline_text_hit"] is False
    assert res_bad["passed"] is False

    # CLEAN DXF: text moved cleanly away from the dimension line
    doc_ok = _new_clean_doc()
    msp_ok = doc_ok.modelspace()
    _add_visible_plate(msp_ok, 0.0, 0.0, 80.0, 50.0)
    _add_linear_dim(msp_ok, (0.0, 50.0), (80.0, 50.0), base=(40.0, 60.0), angle=0.0)
    msp_ok.add_text("斷面", dxfattribs={"insert": (92.0, 60.0), "height": 3.0, "layer": "0"})
    p_ok = tmp_path / "gate13_ok.dxf"
    doc_ok.saveas(str(p_ok))
    res_ok = audit_v3_dxf(p_ok, view_part_bboxes={"front": (0.0, 0.0, 80.0, 50.0)}, paper_scale=1.0)
    assert res_ok["dimline_text_hit_count"] == 0
    assert res_ok["gate_results"]["gate_13_no_dimline_text_hit"] is True
    assert res_ok["passed"] is True


# ---------------------------------------------------------------------------
# Gate 14: orphan_centerline_and_title_mismatch_count
# ---------------------------------------------------------------------------


def test_gate14_orphan_centerline_and_title_mismatch_fails_and_passes(tmp_path: Path):
    # BAD DXF 14A: orphaned red CENTER crosshair floating in empty space at (150, 25)
    doc_bad_c = _new_clean_doc()
    msp_bc = doc_bad_c.modelspace()
    _add_visible_plate(msp_bc, 0.0, 0.0, 80.0, 50.0)
    msp_bc.add_line((144.0, 25.0), (156.0, 25.0), dxfattribs={"layer": "CENTER"})
    msp_bc.add_line((150.0, 19.0), (150.0, 31.0), dxfattribs={"layer": "CENTER"})
    p_bad_c = tmp_path / "gate14_bad_orphan.dxf"
    doc_bad_c.saveas(str(p_bad_c))
    res_bad_c = audit_v3_dxf(p_bad_c, view_part_bboxes={"front": (0.0, 0.0, 80.0, 50.0)}, paper_scale=1.0)
    assert res_bad_c["orphan_centerline_count"] == 1
    assert res_bad_c["orphan_centerline_and_title_mismatch_count"] == 1
    assert res_bad_c["gate_results"]["gate_14_no_orphan_centerline_or_title_mismatch"] is False
    assert res_bad_c["passed"] is False

    # BAD DXF 14B: BOTTOM VIEW title sitting directly over SECTION A-A bbox instead of BOTTOM bbox!
    doc_bad_t = _new_clean_doc()
    msp_bt = doc_bad_t.modelspace()
    _add_visible_plate(msp_bt, 0.0, 100.0, 80.0, 150.0)   # bottom view
    _add_visible_plate(msp_bt, 0.0, 0.0, 80.0, 50.0)      # section view
    msp_bt.add_text("BOTTOM VIEW", dxfattribs={"insert": (28.0, 52.0), "height": 3.0, "layer": "BORDER"})
    msp_bt.add_text("SECTION A-A", dxfattribs={"insert": (28.0, -8.0), "height": 3.0, "layer": "BORDER"})
    p_bad_t = tmp_path / "gate14_bad_title.dxf"
    doc_bad_t.saveas(str(p_bad_t))
    res_bad_t = audit_v3_dxf(
        p_bad_t,
        view_part_bboxes={"bottom": (0.0, 100.0, 80.0, 150.0), "section": (0.0, 0.0, 80.0, 50.0)},
        paper_scale=1.0,
    )
    assert res_bad_t["title_mismatch_count"] >= 1
    assert res_bad_t["orphan_centerline_and_title_mismatch_count"] >= 1
    assert res_bad_t["passed"] is False

    # CLEAN DXF: real circle + centered crosshair + properly owned view titles!
    doc_ok = _new_clean_doc()
    msp_ok = doc_ok.modelspace()
    _add_visible_plate(msp_ok, 0.0, 100.0, 80.0, 150.0)
    msp_ok.add_circle((40.0, 125.0), 8.0, dxfattribs={"layer": "VISIBLE"})
    msp_ok.add_line((30.0, 125.0), (50.0, 125.0), dxfattribs={"layer": "CENTER"})
    msp_ok.add_line((40.0, 115.0), (40.0, 135.0), dxfattribs={"layer": "CENTER"})
    _add_visible_plate(msp_ok, 0.0, 0.0, 80.0, 50.0)
    msp_ok.add_text("BOTTOM VIEW", dxfattribs={"insert": (28.0, 92.0), "height": 3.0, "layer": "BORDER"})
    msp_ok.add_text("SECTION A-A", dxfattribs={"insert": (28.0, -8.0), "height": 3.0, "layer": "BORDER"})
    p_ok = tmp_path / "gate14_ok.dxf"
    doc_ok.saveas(str(p_ok))
    res_ok = audit_v3_dxf(
        p_ok,
        view_part_bboxes={"bottom": (0.0, 100.0, 80.0, 150.0), "section": (0.0, 0.0, 80.0, 50.0)},
        paper_scale=1.0,
    )
    assert res_ok["orphan_centerline_count"] == 0
    assert res_ok["title_mismatch_count"] == 0
    assert res_ok["orphan_centerline_and_title_mismatch_count"] == 0
    assert res_ok["gate_results"]["gate_14_no_orphan_centerline_or_title_mismatch"] is True
    assert res_ok["passed"] is True
    assert res_ok["gates_passed_count"] == 14


def test_v5_r2_audit_blindspot_floating_cpk_balloon_gt_12mm(tmp_path: Path):
    """Round-2 Audit Seal A: CPK balloon > 12 mm paper space from nearest dim text MUST fail Gate 5."""
    # BAD DXF: CPK balloon floating 28 mm away from the only dimension!
    doc_bad = _new_clean_doc()
    msp = doc_bad.modelspace()
    _add_visible_plate(msp, 0.0, 0.0, 80.0, 50.0)
    dim = msp.add_linear_dim(base=(40.0, 62.0), p1=(0.0, 50.0), p2=(80.0, 50.0), angle=0.0, dxfattribs={"layer": "DIM"})
    dim.render()
    msp.add_text("05", dxfattribs={"insert": (115.0, 62.0), "height": 2.4, "layer": "CPK_SYMBOL"})
    p_bad = tmp_path / "r2_floating_cpk_bad.dxf"
    doc_bad.saveas(str(p_bad))
    res_bad = audit_v3_dxf(p_bad, view_part_bboxes={"front": (0.0, 0.0, 80.0, 50.0)}, paper_scale=1.0)
    assert res_bad["floating_cpk_count"] >= 1
    assert res_bad["floating_text_count"] >= 1
    assert res_bad["gate_results"]["gate_05_no_floating_text_or_long_shoulder"] is False
    assert res_bad["passed"] is False

    # CLEAN DXF: CPK balloon tightly attached 3.5 mm above/beside its owning dimension text (clear of dim line)!
    doc_ok = _new_clean_doc()
    msp_ok = doc_ok.modelspace()
    _add_visible_plate(msp_ok, 0.0, 0.0, 80.0, 50.0)
    dim_ok = msp_ok.add_linear_dim(base=(40.0, 62.0), p1=(0.0, 50.0), p2=(80.0, 50.0), angle=0.0, dxfattribs={"layer": "DIM"})
    dim_ok.render()
    msp_ok.add_text("05", dxfattribs={"insert": (50.0, 65.0), "height": 2.4, "layer": "CPK_SYMBOL"})
    p_ok = tmp_path / "r2_floating_cpk_ok.dxf"
    doc_ok.saveas(str(p_ok))
    res_ok = audit_v3_dxf(p_ok, view_part_bboxes={"front": (0.0, 0.0, 80.0, 50.0)}, paper_scale=1.0)
    assert res_ok["floating_cpk_count"] == 0
    assert res_ok["passed"] is True, f"Clean CPK failed gates: {res_ok['gate_results']}"


def test_v5_r2_audit_blindspot_vertical_dim_text_leader_clearance_04mm(tmp_path: Path):
    """Round-2 Audit Seal B: Leader/shoulder <= 0.4 mm from rotated 90° vertical dim text MUST fail Gate 3."""
    # BAD DXF: ISO rotated 90° vertical linear dim + CALLOUT leader shoulder skimming 0.20 mm from vertical text!
    iso_ovr = {"dimtih": 0, "dimtoh": 0, "dimtad": 1, "dimtxt": 2.8, "dimdec": 2, "dimzin": 0}
    doc_bad = _new_clean_doc()
    msp = doc_bad.modelspace()
    _add_visible_plate(msp, 0.0, 0.0, 80.0, 50.0)
    dim = msp.add_linear_dim(
        base=(94.0, 25.0), p1=(80.0, 0.0), p2=(80.0, 50.0), angle=90.0, override=iso_ovr, dxfattribs={"layer": "DIM"}
    )
    dim.render()
    # Find exact vertical dim text bbox so our test leader passes strictly 0.20 mm outside it (non-overlapping, < 0.4 mm!)
    from ezdxf import bbox as _ezbbox

    tents = [e for e in dim.dimension.virtual_entities() if e.dxftype() in ("TEXT", "MTEXT")]
    ext = _ezbbox.extents(tents)
    assert ext.has_data
    assert (float(ext.extmax.y) - float(ext.extmin.y)) > 1.3 * (float(ext.extmax.x) - float(ext.extmin.x))
    # Place CALLOUT leader starting on visible edge (80, 48) and running horizontally 0.20 mm above vertical dim text!
    y_skim = float(ext.extmax.y) + 0.20
    msp.add_line((80.0, 48.0), (float(ext.extmin.x) - 2.0, y_skim), dxfattribs={"layer": "CALLOUT"})
    msp.add_line((float(ext.extmin.x) - 2.0, y_skim), (float(ext.extmax.x) + 12.0, y_skim), dxfattribs={"layer": "CALLOUT"})
    msp.add_text("NO BURR", dxfattribs={"insert": (float(ext.extmax.x) + 4.0, y_skim + 1.0), "height": 2.4, "layer": "CALLOUT"})
    p_bad = tmp_path / "r2_vert_dim_clearance_bad.dxf"
    doc_bad.saveas(str(p_bad))
    res_bad = audit_v3_dxf(p_bad, view_part_bboxes={"front": (0.0, 0.0, 80.0, 50.0)}, paper_scale=1.0)
    assert res_bad["leader_text_intersection_count"] >= 1
    assert res_bad["gate_results"]["gate_03_leader_text_hits"] is False
    assert res_bad["passed"] is False

    # CLEAN DXF: Same rotated 90° vertical dim, callout routed cleanly 4.0 mm above with ample clearance!
    doc_ok = _new_clean_doc()
    msp_ok = doc_ok.modelspace()
    _add_visible_plate(msp_ok, 0.0, 0.0, 80.0, 50.0)
    dim_ok = msp_ok.add_linear_dim(
        base=(94.0, 25.0), p1=(80.0, 0.0), p2=(80.0, 50.0), angle=90.0, override=iso_ovr, dxfattribs={"layer": "DIM"}
    )
    dim_ok.render()
    msp_ok.add_line((80.0, 50.0), (105.0, 58.0), dxfattribs={"layer": "CALLOUT"})
    msp_ok.add_line((105.0, 58.0), (125.0, 58.0), dxfattribs={"layer": "CALLOUT"})
    msp_ok.add_text("NO BURR", dxfattribs={"insert": (106.0, 59.0), "height": 2.4, "layer": "CALLOUT"})
    p_ok = tmp_path / "r2_vert_dim_clearance_ok.dxf"
    doc_ok.saveas(str(p_ok))
    res_ok = audit_v3_dxf(p_ok, view_part_bboxes={"front": (0.0, 0.0, 80.0, 50.0)}, paper_scale=1.0)
    assert res_ok["leader_text_intersection_count"] == 0
    assert res_ok["passed"] is True, f"Clean vertical dim failed gates: {res_ok['gate_results']}"


def test_v5_r2_audit_blindspot_scale_collapse_under_1_to_10(tmp_path: Path):
    """Round-2 Audit Seal C: paper_scale < 0.10 (e.g. 1:20) on a < 450 mm part MUST flag scale_collapse_detected."""
    doc = _new_clean_doc()
    msp = doc.modelspace()
    _add_visible_plate(msp, 0.0, 0.0, 150.0, 80.0)
    p_dxf = tmp_path / "r2_scale_collapse.dxf"
    doc.saveas(str(p_dxf))

    # BAD: 1:20 (0.05) on a 150 mm part -> MUST FAIL Gate 9!
    res_bad = audit_v3_dxf(p_dxf, view_part_bboxes={"front": (0.0, 0.0, 150.0, 80.0)}, paper_scale=0.05)
    assert res_bad["scale_collapse_detected"] is True
    assert res_bad["gate_results"]["gate_09_detail_b_and_cad_standards"] is False
    assert res_bad["passed"] is False

    # CLEAN: 1:2 (0.50) on the exact same 150 mm part -> MUST PASS all 14 gates!
    res_ok = audit_v3_dxf(p_dxf, view_part_bboxes={"front": (0.0, 0.0, 150.0, 80.0)}, paper_scale=0.50)
    assert res_ok["scale_collapse_detected"] is False
    assert res_ok["gate_results"]["gate_09_detail_b_and_cad_standards"] is True
    assert res_ok["passed"] is True
    assert res_ok["gates_passed_count"] == 14
