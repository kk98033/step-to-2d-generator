"""Tests for V5.8 operational guards: stress-bound concurrency, watchdog, auth-cancel, and V5.8 replay."""

from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from web_app.backend.admin_log_service import get_operation_reproduction, list_operation_logs
from web_app.backend.identity_store import CurrentUser, IdentityStore
from web_app.backend import v3_aag_api


def test_concurrency_defaults_to_1_1_without_stress_test_and_unlocks_with_stress_result(tmp_path):
    store = IdentityStore(f"sqlite:///{(tmp_path / 'id.db').as_posix()}")
    try:
        # 1. No stress test yet -> strictly locked to 1 / 1
        store.set_stress_capacity_provider(lambda: None)
        limits = store.cad_concurrency_limits()
        assert limits["has_stress_test"] is False
        assert limits["analysis_hard_limit"] == 1
        assert limits["annotation_hard_limit"] == 1
        assert limits["analysis_max_concurrency"] == 1
        assert limits["annotation_max_concurrency"] == 1

        with pytest.raises(ValueError):
            store.set_cad_concurrency_limits(2, 1, "admin-1")
        with pytest.raises(ValueError):
            store.set_cad_concurrency_limits(1, 2, "admin-1")

        # 2. Stress test completed with 6 analysis / 10 annotation -> dynamically unlocks separate caps
        store.set_stress_capacity_provider(lambda: {
            "has_stress_test": True,
            "analysis_hard_limit": 6,
            "annotation_hard_limit": 10,
            "source_run_id": "stress-20261223-demo",
        })
        unlocked = store.cad_concurrency_limits()
        assert unlocked["has_stress_test"] is True
        assert unlocked["analysis_hard_limit"] == 6
        assert unlocked["annotation_hard_limit"] == 10
        assert unlocked["stress_source_run_id"] == "stress-20261223-demo"

        saved = store.set_cad_concurrency_limits(5, 9, "admin-1")
        assert saved["analysis_max_concurrency"] == 5
        assert saved["annotation_max_concurrency"] == 9

        with pytest.raises(ValueError):
            store.set_cad_concurrency_limits(7, 9, "admin-1")
        with pytest.raises(ValueError):
            store.set_cad_concurrency_limits(5, 11, "admin-1")
    finally:
        store.close()


