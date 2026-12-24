"""Regression tests for V5.9.2 production hotfixes:
1. Universal 3D-BBox HLR outlier guard (blocks 14,000+ mm OpenCASCADE HLR spline spikes while preserving valid lines, circles, and large-radius gentle arcs).
2. identity_store.count_model_artifacts() + GET /api/models/{model_id}/db-impact (fixes missing sqlalchemy `func` import).
3. Isolated upload batch_generate subprocess execution with live progress sync & parent-process crash survival.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox
from OCC.Core.gp import gp_Pnt


def test_hlr_3d_bbox_guard_rejects_runaway_spline_and_preserves_valid_arcs():
    from drawing_v3_aag.engine.v3_renderer import _filter_hlr_edges_by_3d_bbox, _project_shape_bbox_2d

    # 280 x 8 x 85 mm box matching M26176-0916 proportions
    shape = BRepPrimAPI_MakeBox(gp_Pnt(-140.0, -4.0, 15.0), gp_Pnt(140.0, 4.0, 100.0)).Shape()
    # Left view basis: uright=(0,0,1), vup=(0,1,0), origin=(0,0,0) -> u in [15,100], v in [-4,4]
    env = _project_shape_bbox_2d(shape, (0.0, 0.0, 1.0), (0.0, 1.0, 0.0), (0.0, 0.0, 0.0))
    assert env is not None
    u0, v0, u1, v1 = env
    assert u0 == pytest.approx(15.0, abs=0.2)
    assert u1 == pytest.approx(100.0, abs=0.2)
    assert v0 == pytest.approx(-4.0, abs=0.2)
    assert v1 == pytest.approx(4.0, abs=0.2)

    edges = [
        # Genuine visible edge strictly inside envelope
        {"type": "line", "p1": (20.0, -3.5), "p2": (95.0, 3.5)},
        # Genuine gentle arc whose curvature center is far outside (y=400) while actual arc points lie strictly inside!
        {
            "type": "circle",
            "is_arc": True,
            "center": (55.0, 400.0),
            "radius": 398.0,
            "points": [(40.0, 2.0), (55.0, 2.3), (70.0, 2.0)],
        },
        # Genuine small hole circle strictly inside
        {"type": "circle", "is_arc": False, "center": (50.0, 0.0), "radius": 2.0, "points": []},
        # Runaway 14,177 mm OpenCASCADE HLR singularity polyline (exact M26176-0916 failure mode!)
        {
            "type": "spline",
            "points": [(83.7, 0.0), (85.0, 1500.0), (92.0, 14261.2)],
        },
        # Runaway straight line shooting outside envelope
        {"type": "line", "p1": (50.0, 0.0), "p2": (50.0, 9999.0)},
        # Runaway NaN coordinate
        {"type": "line", "p1": (50.0, float("nan")), "p2": (60.0, 0.0)},
        # Bogus giant full circle
        {"type": "circle", "is_arc": False, "center": (50.0, 0.0), "radius": 5000.0, "points": []},
    ]

    kept = _filter_hlr_edges_by_3d_bbox(edges, shape, (0.0, 0.0, 1.0), (0.0, 1.0, 0.0), (0.0, 0.0, 0.0), bbox_2d=env)
    assert len(kept) == 3
    assert kept[0]["type"] == "line" and kept[0]["p2"] == (95.0, 3.5)
    assert kept[1]["type"] == "circle" and kept[1]["is_arc"] is True
    assert kept[2]["type"] == "circle" and kept[2]["radius"] == 2.0


def test_hlr_3d_bbox_guard_rejects_nan_inf_unrecognized_and_reports_dropped_count():
    from drawing_v3_aag.engine.v3_renderer import _filter_hlr_edges_by_3d_bbox, _project_shape_bbox_2d

    shape = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), gp_Pnt(100.0, 50.0, 10.0)).Shape()
    env = _project_shape_bbox_2d(shape, (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 0.0))
    assert env is not None

    edges = [
        {"type": "line", "p1": (5.0, 5.0), "p2": (95.0, 45.0)},
        {"type": "line", "p1": (float("inf"), 10.0), "p2": (50.0, 10.0)},
        {"type": "line", "p1": (10.0, float("-inf")), "p2": (50.0, 10.0)},
        {"type": "spline", "points": [(10.0, 10.0), (float("nan"), 20.0), (30.0, 20.0)]},
        {"type": "circle", "center": (50.0, 25.0), "radius": float("nan"), "points": []},
        {"type": "circle", "is_arc": True, "center": (float("inf"), 25.0), "radius": 10.0, "points": [(10.0, 10.0), (20.0, 12.0)]},
        # Unrecognized edge dicts with non-finite or out-of-envelope coords MUST be rejected
        {"type": "custom_bezier", "p1": (float("nan"), 5.0), "p2": (20.0, 5.0)},
        {"type": "custom_marker", "center": (10.0, float("inf"))},
        {"type": "custom_single_pt", "points": [(50000.0, 0.0)]},
        # Unrecognized edge dict with strictly finite in-envelope coords is kept
        {"type": "custom_ok", "center": (50.0, 25.0)},
    ]

    kept, dropped = _filter_hlr_edges_by_3d_bbox(
        edges,
        shape,
        (1.0, 0.0, 0.0),
        (0.0, 1.0, 0.0),
        (0.0, 0.0, 0.0),
        bbox_2d=env,
        return_dropped=True,
    )
    assert len(kept) == 2
    assert dropped == 8
    assert kept[0]["type"] == "line"
    assert kept[1]["type"] == "custom_ok"

    # Even when bbox cannot be computed (shape=None, bbox_2d=None), non-finite edges are still rejected
    kept_no_env, dropped_no_env = _filter_hlr_edges_by_3d_bbox(
        edges, None, (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 0.0), return_dropped=True
    )
    assert dropped_no_env == 7
    assert len(kept_no_env) == 3


def test_project_shape_bbox_2d_ignores_stray_tiny_fragment_but_keeps_nearby_fastener():
    from OCC.Core.BRep import BRep_Builder
    from OCC.Core.TopoDS import TopoDS_Compound

    from drawing_v3_aag.engine.v3_renderer import _project_shape_bbox_2d

    main_box = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), gp_Pnt(100.0, 50.0, 10.0)).Shape()
    # Tiny 0.05 mm stray cube floating far away at x=5000 (volume 0.000125 mm^3 << 0.05% of 50,000 mm^3)
    stray_cube = BRepPrimAPI_MakeBox(gp_Pnt(5000.0, 0.0, 0.0), gp_Pnt(5000.05, 0.05, 0.05)).Shape()

    builder = BRep_Builder()
    comp_stray = TopoDS_Compound()
    builder.MakeCompound(comp_stray)
    builder.Add(comp_stray, main_box)
    builder.Add(comp_stray, stray_cube)

    env_stray = _project_shape_bbox_2d(comp_stray, (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 0.0))
    assert env_stray is not None
    u0, v0, u1, v1 = env_stray
    assert u0 == pytest.approx(0.0, abs=0.5)
    assert u1 == pytest.approx(100.0, abs=0.5)
    assert v0 == pytest.approx(0.0, abs=0.5)
    assert v1 == pytest.approx(50.0, abs=0.5)
    assert (u1 - u0) < 120.0

    # Legitimate tiny pin sitting right next to the assembly at x=105 MUST be preserved
    nearby_pin = BRepPrimAPI_MakeBox(gp_Pnt(104.0, 24.0, 0.0), gp_Pnt(105.0, 25.0, 1.0)).Shape()
    comp_pin = TopoDS_Compound()
    builder.MakeCompound(comp_pin)
    builder.Add(comp_pin, main_box)
    builder.Add(comp_pin, nearby_pin)

    env_pin = _project_shape_bbox_2d(comp_pin, (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 0.0))
    assert env_pin is not None
    assert env_pin[2] == pytest.approx(105.0, abs=0.5)


def test_layer2_enforce_projected_views_3d_envelope_clamps_poisoned_and_nan_views():
    from drawing_v3_aag.engine.v3_renderer import _enforce_projected_views_3d_envelope
    from drawing_v3_aag.engine.view_alignment import DEFAULT_CANONICAL_FRAME

    shape = BRepPrimAPI_MakeBox(gp_Pnt(-140.0, -4.0, 15.0), gp_Pnt(140.0, 4.0, 100.0)).Shape()
    projected = {
        "front": {
            "visible": [{"type": "line", "p1": (-140.0, -4.0), "p2": (140.0, 4.0)}],
            "hidden": [],
            "bbox": (-140.0, -4.0, 140.0, 4.0),
            "size": (280.0, 8.0),
            "hlr_outliers_dropped": 0,
        },
        "left": {
            "visible": [
                {"type": "line", "p1": (15.0, -4.0), "p2": (100.0, 4.0)},
                {"type": "spline", "points": [(83.7, 0.0), (85.0, 1500.0), (92.0, 14261.2)]},
            ],
            "hidden": [
                {"type": "line", "p1": (20.0, 0.0), "p2": (20.0, 9999.0)},
            ],
            "bbox": (15.0, -4.0, 100.0, 14261.2),
            "size": (85.0, 14265.2),
            "hlr_outliers_dropped": 1,
        },
        "top": {
            "visible": [{"type": "line", "p1": (-140.0, -100.0), "p2": (140.0, -15.0)}],
            "hidden": [],
            "bbox": (float("nan"), -100.0, 140.0, -15.0),
            "size": (float("nan"), 85.0),
            "hlr_outliers_dropped": 0,
        },
    }

    newly_dropped = _enforce_projected_views_3d_envelope(projected, shape, DEFAULT_CANONICAL_FRAME)
    assert newly_dropped == 2
    # Left view clamped back from 14,265 mm to true ~85 x 8 mm and outliers stripped
    left_v = projected["left"]
    assert len(left_v["visible"]) == 1
    assert len(left_v["hidden"]) == 0
    assert left_v["hlr_outliers_dropped"] == 3
    assert left_v["size"][0] == pytest.approx(85.0, abs=0.5)
    assert left_v["size"][1] == pytest.approx(8.0, abs=0.5)
    # Top view NaN bbox repaired to finite coordinates
    assert all(isinstance(v, float) and (v == v) for v in projected["top"]["bbox"])
    assert projected["top"]["size"][0] == pytest.approx(280.0, abs=0.5)


def test_layer3_audit_v3_dxf_flags_collapsed_scale_and_exploded_bbox_keeping_14_gates(tmp_path: Path):
    import ezdxf

    from drawing_v3_aag.engine.quality_audit import APPID, audit_v3_dxf

    doc = ezdxf.new("R2018")
    doc.units = ezdxf.units.MM
    if APPID not in doc.appids:
        doc.appids.add(APPID)
    doc.layers.add("VISIBLE", color=7, linetype="CONTINUOUS")
    msp = doc.modelspace()
    msp.add_line((0.0, 0.0), (281.0, 0.0), dxfattribs={"layer": "VISIBLE"})
    msp.add_line((281.0, 0.0), (281.0, 85.0), dxfattribs={"layer": "VISIBLE"})
    msp.add_line((281.0, 85.0), (0.0, 85.0), dxfattribs={"layer": "VISIBLE"})
    msp.add_line((0.0, 85.0), (0.0, 0.0), dxfattribs={"layer": "VISIBLE"})
    dxf_path = tmp_path / "layer3_sanity.dxf"
    doc.saveas(str(dxf_path))

    # 1. Poisoned case: 1:89.41 collapsed scale + 14,177 mm exploded view bbox on 281 x 85 x 8 mm part
    res_bad = audit_v3_dxf(
        dxf_path,
        view_part_bboxes={
            "front": (0.0, 0.0, 281.0, 85.0),
            "left": (400.0, 0.0, 485.0, 14177.0),
        },
        paper_scale=1.0 / 89.41,
        part_3d_extent=(281.0, 85.0, 8.0),
        hlr_outliers_dropped=4,
    )
    assert res_bad["gates_total"] == 14
    assert res_bad["scale_bbox_sanity_ok"] is False
    assert res_bad["gate_results"]["gate_08_no_viewport_clipping"] is False
    assert res_bad["passed"] is False
    assert res_bad["hlr_outliers_dropped"] == 4
    kinds = {a["kind"] for a in res_bad["scale_bbox_anomalies"]}
    assert "view_bbox_explosion" in kinds
    assert "catastrophic_scale_collapse" in kinds

    # 2. Clean case: normal 1:1 scale & valid view bboxes pass all 14 gates
    res_ok = audit_v3_dxf(
        dxf_path,
        view_part_bboxes={"front": (0.0, 0.0, 281.0, 85.0)},
        paper_scale=1.0,
        part_3d_extent=(281.0, 85.0, 8.0),
        hlr_outliers_dropped=2,
    )
    assert res_ok["gates_total"] == 14
    assert res_ok["scale_bbox_sanity_ok"] is True
    assert res_ok["scale_bbox_anomalies"] == []
    assert res_ok["gate_results"]["gate_08_no_viewport_clipping"] is True
    assert res_ok["hlr_outliers_dropped"] == 2
    assert res_ok["passed"] is True


def test_identity_store_count_model_artifacts_and_db_impact_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from fastapi.testclient import TestClient

    from web_app.backend import account_api, server
    from web_app.backend.identity_store import IdentityStore

    test_store = IdentityStore(f"sqlite:///{(tmp_path / 'impact.db').as_posix()}")
    out_root = tmp_path / "output"
    out_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(account_api, "store", test_store)
    monkeypatch.setattr(server, "identity_store", test_store)
    monkeypatch.setattr(server, "OUTPUT_DIR", str(out_root))
    server.app.middleware_stack = None

    client = TestClient(server.app)
    try:
        login = client.post(
            "/api/auth/login",
            json={
                "email_local": "admin",
                "email_domain": "forcecon.com.tw",
                "password": "ForceconAdmin!2026",
            },
        )
        assert login.status_code == 200
        user_id = login.json()["user"]["id"]
        from web_app.backend.identity_store import CurrentUser
        admin_user = CurrentUser(
            id=user_id,
            username="admin",
            email="admin@forcecon.com.tw",
            display_name="System Administrator",
            role="ADMIN",
            is_active=True,
            must_change_password=False,
        )

        model_id = "M26176_TEST_abcd1234_batch"
        (out_root / model_id).mkdir(parents=True, exist_ok=True)
        test_store.claim_model(model_id, user_id, "M26176_TEST.stp")

        # Direct store method check (previously raised NameError: name 'func' is not defined)
        assert test_store.count_model_artifacts(admin_user, model_id) == 0

        # Full FastAPI endpoint check
        resp = client.get(f"/api/models/{model_id}/db-impact")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["model_id"] == model_id
        assert data["legacy_artifacts"] == 0
    finally:
        client.close()
        test_store.close()
        server.app.middleware_stack = None


def test_isolated_upload_batch_generate_syncs_progress_and_survives_child_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from web_app.backend import server

    fake_ok_worker = tmp_path / "fake_ok_worker.py"
    fake_ok_worker.write_text(
        """
