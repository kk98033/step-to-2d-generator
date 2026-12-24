"""V5.9 / V5.9.1 Forcecon-Authentic Balloon System (Dual/Unified Numbering, Dual/Yellow Colors,
Clockwise Reading Order, BOM Hardening & Default-Off, Notes #2 Legend) + Track 4 Backend
(A3 PaperSpace Hotspots, True Arc Interactive 2D Edges <=600, USER_2D_PICK Cross-Model Learning)
+ Blind-Hole Layer Routing Integration Tests.
"""

from __future__ import annotations

import json
import math
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import ezdxf
import pytest

from drawing_v3_aag.engine.personalization_store import V3PersonalizationStore
from drawing_v3_aag.engine.v3_main import V3EngineService
from drawing_v3_aag.engine.v3_renderer import _reproject_intent_for_frame
from drawing_v3_aag.engine.v3_renderer_overlays import (
    _build_interactive_2d_edges_paper,
    _place_view_sequential_balloons,
    _segments_intersect_seg,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
SANDBOX_MODELS = REPO_ROOT / "web_app" / "backend" / "data" / "exp_v4_sandbox" / "models"


def _find_fixture(*patterns: str) -> Path | None:
    if not SANDBOX_MODELS.is_dir():
        return None
    for pat in patterns:
        matches = sorted(SANDBOX_MODELS.rglob(pat))
        if matches:
            return matches[0]
    return None


IMPELLER_STEP = _find_fixture("*1AC085000H*.stp", "*1AC085000H*.step")
MODULE_STEP = _find_fixture("*0DM390000H*.stp", "*0dm390000h*.stp")
HOUSING_STEP = _find_fixture("*1FP3D6000H*.stp", "*1fp3d6000h*.stp")
COLDPLATE_STEP = _find_fixture("*2DM391050H*.stp", "*2dm391050h*.stp")


def _auto_select_sample_dims(analysis: dict[str, Any], limit: int = 8) -> list[dict[str, Any]]:
    intents = analysis.get("intents") or []
    verified = [
        it for it in intents
        if (it.get("verification") or {}).get("status") == "AUTO_VERIFIED"
        and float(it.get("nominal_value") or 0.0) > 0.0
        and not bool(it.get("cold_start_opt_out"))
    ]
    pool = verified if verified else [it for it in intents if float(it.get("nominal_value") or 0.0) > 0.0]
    sels: list[dict[str, Any]] = []
    seen_nom_view: set[tuple[str, float]] = set()
    for it in pool:
        pv = str(it.get("preferred_view") or "front").lower()
        nom = round(float(it.get("nominal_value") or 0.0), 1)
        if (pv, nom) in seen_nom_view:
            continue
        seen_nom_view.add((pv, nom))
        sels.append({
            "intent_id": it["intent_id"],
            "view": pv,
            "side": it.get("default_side"),
            "name": it.get("name") or it.get("measurement_role") or it["intent_id"],
            "nominal_value": float(it.get("nominal_value") or 0.0),
            "tolerance_config": {"mode": "SYMMETRIC", "plus": 0.1, "minus": 0.1},
        })
        if len(sels) >= limit:
            break
    return sels


def _assert_valid_paper_coords(res: dict[str, Any]) -> None:
    assert res["sheet_size_mm"] == [420.0, 297.0]
    hotspots = res.get("dimension_hotspots") or []
    assert len(hotspots) >= 1, "dimension_hotspots must be populated"
    for hs in hotspots:
        bb = hs["paper_bbox_mm"]
        assert len(bb) == 4
        x0, y0, x1, y1 = bb
        assert 0.0 <= x0 < x1 <= 420.0, f"Invalid hotspot X bbox: {bb}"
        assert 0.0 <= y0 < y1 <= 297.0, f"Invalid hotspot Y bbox: {bb}"
        assert hs["intent_id"]
        assert hs["view"]

    edges = res.get("interactive_2d_edges") or []
    assert 1 <= len(edges) <= 600, f"interactive_2d_edges count out of range: {len(edges)}"
    seen_ids: set[str] = set()
    for ed in edges:
        eid = ed["edge_id"]
        assert eid not in seen_ids, f"Duplicate edge_id {eid}"
        seen_ids.add(eid)
        assert isinstance(ed.get("face_ids"), list)
        if ed["kind"] == "line":
            px1, py1 = ed["p1_paper_mm"]
            px2, py2 = ed["p2_paper_mm"]
            assert 0.0 <= px1 <= 420.0 and 0.0 <= py1 <= 297.0
            assert 0.0 <= px2 <= 420.0 and 0.0 <= py2 <= 297.0
            assert ed["length_mm"] >= 1.0
            assert ed["orientation"] in ("H", "V", "O")
        else:
            assert ed["kind"] in ("circle", "arc")
            pcx, pcy = ed["center_paper_mm"]
            assert 0.0 <= pcx <= 420.0 and 0.0 <= pcy <= 297.0
            assert isinstance(ed.get("center_model_mm"), list) and len(ed["center_model_mm"]) == 2
            assert ed["radius_mm"] >= 0.5
            assert ed["diameter_mm"] == pytest.approx(2.0 * ed["radius_mm"], abs=0.01)
            if ed["kind"] == "arc":
                apts = ed.get("arc_points_paper_mm")
                assert isinstance(apts, list) and 2 <= len(apts) <= 20, f"Invalid arc_points_paper_mm: {apts}"
                for ax, ay in apts:
                    assert 0.0 <= ax <= 420.0 and 0.0 <= ay <= 297.0


def test_v591_clockwise_order_dual_vs_unified_and_true_arc_edges() -> None:
    """Unit-verify clockwise perimeter ordering, zero-gap dual/unified numbering (ignoring orphan ref numbers),
    BOM segment intersection helper, and true arc_points_paper_mm emission (skipping <2 pt arcs)."""
    # 1. Segment-vs-segment intersection helper
    assert _segments_intersect_seg((0.0, 0.0), (10.0, 10.0), (0.0, 10.0), (10.0, 0.0)) is True
    assert _segments_intersect_seg((0.0, 0.0), (10.0, 0.0), (0.0, 5.0), (10.0, 5.0)) is False
    assert _segments_intersect_seg((0.0, 0.0), (5.0, 0.0), (5.0, 0.0), (10.0, 0.0)) is True

    # 2. Clockwise reading order around part_bbox=(0, 0, 100, 100) center=(50, 50):
    # Top(12:30)->Right(3:00)->Bottom(6:00)->Left(9:00)
    doc = ezdxf.new("R2010")
    for lname, col in (("CPK_SYMBOL", 2), ("FAI_BALLOON", 1)):
        doc.layers.add(lname, color=col)
    msp = doc.modelspace()
    part_bbox = (0.0, 0.0, 100.0, 100.0)
    # Intentionally unsorted + include orphan reference numbers (15), (29), <07> + reference dim
    pending = [
        {"intent_id": "left_9", "view": "front", "name": "Left", "nominal_value": 10.0, "tolerance_str": "±0.1", "is_ref_dim": False, "explicit_cpk_sym": "(29)", "is_crit_cpk": False, "dim_tbox": (-22.0, 48.0, -10.0, 52.0)},
        {"intent_id": "bot_6", "view": "front", "name": "Bottom", "nominal_value": 20.0, "tolerance_str": "±0.1", "is_ref_dim": False, "explicit_cpk_sym": "<07>", "is_crit_cpk": True, "dim_tbox": (44.0, -20.0, 56.0, -16.0)},
        {"intent_id": "top_12", "view": "front", "name": "Top", "nominal_value": 30.0, "tolerance_str": "±0.1", "is_ref_dim": False, "explicit_cpk_sym": "(15)", "is_crit_cpk": False, "dim_tbox": (52.0, 114.0, 64.0, 118.0)},
        {"intent_id": "right_3", "view": "front", "name": "Right", "nominal_value": 40.0, "tolerance_str": "±0.1", "is_ref_dim": False, "explicit_cpk_sym": None, "is_crit_cpk": False, "dim_tbox": (114.0, 48.0, 126.0, 52.0)},
        {"intent_id": "ref_skip", "view": "front", "name": "Ref", "nominal_value": 50.0, "tolerance_str": "(REF)", "is_ref_dim": True, "explicit_cpk_sym": None, "is_crit_cpk": False, "dim_tbox": (10.0, 114.0, 22.0, 118.0)},
    ]

    # Dual mode (default): FAI=(01),(02),(03) clockwise [top_12, right_3, left_9], CPK=<01> [bot_6]
    fai_dual: list[dict[str, Any]] = []
    occ_dual: list[tuple[float, float, float, float]] = []
    ent_dual: list[Any] = []
    _place_view_sequential_balloons(
        msp, pending,
        balloon_mode="all_sequential",
        paper_scale=1.0,
        occupied_text_boxes=occ_dual,
        occupied_dim_segments=(),
        part_bbox=part_bbox,
        ent_list_v=ent_dual,
        typo_scale=1.0,
        used_balloon_nums=set(),
        seq_balloon_state={"fai_next": 1, "cpk_next": 1, "unified_next": 1},
        fai_balloon_table=fai_dual,
        balloon_color_scheme="dual",
        balloon_numbering_mode="dual",
    )
    assert [r["intent_id"] for r in fai_dual] == ["top_12", "right_3", "bot_6", "left_9"]
    assert [r["symbol"] for r in fai_dual] == ["(01)", "(02)", "<01>", "(03)"]
    assert [r["category"] for r in fai_dual] == ["FAI", "FAI", "CPK", "FAI"]
    assert all(r["numbering_mode"] == "dual" for r in fai_dual)
    # Dual color scheme: FAI on FAI_BALLOON, CPK on CPK_SYMBOL
    fai_lyrs = {str(e.dxf.layer).upper() for e in ent_dual}
    assert "FAI_BALLOON" in fai_lyrs and "CPK_SYMBOL" in fai_lyrs

    # Unified mode + yellow color scheme: single continuous 01..04 with <03> for bot_6, all on CPK_SYMBOL
    doc_u = ezdxf.new("R2010")
    for lname, col in (("CPK_SYMBOL", 2), ("FAI_BALLOON", 1)):
        doc_u.layers.add(lname, color=col)
    msp_u = doc_u.modelspace()
    fai_uni: list[dict[str, Any]] = []
    ent_uni: list[Any] = []
    _place_view_sequential_balloons(
        msp_u, pending,
        balloon_mode="all_sequential",
        paper_scale=1.0,
        occupied_text_boxes=[],
        occupied_dim_segments=(),
        part_bbox=part_bbox,
        ent_list_v=ent_uni,
        typo_scale=1.0,
        used_balloon_nums=set(),
        seq_balloon_state={"fai_next": 1, "cpk_next": 1, "unified_next": 1},
        fai_balloon_table=fai_uni,
        balloon_color_scheme="yellow",
        balloon_numbering_mode="unified",
    )
    assert [r["intent_id"] for r in fai_uni] == ["top_12", "right_3", "bot_6", "left_9"]
    assert [r["symbol"] for r in fai_uni] == ["(01)", "(02)", "<03>", "(04)"]
    assert all(r["numbering_mode"] == "unified" for r in fai_uni)
    assert {str(e.dxf.layer).upper() for e in ent_uni} == {"CPK_SYMBOL"}

    # 3. True Arc 2D Edges: valid arc emits 6..20 arc_points_paper_mm + center_model_mm; <2 pt arc is skipped!
    arc_pts_30 = [
        [10.0 + 12.0 * math.cos(math.radians(a)), 20.0 + 12.0 * math.sin(math.radians(a))]
        for a in [k * 3.0 for k in range(31)]  # 0..90 deg, 31 points -> subsampled to 16
    ]
    projected_fake = {
        "front": {
            "visible": [
                {"type": "circle", "center": [10.0, 20.0], "radius": 12.0, "is_arc": True, "points": arc_pts_30},
                {"type": "circle", "center": [50.0, 20.0], "radius": 8.0, "is_arc": True, "points": [[58.0, 20.0]]},  # <2 pts -> skip!
                {"type": "circle", "center": [30.0, 20.0], "radius": 5.0, "is_arc": False, "points": []},
                {"type": "line", "p1": [0.0, 0.0], "p2": [1.2, 0.0]},  # >= 1.0 mm -> keep!
            ]
        }
    }
    vp_fake = [{"view": "front", "model_center": (25.0, 20.0), "paper_center": (200.0, 150.0), "scale": 1.0}]
    edges_out = _build_interactive_2d_edges_paper(
        projected_fake, ["front"], {"front": (0.0, 0.0)}, vp_fake, 1.0, max_edges=600
    )
    arcs = [e for e in edges_out if e["kind"] == "arc"]
    circs = [e for e in edges_out if e["kind"] == "circle"]
    lines = [e for e in edges_out if e["kind"] == "line"]
    assert len(arcs) == 1, f"Expected 1 valid arc (skipping <2 pt arc), got {arcs}"
    assert arcs[0]["center_model_mm"] == [10.0, 20.0]
    assert 6 <= len(arcs[0]["arc_points_paper_mm"]) <= 20
    # Preserves first and last endpoint exactly
    assert arcs[0]["arc_points_paper_mm"][0] == [round(200.0 + (22.0 - 25.0), 2), round(150.0 + (20.0 - 20.0), 2)]
    assert arcs[0]["arc_points_paper_mm"][-1] == [round(200.0 + (10.0 - 25.0), 2), round(150.0 + (32.0 - 20.0), 2)]
    assert len(circs) == 1 and circs[0]["center_model_mm"] == [30.0, 20.0]
    assert len(lines) == 1 and lines[0]["length_mm"] == pytest.approx(1.2, abs=1e-3)


@pytest.mark.skipif(IMPELLER_STEP is None, reason="1AC085000H STEP fixture not present")
def test_v59_impeller_all_sequential_balloons_hotspots_and_off_mode(tmp_path: Path) -> None:
    svc = V3EngineService(tmp_path / "runs", personal_db_path=tmp_path / "personal.db")
    ana = svc.load_and_analyse(IMPELLER_STEP)
    sels = _auto_select_sample_dims(ana, limit=8)
    assert len(sels) >= 4
    # Mark first dim explicit CPK with orphan ref tag <09>, second with orphan FAI (29), and last as reference
    sels[0]["cpk_symbol"] = "<09>"
    sels[0]["is_critical_cpk"] = True
    sels[1]["cpk_symbol"] = "(29)"
    sels[-1]["is_reference"] = True
    sels[-1]["tolerance_config"] = {"mode": "REFERENCE"}

    # 1. Default V5.9.1 Forcecon mode: balloon_mode="all_sequential", balloon_color_scheme="dual",
    # balloon_numbering_mode="dual", show_bom_balloons=False (default!)
    out_seq = tmp_path / "impeller_seq"
    res_seq = svc.render_and_optionally_archive(
        IMPELLER_STEP,
        sels,
        out_seq,
        part_name="1AC085000H",
        include_section=True,
        include_iso=False,
    )
    assert res_seq["balloon_mode"] == "all_sequential"
    assert res_seq["balloon_color_scheme"] == "dual"
    assert res_seq["balloon_numbering_mode"] == "dual"
    assert res_seq["show_bom_balloons"] is False
    assert res_seq["bom_balloon_table"] == []
    assert "iso" not in res_seq["rendered_views"]

    # DXF audit integrity & 14/14 Gate PASS
    doc_seq = ezdxf.readfile(res_seq["files"]["dxf"])
    assert doc_seq.audit().errors == []
    assert "FAI_BALLOON" in doc_seq.layers
    assert doc_seq.layers.get("FAI_BALLOON").dxf.color == 1
    assert "CPK_SYMBOL" in doc_seq.layers
    assert doc_seq.layers.get("CPK_SYMBOL").dxf.color == 2
    assert "BOM_BALLOON" in doc_seq.layers
    assert "VISIBLE_BLIND_HOLE" in doc_seq.layers
    assert res_seq["audit"]["audit_error_count"] == 0
    assert res_seq["audit"]["cpk_on_body_count"] == 0
    assert res_seq["audit"]["text_collision_pairs"] == []
    assert res_seq["audit"]["leader_text_intersection_count"] == 0
    assert res_seq["audit"]["gates_passed_count"] == 14
    assert res_seq["audit"]["passed"] is True, f"Audit failed gates: {res_seq['audit']['gate_results']}"

    # Verify Forcecon Note #2 legend line is rendered in PaperSpace notes when balloon_mode != "off"
    ps_notes_joined = " ".join(
        str(getattr(e.dxf, "text", "") or "")
        for lyt in doc_seq.layouts
        if lyt.name != "Model"
        for e in lyt
        if e.dxftype() == "TEXT" and str(getattr(e.dxf, "layer", "")).upper() == "NOTES"
    )
    assert "CPK" in ps_notes_joined and "FAI" in ps_notes_joined, (
        f"Expected Forcecon Note #2 CPK/FAI legend in PaperSpace NOTES, got: {ps_notes_joined!r}"
    )

    # Verify strict zero-gap dual numbering: CPK strictly <01>, FAI strictly (01)..(N), ZERO orphan <09>/(29)
    fai_tbl = res_seq.get("fai_balloon_table") or []
    assert len(fai_tbl) >= 3, f"Expected >=3 sequential balloons, got {fai_tbl}"
    cpk_rows = [r for r in fai_tbl if r["category"] == "CPK"]
    fai_rows = [r for r in fai_tbl if r["category"] == "FAI"]
    assert [r["symbol"] for r in cpk_rows] == [f"<{i:02d}>" for i in range(1, len(cpk_rows) + 1)]
    assert [r["symbol"] for r in fai_rows] == [f"({i:02d})" for i in range(1, len(fai_rows) + 1)]
    assert "<01>" in [r["symbol"] for r in cpk_rows]
    assert "(01)" in [r["symbol"] for r in fai_rows]
    assert "<09>" not in [r["symbol"] for r in fai_tbl]
    assert "(29)" not in [r["symbol"] for r in fai_tbl]
    # Dual colors: FAI circles on FAI_BALLOON (ACI 1), CPK capsule on CPK_SYMBOL (ACI 2)
    fai_layer_ents = [e for e in doc_seq.modelspace() if str(getattr(e.dxf, "layer", "")).upper() == "FAI_BALLOON"]
    cpk_layer_ents = [e for e in doc_seq.modelspace() if str(getattr(e.dxf, "layer", "")).upper() == "CPK_SYMBOL"]
    assert len(fai_layer_ents) >= 2 * len(fai_rows)
    assert len(cpk_layer_ents) >= 2 * len(cpk_rows)
    # Reference dim must NOT receive a sequential balloon
    ref_iid = sels[-1]["intent_id"]
    assert all(row["intent_id"] != ref_iid for row in fai_tbl)
    # Verify hotspot carries matched balloon symbol
    hs_by_iid = {h["intent_id"]: h for h in res_seq["dimension_hotspots"]}
    assert hs_by_iid[sels[0]["intent_id"]]["balloon_symbol"] == "<01>"

    # Verify A3 PaperSpace hotspots & interactive 2D edges
    _assert_valid_paper_coords(res_seq)

    # 2. Unified numbering + Yellow color scheme
    out_uni = tmp_path / "impeller_uni_yellow"
    res_uni = svc.render_and_optionally_archive(
        IMPELLER_STEP,
        sels,
        out_uni,
        part_name="1AC085000H",
        include_section=True,
        balloon_mode="all_sequential",
        balloon_color_scheme="yellow",
        balloon_numbering_mode="unified",
        include_iso=False,
    )
    assert res_uni["balloon_color_scheme"] == "yellow"
    assert res_uni["balloon_numbering_mode"] == "unified"
    assert res_uni["audit"]["passed"] is True
    uni_tbl = res_uni["fai_balloon_table"]
    assert [r["balloon_no"] for r in uni_tbl] == [f"{i:02d}" for i in range(1, len(uni_tbl) + 1)]
    doc_uni = ezdxf.readfile(res_uni["files"]["dxf"])
    assert [e for e in doc_uni.modelspace() if str(getattr(e.dxf, "layer", "")).upper() == "FAI_BALLOON"] == []
    assert len([e for e in doc_uni.modelspace() if str(getattr(e.dxf, "layer", "")).upper() == "CPK_SYMBOL"]) >= 2 * len(uni_tbl)

    # 3. Verify balloon_mode="off" emits 0 balloons and 0 CPK_SYMBOL/FAI_BALLOON entities
    out_off = tmp_path / "impeller_off"
    res_off = svc.render_and_optionally_archive(
        IMPELLER_STEP,
        sels,
        out_off,
        part_name="1AC085000H",
        include_section=True,
        balloon_mode="off",
        show_bom_balloons=False,
        include_iso=False,
    )
    assert res_off["balloon_mode"] == "off"
    assert res_off["fai_balloon_table"] == []
    assert res_off["bom_balloon_table"] == []
    doc_off = ezdxf.readfile(res_off["files"]["dxf"])
    assert doc_off.audit().errors == []
    balloon_ents_off = [
        e for e in doc_off.modelspace()
        if str(getattr(e.dxf, "layer", "")).upper() in ("CPK_SYMBOL", "FAI_BALLOON")
    ]
    assert len(balloon_ents_off) == 0
    assert all(h["balloon_symbol"] is None for h in res_off["dimension_hotspots"])

    # 4. Verify balloon_mode="cpk_only" emits ONLY explicit CPK balloon(s) renumbered continuously from <01>
    out_cpk = tmp_path / "impeller_cpk"
    res_cpk = svc.render_and_optionally_archive(
        IMPELLER_STEP,
        sels,
        out_cpk,
        part_name="1AC085000H",
        include_section=True,
        balloon_mode="cpk_only",
        show_bom_balloons=False,
        include_iso=True,
    )
    assert res_cpk["balloon_mode"] == "cpk_only"
    assert len(res_cpk["fai_balloon_table"]) == 1
    assert res_cpk["fai_balloon_table"][0]["symbol"] == "<01>"
    assert res_cpk["fai_balloon_table"][0]["shape"] == "HEX"
    assert res_cpk["fai_balloon_table"][0]["category"] == "CPK"

    # 5. Verify snapshot_meta persistence + USER_2D_PICK cross-model demonstration_rule learning!
    edges_with_fids = [e for e in res_seq["interactive_2d_edges"] if e.get("face_ids")]
    assert len(edges_with_fids) >= 1, "Expected at least one interactive 2D edge backed by 3D face_ids"
    picked_fids = list(edges_with_fids[0]["face_ids"][:2])
    user2d_sel = {
        "intent_id": "user2d_pick_demo_1",
        "view": edges_with_fids[0]["view"],
        "name": "User 2D Picked Feature",
        "nominal_value": 12.5,
        "tolerance_config": {"mode": "SYMMETRIC", "plus": 0.05, "minus": 0.05},
        "intent": {
            "intent_id": "user2d_pick_demo_1",
            "source_layer": "USER_2D_PICK",
            "measurement_role": "USER_2D_EDGE_SPAN",
            "dim_type": "LINEAR",
            "nominal_value": 12.5,
            "preferred_view": edges_with_fids[0]["view"],
            "default_side": "TOP",
            "face_ids": picked_fids,
        },
    }
    saved = svc.save_drawing_to_reference_db(
        IMPELLER_STEP,
        sels + [user2d_sel],
        part_name="1AC085000H",
        profile_id="tester_v59",
        target_db="personal",
        balloon_mode="all_sequential",
        balloon_color_scheme="dual",
        balloon_numbering_mode="unified",
        show_bom_balloons=False,
        include_iso=False,
    )
    assert saved["saved_demonstration_rules"] >= 1, "USER_2D_PICK backed by face_ids must save demonstration_rule!"

    with sqlite3.connect(str(tmp_path / "personal.db")) as conn:
        row = conn.execute(
            "SELECT snapshot_meta_json FROM v3_drawing_snapshots WHERE snapshot_id = ?",
            (saved["snapshot_id"],),
        ).fetchone()
        demo_cnt = conn.execute(
            "SELECT COUNT(*) FROM v3_demonstration_rules WHERE profile_id = ? AND measurement_role = ?",
            ("tester_v59", "USER_2D_EDGE_SPAN"),
        ).fetchone()[0]
    assert row is not None
    smeta = json.loads(row[0] or "{}")
    assert smeta.get("balloon_mode") == "all_sequential"
    assert smeta.get("balloon_color_scheme") == "dual"
    assert smeta.get("balloon_numbering_mode") == "unified"
    assert smeta.get("show_bom_balloons") is False
    assert smeta.get("include_iso") is False
    assert demo_cnt >= 1


@pytest.mark.skipif(MODULE_STEP is None, reason="0DM390000H multi-solid assembly fixture not present")
def test_v59_multisolid_assembly_bom_balloons_and_iso_toggle(tmp_path: Path) -> None:
    svc = V3EngineService(tmp_path / "runs_mod", personal_db_path=tmp_path / "personal_mod.db")
    ana = svc.load_and_analyse(MODULE_STEP)
    assert int((ana.get("aag_summary") or {}).get("solid_count") or 0) >= 2
    sels = _auto_select_sample_dims(ana, limit=6)

    # Default show_bom_balloons=False emits 0 BOM balloons even on multi-solid assembly!
    res_def = svc.render_and_optionally_archive(
        MODULE_STEP,
        sels,
        tmp_path / "module_default_nobom",
        part_name="0DM390000H",
        include_iso=False,
    )
    assert res_def["show_bom_balloons"] is False
    assert res_def["bom_balloon_table"] == []
    doc_def = ezdxf.readfile(res_def["files"]["dxf"])
    assert [e for e in doc_def.modelspace() if str(getattr(e.dxf, "layer", "")).upper() == "BOM_BALLOON"] == []

    # Explicitly enabling show_bom_balloons=True renders non-crossing BOM item balloons!
    out_mod = tmp_path / "module_bom"
    res_mod = svc.render_and_optionally_archive(
        MODULE_STEP,
        sels,
        out_mod,
        part_name="0DM390000H",
        balloon_mode="all_sequential",
        show_bom_balloons=True,
        include_iso=False,
    )
    assert "iso" not in res_mod["rendered_views"]
    doc_mod = ezdxf.readfile(res_mod["files"]["dxf"])
    assert doc_mod.audit().errors == []
    assert res_mod["audit"]["audit_error_count"] == 0
    assert res_mod["audit"]["text_collision_pairs"] == []
    assert res_mod["audit"]["cpk_on_body_count"] == 0

    bom_tbl = res_mod.get("bom_balloon_table") or []
    assert len(bom_tbl) >= 2, f"Expected >=2 BOM item balloons on multi-solid assembly, got {bom_tbl}"
    assert [row["item_no"] for row in bom_tbl] == list(range(1, len(bom_tbl) + 1))
    bom_ents = [e for e in doc_mod.modelspace() if str(getattr(e.dxf, "layer", "")).upper() == "BOM_BALLOON"]
    assert len(bom_ents) >= 4 * len(bom_tbl)
    # Verify NO two BOM leader lines intersect each other!
    bom_lines = [
        ((float(e.dxf.start.x), float(e.dxf.start.y)), (float(e.dxf.end.x), float(e.dxf.end.y)))
        for e in bom_ents if e.dxftype() == "LINE"
    ]
    for i in range(len(bom_lines)):
        for j in range(i + 1, len(bom_lines)):
            assert not _segments_intersect_seg(bom_lines[i][0], bom_lines[i][1], bom_lines[j][0], bom_lines[j][1])
    _assert_valid_paper_coords(res_mod)


@pytest.mark.skipif(COLDPLATE_STEP is None and HOUSING_STEP is None, reason="Blind-hole fixture not present")
def test_v59_blind_hole_layer_routing_and_audit(tmp_path: Path) -> None:
    step_f = HOUSING_STEP if HOUSING_STEP is not None else COLDPLATE_STEP
    assert step_f is not None
    svc = V3EngineService(tmp_path / "runs_bh", personal_db_path=tmp_path / "personal_bh.db")
    ana = svc.load_and_analyse(step_f)
    sels = _auto_select_sample_dims(ana, limit=6)
    res_bh = svc.render_and_optionally_archive(
        step_f,
        sels,
        tmp_path / "bh_out",
        part_name=step_f.stem,
        balloon_mode="all_sequential",
        include_iso=False,
    )
    doc_bh = ezdxf.readfile(res_bh["files"]["dxf"])
    assert doc_bh.audit().errors == []
    assert "VISIBLE_BLIND_HOLE" in doc_bh.layers
    assert "FAI_BALLOON" in doc_bh.layers
    assert res_bh["show_bom_balloons"] is False
    assert res_bh["audit"]["audit_error_count"] == 0
    assert res_bh["audit"]["text_collision_pairs"] == []
    assert res_bh["audit"]["cpk_on_body_count"] == 0
    assert res_bh["audit"]["gates_passed_count"] == 14
    assert res_bh["audit"]["passed"] is True, f"Audit failed gates on {step_f.stem}: {res_bh['audit']['gate_results']}"
    _assert_valid_paper_coords(res_bh)


def test_v59_api_cache_key_forwarding_store_and_user_2d_pick(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify V5.9.1 API cache key differentiation (balloon_color_scheme, balloon_numbering_mode,
    show_bom_balloons=False default), render payload forwarding, personalization_store surfacing,
    and USER_2D_PICK anchor preservation."""
    from web_app.backend import v3_aag_api

    fake_stp = tmp_path / "dummy.stp"
    fake_stp.write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="utf-8")

    # 1. Cache key MUST differentiate balloon_mode, balloon_color_scheme, balloon_numbering_mode, show_bom_balloons, include_iso
    base_params: dict[str, Any] = {
        "stp_path": fake_stp,
        "part_name": "TEST_PART",
        "material_process": "CNC_ALUMINUM",
        "drawing_notes": [],
        "include_section": False,
        "simplified_views": False,
        "enabled_views": ["front", "right", "top"],
        "render_theme": "dark",
        "reference_drawing_file": None,
        "general_tolerance_table": None,
        "approved_process_callouts": None,
        "view_alignment_plan": None,
        "surface_zone_overrides": None,
        "thermal_zone_override": None,
        "show_datum_symbols": True,
        "show_overlay_circles": True,
        "balloon_mode": "all_sequential",
        "balloon_color_scheme": "dual",
        "balloon_numbering_mode": "dual",
        "show_bom_balloons": False,
        "include_iso": None,
        "selections": [{"intent_id": "dim_1", "view": "front"}],
    }
    keys = {
        v3_aag_api._compute_render_cache_key(base_params),
        v3_aag_api._compute_render_cache_key({**base_params, "balloon_mode": "cpk_only"}),
        v3_aag_api._compute_render_cache_key({**base_params, "balloon_mode": "off"}),
        v3_aag_api._compute_render_cache_key({**base_params, "balloon_color_scheme": "yellow"}),
        v3_aag_api._compute_render_cache_key({**base_params, "balloon_numbering_mode": "unified"}),
        v3_aag_api._compute_render_cache_key({**base_params, "show_bom_balloons": True}),
        v3_aag_api._compute_render_cache_key({**base_params, "include_iso": True}),
        v3_aag_api._compute_render_cache_key({**base_params, "include_iso": False}),
    }
    assert len(keys) == 8

    # 2. _execute_v3_render_payload forwards V5.9.1 balloon/iso params and returns tables/hotspots/edges
    captured_worker_payload: dict[str, Any] = {}
    sample_fai = [{
        "balloon_no": "01",
        "symbol": "<01>",
        "shape": "HEX",
        "category": "CPK",
        "numbering_mode": "unified",
        "view": "front",
        "intent_id": "dim_1",
        "name": "Outer Dia",
        "nominal_value": 20.0,
        "tolerance_str": "±0.05",
        "is_critical_cpk": True,
    }]
    sample_bom = [{"item_no": 1, "solid_index": 0, "part_name": "Base", "view": "front"}]
    sample_hs = [{
        "intent_id": "dim_1",
        "view": "front",
        "name": "Outer Dia",
        "nominal_value": 20.0,
        "balloon_symbol": "<01>",
        "paper_bbox_mm": [100.0, 120.0, 118.0, 128.0],
    }]
    sample_edges = [{
        "edge_id": "e_front_0",
        "view": "front",
        "kind": "line",
        "p1_paper_mm": [90.0, 100.0],
        "p2_paper_mm": [130.0, 100.0],
        "p1_model_mm": [0.0, 0.0],
        "p2_model_mm": [40.0, 0.0],
        "length_mm": 40.0,
        "orientation": "H",
        "face_ids": ["F1"],
    }]

    def _fake_isolated_or_direct(_svc: Any, _action: str, w_payload: dict[str, Any], _fn: Any, **_kw: Any) -> dict[str, Any]:
        captured_worker_payload.update(w_payload)
        return {
            "success": True,
            "render_theme": "dark",
            "rendered_views": ["front", "right", "top"],
            "paper_scale": 1.0,
            "paper_scale_label": "1:1",
            "layout_strategy": "STANDARD",
            "audit": {"passed": True, "dimension_count": 1, "gates_passed_count": 14, "gates_total": 14},
            "balloon_mode": w_payload["balloon_mode"],
            "balloon_color_scheme": w_payload["balloon_color_scheme"],
            "balloon_numbering_mode": w_payload["balloon_numbering_mode"],
            "show_bom_balloons": w_payload["show_bom_balloons"],
            "include_iso": w_payload["include_iso"],
            "fai_balloon_table": sample_fai,
            "bom_balloon_table": sample_bom,
            "sheet_size_mm": [420.0, 297.0],
            "dimension_hotspots": sample_hs,
            "interactive_2d_edges": sample_edges,
        }

    monkeypatch.setattr(v3_aag_api, "_run_v3_isolated_or_direct", _fake_isolated_or_direct)
    monkeypatch.setattr(v3_aag_api, "_write_v3_operation_audit", lambda *a, **kw: None)

    out_root = tmp_path / "out_api"
    out_root.mkdir(parents=True, exist_ok=True)
    fake_bridge = SimpleNamespace(output_root=out_root)
    fake_store = V3PersonalizationStore(tmp_path / "api_personal.db")
    fake_svc = SimpleNamespace(store=fake_store)
    fake_user = SimpleNamespace(id="eng_v59", display_name="Tester", is_admin=False)

    exec_params = {
        **base_params,
        "model_id": "m_v59",
        "part_id": "p_v59",
        "customer_id": None,
        "archive_to_personal": False,
        "balloon_mode": "cpk_only",
        "balloon_color_scheme": "yellow",
        "balloon_numbering_mode": "unified",
        "include_iso": True,
    }
    exec_params.pop("show_bom_balloons", None)  # omit to verify False default!
    k_cpk = v3_aag_api._compute_render_cache_key(exec_params)
    res_payload = v3_aag_api._execute_v3_render_payload(
        fake_bridge, fake_svc, fake_user, exec_params, k_cpk
    )
    assert captured_worker_payload["balloon_mode"] == "cpk_only"
    assert captured_worker_payload["balloon_color_scheme"] == "yellow"
    assert captured_worker_payload["balloon_numbering_mode"] == "unified"
    assert captured_worker_payload["show_bom_balloons"] is False
    assert captured_worker_payload["include_iso"] is True
    assert res_payload["balloon_mode"] == "cpk_only"
    assert res_payload["balloon_color_scheme"] == "yellow"
    assert res_payload["balloon_numbering_mode"] == "unified"
    assert res_payload["show_bom_balloons"] is False
    assert res_payload["include_iso"] is True
    assert res_payload["fai_balloon_table"] == sample_fai
    assert res_payload["bom_balloon_table"] == sample_bom
    assert res_payload["sheet_size_mm"] == [420.0, 297.0]
    assert res_payload["dimension_hotspots"] == sample_hs
    assert res_payload["interactive_2d_edges"] == sample_edges

    # 3. personalization_store.find_similar_drawings surfaces balloon_color_scheme & balloon_numbering_mode
    sig = {"part_family": "PLATE", "sorted_bbox_mm": [10.0, 40.0, 80.0], "hole_count": 4}
    fake_store.save_drawing_snapshot(
        profile_id="eng_v59",
        part_name="PLATE_V59",
        part_family="PLATE",
        material_process="CNC_ALUMINUM",
        structural_signature=sig,
        selections=[{"intent_id": "dim_1", "view": "front"}],
        snapshot_meta={
            "enabled_views": ["front", "top"],
            "balloon_mode": "cpk_only",
            "balloon_color_scheme": "yellow",
            "balloon_numbering_mode": "unified",
            "show_bom_balloons": False,
            "include_iso": True,
        },
    )
    sims = fake_store.find_similar_drawings(sig, profile_id="eng_v59", min_similarity=0.5, limit=3)
    assert len(sims) == 1
    assert sims[0]["balloon_mode"] == "cpk_only"
    assert sims[0]["balloon_color_scheme"] == "yellow"
    assert sims[0]["balloon_numbering_mode"] == "unified"
    assert sims[0]["show_bom_balloons"] is False
    assert sims[0]["include_iso"] is True

    # 4. _reproject_intent_for_frame preserves USER_2D_PICK pre-computed anchors even across rotated frames
    base_frame = {"ex": [1.0, 0.0, 0.0], "ey": [0.0, 1.0, 0.0], "ez": [0.0, 0.0, 1.0], "origin": [0.0, 0.0, 0.0]}
    rot_frame = {"ex": [0.0, 1.0, 0.0], "ey": [-1.0, 0.0, 0.0], "ez": [0.0, 0.0, 1.0], "origin": [5.0, 5.0, 0.0]}
    pick_intent = {
        "intent_id": "user2d_lin_front_1",
        "source_layer": "USER_2D_PICK",
        "dim_type": "LINEAR",
        "nominal_value": 25.0,
        "anchors_by_view": {
            "front": {"mode": "TRUE_LINEAR", "p1": [10.0, 0.0], "p2": [10.0, 25.0], "projected_length": 25.0}
        },
    }
    reproj = _reproject_intent_for_frame(pick_intent, base_frame, rot_frame)
    assert reproj["anchors_by_view"] == pick_intent["anchors_by_view"]