def test_cancel_user_v3_jobs_and_watchdog_release_notify_and_audit():
    recorded_audits = []
    orig_bridge = v3_aag_api._bridge
    v3_aag_api._bridge = SimpleNamespace(
        audit_event_fn=lambda uid, action, ttype, tid, details: recorded_audits.append(
            (uid, action, ttype, tid, details)
        ),
        analysis_capacity_fn=lambda: 3,
        annotation_capacity_fn=lambda: 3,
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    stale_iso = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()

    try:
        with v3_aag_api._v3_jobs_lock:
            v3_aag_api._v3_analysis_jobs["v3a-auth-cancel"] = {
                "job_id": "v3a-auth-cancel",
                "status": "queued",
                "stage": "queued",
                "owner_user_id": "user-kick-1",
                "model_id": "M1",
                "part_id": "P1",
                "created_at": now_iso,
            }
            v3_aag_api._v3_render_jobs["v3r-watchdog-stuck"] = {
                "job_id": "v3r-watchdog-stuck",
                "status": "processing",
                "stage": "rendering",
                "owner_user_id": "user-stuck-2",
                "model_id": "M2",
                "part_id": "P2",
                "created_at": stale_iso,
                "started_at": stale_iso,
            }

        # 1. Auth revocation (e.g. admin reset password) cancels queued/running job
        count = v3_aag_api.cancel_user_v3_jobs("user-kick-1", "管理員已重設密碼，強制釋放任務")
        assert count == 1
        cancelled_job = v3_aag_api._v3_analysis_jobs["v3a-auth-cancel"]
        assert cancelled_job["status"] == "error"
        assert cancelled_job["cancelled"] is True
        assert "重設密碼" in cancelled_job["message"]
        assert any(a[1] == "CAD_JOB_CANCELLED_BY_AUTH" for a in recorded_audits)

        # 2. Periodic watchdog detects stuck job (> 60s), releases it, notifies user & audits
        released = v3_aag_api.run_v3_watchdog_sweep(render_max_sec=60)
        assert len(released) == 1
        assert released[0]["job_id"] == "v3r-watchdog-stuck"
        stuck_job = v3_aag_api._v3_render_jobs["v3r-watchdog-stuck"]
        assert stuck_job["status"] == "error"
        assert stuck_job["stage"] == "timeout"
        assert stuck_job["watchdog_released"] is True
        assert "定期巡檢" in stuck_job["message"]
        assert any(a[1] == "CAD_JOB_WATCHDOG_RELEASED" for a in recorded_audits)
    finally:
        with v3_aag_api._v3_jobs_lock:
            v3_aag_api._v3_analysis_jobs.pop("v3a-auth-cancel", None)
            v3_aag_api._v3_render_jobs.pop("v3r-watchdog-stuck", None)
            v3_aag_api._v3_job_cancels.pop("v3a-auth-cancel", None)
            v3_aag_api._v3_job_cancels.pop("v3r-watchdog-stuck", None)
        v3_aag_api._bridge = orig_bridge


def test_v58_operation_audit_and_reproduction_includes_reference_2d_drawing(tmp_path):
    out_root = tmp_path / "output"
    out_root.mkdir(parents=True)
    stp_file = out_root / "MODEL_DEMO_batch" / "_parts" / "PART_01.stp"
    stp_file.parent.mkdir(parents=True)
    stp_file.write_text("ISO-10303-21;END-ISO-10303-21;", encoding="utf-8")

    fake_bridge = SimpleNamespace(output_root=out_root)
    fake_user = CurrentUser(
        id="uid-eng-01",
        username="eng@forcecon.com.tw",
        display_name="工程師甲",
        email="eng@forcecon.com.tw",
        role="ENGINEER",
        is_active=True,
        must_change_password=False,
    )
    params = {
        "model_id": "MODEL_DEMO_batch",
        "part_id": "PART_01",
        "part_name": "軸流扇葉輪",
        "stp_path": stp_file,
        "selections": [
            {
                "intent_id": "INT_OD_1",
                "label": "外徑 Ø72.5",
                "category": "DIAMETER",
                "feature_role": "outer_diameter",
                "preferred_view": "front",
                "nominal_value": 72.5,
                "tolerance_spec": "±0.1",
            }
        ],
        "material_process": "PBT+30%GF",
        "render_theme": "dark",
        "enabled_views": ["front", "right", "section"],
        "include_section": True,
        "reference_drawing_file": "1AL0W5000H-R03.dxf",
        "reference_drawing_meta": {
            "drawing_file": "1AL0W5000H-R03.dxf",
            "similarity": 0.94,
            "source": "company_kb",
            "title": "軸流扇組件",
        },
    }
    result_payload = {
        "svg_dark_url": "/api/files/MODEL_DEMO_batch/_users/uid-eng-01/_v3_renders/r1/v3_multiview_dark.svg",
        "paper_scale_label": "1:1.5",
        "rendered_views": ["front", "right", "section"],
        "files": {
            "dxf": "/api/files/MODEL_DEMO_batch/_users/uid-eng-01/_v3_renders/r1/v3_multiview_modelspace.dxf",
            "pdf": "/api/files/MODEL_DEMO_batch/_users/uid-eng-01/_v3_renders/r1/v3_multiview.pdf",
        },
        "audit": {"gates_passed_count": 14, "gates_total": 14, "dimension_count": 1},
    }

    op_id = "v3r-testreplay01"
    audit_file = v3_aag_api._write_v3_operation_audit(
        fake_bridge,
        fake_user,
        op_id,
        params,
        status="completed",
        message="V5.8 工程圖已完成",
        started_at="2026-12-23T06:00:00+00:00",
        completed_at="2026-12-23T06:00:12+00:00",
        elapsed_seconds=12.3,
        result_payload=result_payload,
    )
    assert audit_file is not None and audit_file.is_file()

    logs = list_operation_logs(output_root=str(out_root))
    assert len(logs) == 1
    assert logs[0]["operation_id"] == op_id
    assert logs[0]["candidate_engine"] == "v3_aag"
    assert logs[0]["reference_drawing_file"] == "1AL0W5000H-R03.dxf"

    repro = get_operation_reproduction(op_id, output_root=str(out_root))
    assert repro is not None
    assert repro["request"]["candidate_engine"] == "v3_aag"
    assert repro["replay_available"] is True
    assert repro["reference_drawing"]["drawing_file"] == "1AL0W5000H-R03.dxf"
    assert repro["reference_drawing"]["preview_url"] == "/api/v3/reference-drawing/1AL0W5000H-R03.dxf"
    assert repro["reference_drawing"]["similarity"] == 0.94
    assert repro["v3_context"]["paper_scale_label"] == "1:1.5"
    assert repro["v3_context"]["gates_passed_count"] == 14
    assert repro["output_files"]["svg_dark_url"].endswith("v3_multiview_dark.svg")