import argparse, json, time
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument("--source")
p.add_argument("--staging")
p.add_argument("--progress")
p.add_argument("--result")
p.add_argument("--assembly-name", default="")
a = p.parse_args()
Path(a.progress).write_text(json.dumps({"total": 4, "current": 2, "message": "處理子零件 2/4"}), encoding="utf-8")
time.sleep(0.45)
Path(a.progress).write_text(json.dumps({"total": 4, "current": 4, "message": "轉檔完成"}), encoding="utf-8")
Path(a.result).write_text(json.dumps({"status": "ok", "staging": a.staging}), encoding="utf-8")
""",
        encoding="utf-8",
    )

    fake_crash_worker = tmp_path / "fake_crash_worker.py"
    fake_crash_worker.write_text("import os, sys\nsys.exit(133)\n", encoding="utf-8")

    monkeypatch.setattr(server, "OUTPUT_DIR", str(tmp_path / "out"))
    (tmp_path / "out").mkdir(parents=True, exist_ok=True)
    dummy_stp = tmp_path / "sample.stp"
    dummy_stp.write_text("ISO-10303-21;", encoding="utf-8")

    import uuid

    job_ok = str(uuid.uuid4())
    job_crash = str(uuid.uuid4())
    with server.jobs_lock:
        saved_jobs = dict(server.jobs)
        server.jobs[job_ok] = {"status": "processing", "total": 0, "current": 0, "message": "init"}
        server.jobs[job_crash] = {"status": "processing", "total": 0, "current": 0, "message": "init"}

    try:
        # 1. Normal isolated child runs cleanly and syncs progress back into server.jobs
        monkeypatch.setattr(server, "MODEL_REANALYSIS_WORKER", str(fake_ok_worker))
        server._run_isolated_batch_generate(job_ok, str(dummy_stp), str(tmp_path / "out" / "m_ok"))
        assert server.jobs[job_ok]["total"] == 4
        assert server.jobs[job_ok]["current"] == 4
        assert "轉檔完成" in server.jobs[job_ok]["message"]

        # 2. Simulated child C++ crash raises structured RuntimeError while parent process stays 100% alive!
        monkeypatch.setattr(server, "MODEL_REANALYSIS_WORKER", str(fake_crash_worker))
        with pytest.raises(RuntimeError, match="terminated unexpectedly.*exit=133"):
            server._run_isolated_batch_generate(job_crash, str(dummy_stp), str(tmp_path / "out" / "m_crash"))
    finally:
        with server.jobs_lock:
            server.jobs.clear()
            server.jobs.update(saved_jobs)
