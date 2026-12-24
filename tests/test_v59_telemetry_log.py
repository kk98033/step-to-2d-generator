"""Tests for V5.9 End-to-End Operation & Performance Telemetry Log Audit."""

from __future__ import annotations

import csv
import io
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from drawing_v3_aag import ENGINE_VERSION
from web_app.backend.admin_log_service import (
    TELEMETRY_CSV_COLUMNS,
    build_telemetry_csv,
    export_telemetry_csv,
    get_telemetry_summary,
    sanitize_csv_cell,
    summarize_telemetry_events,
)
from web_app.backend.identity_store import CurrentUser, IdentityStore


class _DummySlotLimiter:
    def __init__(self, delay_sec: float = 0.0) -> None:
        self.delay_sec = delay_sec
        self.acquire_calls = 0
        self.release_calls = 0

    def acquire(self, capacity_fn=None, blocking: bool = True, timeout: float | None = None) -> bool:
        if self.delay_sec > 0:
            time.sleep(self.delay_sec)
        self.acquire_calls += 1
        return True

    def release(self) -> None:
        self.release_calls += 1


def _build_test_app(store: IdentityStore) -> FastAPI:
    from web_app.backend import account_api, v3_aag_api

    app = FastAPI()
    app.add_middleware(account_api.AuthenticationMiddleware)
    app.include_router(account_api.router)
    app.include_router(v3_aag_api.router)

    @app.get("/api/files/{file_path:path}")
    def _dummy_file_download(file_path: str):
        return {"ok": True, "path": file_path}

    return app


def _create_user_and_token(store: IdentityStore, *, email: str, display_name: str, role: str) -> tuple[str, str]:
    bootstrap_users = store.list_users()
    actor_id = bootstrap_users[0]["id"] if bootstrap_users else None
    created = store.create_user(
        {"email": email, "display_name": display_name, "role": role},
        actor_user_id=actor_id,
    )
    user_id = created["id"]
    if created.get("must_change_password"):
        store.change_password(user_id, created["initial_password"], "V59StrongPass!2026")
    token, _expires = store.create_session(user_id)
    return user_id, token


def _wait_for_job_terminal(job_store: Dict[str, Dict[str, Any]], job_id: str, timeout: float = 5.0) -> Dict[str, Any]:
    from web_app.backend import v3_aag_api

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with v3_aag_api._v3_jobs_lock:
            item = dict(job_store.get(job_id) or {})
        if item.get("status") in {"completed", "error"}:
            return item
        time.sleep(0.01)
    raise TimeoutError(f"Job {job_id} did not finish within {timeout}s")


def test_e2e_telemetry_endpoint_persistence_clamping_and_secret_redaction(tmp_path, monkeypatch):
    from web_app.backend import account_api, v3_aag_api

    store = IdentityStore(f"sqlite:///{(tmp_path / 'telemetry_e2e.db').as_posix()}")
    monkeypatch.setattr(account_api, "store", store)
    monkeypatch.setattr(v3_aag_api, "identity_store", store)
    monkeypatch.setattr(v3_aag_api, "_bridge", None)

    try:
        user_id, eng_token = _create_user_and_token(
            store, email="eng1@forcecon.com.tw", display_name="工程師甲", role="ENGINEER"
        )
        client = TestClient(_build_test_app(store))

        # 1. Unauthenticated must be rejected (401)
        unauth = client.post(
            "/api/v3/telemetry/e2e",
            json={"event_type": "render_visible", "e2e_visible_ms": 512.0},
        )
        assert unauth.status_code == 401

        headers = {"Authorization": f"Bearer {eng_token}"}

        # 2. Missing event_type or invalid e2e_visible_ms -> 400
        bad1 = client.post("/api/v3/telemetry/e2e", headers=headers, json={"event_type": "", "e2e_visible_ms": 100})
        assert bad1.status_code == 400
        bad2 = client.post("/api/v3/telemetry/e2e", headers=headers, json={"event_type": "render_visible"})
        assert bad2.status_code == 400
        bad3 = client.post(
            "/api/v3/telemetry/e2e",
            headers=headers,
            json={"event_type": "render_visible", "e2e_visible_ms": "not-a-number"},
        )
        assert bad3.status_code == 400

        # 3. Valid payload with out-of-range numbers + secret fields + secret in error_reason
        res = client.post(
            "/api/v3/telemetry/e2e",
            headers=headers,
            json={
                "event_type": "render_visible",
                "operation_id": "v3r-op-12345",
                "render_id": "PART01_abcd1234",
                "model_id": "MODEL_A",
                "part_id": "PART_01",
                "cache_hit": True,
                "queue_wait_ms": -42.5,
                "analysis_ms": 999_999_999.0,
                "apply_ms": 120.456,
                "render_ms": 485.125,
                "e2e_visible_ms": 642.789,
                "image_load_ms": 58.3,
                "total_client_ms": 650.0,
                "view_count": 4,
                "dimension_count": -7,
                "reference_source_mode": "COMPANY_ONLY",
                "matched_drawing": "1AC085000H-R01.dxf",
                "status": "completed",
                "error_reason": "Bearer super_secret_jwt_999 password=myPass123 failed",
                "password": "leaked_password_should_not_persist",
                "api_token": "leaked_token_should_not_persist",
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "ok"
        assert body["action"] == "V3_E2E_TIMING"
        assert body["operation_id"] == "v3r-op-12345"
        assert body["e2e_visible_ms"] == 642.79

        events = store.list_audit_events(50)
        e2e_events = [ev for ev in events if ev["action"] == "V3_E2E_TIMING"]
        assert len(e2e_events) == 1
        # Middleware must not create duplicate API_OPERATION for successful /api/v3/telemetry/e2e calls
        dup_api_ops = [
            ev
            for ev in events
            if ev["action"] == "API_OPERATION"
            and (ev.get("details") or {}).get("path") == "/api/v3/telemetry/e2e"
            and int((ev.get("details") or {}).get("status_code") or 0) < 400
        ]
        assert dup_api_ops == []

        ev = e2e_events[0]
        assert ev["actor_user_id"] == user_id
        assert ev["target_id"] == "v3r-op-12345"
        d = ev["details"]
        assert d["event_type"] == "render_visible"
        assert d["operation_id"] == "v3r-op-12345"
        assert d["render_id"] == "PART01_abcd1234"
        assert d["model_id"] == "MODEL_A"
        assert d["part_id"] == "PART_01"
        assert d["cache_hit"] is True
        assert d["queue_wait_ms"] == 0.0  # clamped from negative
        assert d["analysis_ms"] == 86_400_000.0  # clamped to max
        assert d["apply_ms"] == 120.46
        assert d["render_ms"] == 485.12
        assert d["e2e_visible_ms"] == 642.79
        assert d["image_load_ms"] == 58.3
        assert d["total_client_ms"] == 650.0
        assert d["view_count"] == 4
        assert d["dimension_count"] == 0  # clamped from negative
        assert d["engine_version"] == ENGINE_VERSION
        assert "password" not in d
        assert "api_token" not in d
        assert "super_secret_jwt_999" not in str(d)
        assert "myPass123" not in str(d)
        assert "[REDACTED]" in d["error_reason"]

        # 4. File download middleware records structured timing & model/render metadata
        store.claim_model("MODEL_A", user_id, source_filename="MODEL_A.stp")
        dl = client.get(
            f"/api/files/MODEL_A/_users/{user_id}/_v3_renders/PART01_abcd1234/v3_multiview.dxf",
            headers=headers,
        )
        assert dl.status_code == 200
        dl_events = [e for e in store.list_audit_events(50) if e["action"] == "FILE_DOWNLOAD"]
        assert len(dl_events) == 1
        dl_d = dl_events[0]["details"]
        assert dl_d["model_id"] == "MODEL_A"
        assert dl_d["render_id"] == "PART01_abcd1234"
        assert dl_d["file_ext"] == ".dxf"
        assert dl_d["queue_wait_ms"] == 0.0
        assert dl_d["total_server_ms"] >= 0.0
    finally:
        store.close()


def test_admin_log_service_percentile_cache_hit_and_slow_ops_aggregation():
    now_iso = datetime.now(timezone.utc).isoformat()
    sample_events: List[Dict[str, Any]] = [
        # Non-telemetry event must be ignored
        {
            "id": "login-1",
            "action": "LOGIN",
            "created_at": now_iso,
            "actor_display_name": "工程師",
            "details": {"duration_ms": 9999.0, "result": "SUCCESS"},
        },
    ]

    # Add 20 render/analyse/apply/e2e events with deterministic latencies
    for i in range(1, 21):
        sample_events.append({
            "id": f"ev-render-{i}",
            "action": "V3_RENDER_COMPLETED" if i < 20 else "V3_RENDER_FAILED",
            "created_at": now_iso,
            "actor_display_name": f"User{i}",
            "details": {
                "operation_id": f"op-{i}",
                "render_id": f"rid-{i}",
                "model_id": f"M-{i}",
                "part_id": f"P-{i}",
                "cache_hit": i <= 5,  # 5 of 20 cache hits
                "queue_wait_ms": float(i * 10),  # 10..200 -> p50=105, p95=190.5, max=200
                "render_ms": float(i * 100),  # 100..2000 -> p50=1050, p95=1905, max=2000
                "total_server_ms": float(i * 110),
                "view_count": 3,
                "dimension_count": 12,
                "engine_version": ENGINE_VERSION,
                "status": "completed" if i < 20 else "failed",
                "error_or_abort_reason": "" if i < 20 else "HLR timeout",
            },
        })

    sample_events.extend([
        {
            "id": "ev-ana-1",
            "action": "V3_ANALYSE_COMPLETED",
            "created_at": now_iso,
            "actor_display_name": "AnaUser",
            "details": {
                "cache_hit": True,
                "queue_wait_ms": 0.0,
                "analysis_ms": 200.0,
                "total_server_ms": 200.0,
            },
        },
        {
            "id": "ev-ana-2",
            "action": "V3_ANALYSE_COMPLETED",
            "created_at": now_iso,
            "actor_display_name": "AnaUser",
            "details": {
                "cache_hit": False,
                "queue_wait_ms": 50.0,
                "analysis_ms": 1000.0,
                "total_server_ms": 1050.0,
            },
        },
        {
            "id": "ev-apply-1",
            "action": "V3_APPLY_COMPANY_COMPLETED",
            "created_at": now_iso,
            "actor_display_name": "AppUser",
            "details": {
                "cache_hit": False,
                "queue_wait_ms": 20.0,
                "retrieval_ms": 300.0,
                "apply_ms": 300.0,
                "total_server_ms": 320.0,
            },
        },
        {
            "id": "ev-e2e-1",
            "action": "V3_E2E_TIMING",
            "created_at": now_iso,
            "actor_display_name": "E2EUser",
            "details": {
                "event_type": "render_visible",
                "cache_hit": True,
                "e2e_visible_ms": 400.0,
            },
        },
        {
            "id": "ev-e2e-2",
            "action": "V3_E2E_TIMING",
            "created_at": now_iso,
            "actor_display_name": "E2EUser",
            "details": {
                "event_type": "render_visible",
                "cache_hit": False,
                "e2e_visible_ms": 1400.0,
            },
        },
    ])

    summary = summarize_telemetry_events(sample_events, days=7)
    assert summary["days"] == 7
    assert summary["total_events"] == 25  # LOGIN excluded
    assert summary["error_count"] == 1
    assert summary["error_rate"] == round(1 / 25, 4)
    # Cache hits: 5 (render) + 1 (analyse) = 6 out of 23 server-eligible (V3_E2E_TIMING excluded from double-count)
    assert summary["cache_hit_count"] == 6
    assert summary["cache_eligible_count"] == 23
    assert summary["cache_hit_rate"] == round(6 / 23, 4)

    metrics = summary["metrics"]
    assert metrics["render_ms"]["count"] == 20
    assert metrics["render_ms"]["p50_ms"] == 1050.0
    assert metrics["render_ms"]["p95_ms"] == 1905.0
    assert metrics["render_ms"]["max_ms"] == 2000.0

    assert metrics["analysis_ms"]["count"] == 2
    assert metrics["analysis_ms"]["p50_ms"] == 600.0
    assert metrics["analysis_ms"]["max_ms"] == 1000.0

    assert metrics["retrieval_ms"]["count"] == 1
    assert metrics["retrieval_ms"]["p50_ms"] == 300.0
    assert metrics["apply_ms"]["count"] == 1
    assert metrics["apply_ms"]["max_ms"] == 300.0

    assert metrics["e2e_visible_ms"]["count"] == 2
    assert metrics["e2e_visible_ms"]["p50_ms"] == 900.0
    assert metrics["e2e_visible_ms"]["p95_ms"] == 1350.0
    assert metrics["e2e_visible_ms"]["max_ms"] == 1400.0

    # Top 15 slow operations capped and sorted descending by effective_ms
    slow = summary["slow_operations"]
    assert len(slow) == 15
    assert slow[0]["id"] == "ev-render-20"
    assert slow[0]["effective_ms"] == 2200.0
    for idx in range(len(slow) - 1):
        assert slow[idx]["effective_ms"] >= slow[idx + 1]["effective_ms"]

    # by_action breakdown contains expected keys
    action_map = {item["action"]: item for item in summary["by_action"]}
    assert action_map["V3_RENDER_COMPLETED"]["count"] == 19
    assert action_map["V3_RENDER_FAILED"]["count"] == 1
    assert action_map["V3_RENDER_FAILED"]["error_count"] == 1
    assert action_map["V3_E2E_TIMING"]["count"] == 2

    # Ensure V3_E2E_TIMING rows carrying echoed render_ms / cache_hit do NOT double-count server buckets
    dedup_summary = summarize_telemetry_events(
        [
            {
                "id": 1,
                "action": "V3_RENDER_COMPLETED",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "details": {"render_ms": 500.0, "queue_wait_ms": 10.0, "cache_hit": False, "status": "completed"},
            },
            {
                "id": 2,
                "action": "V3_E2E_TIMING",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "details": {"render_ms": 500.0, "queue_wait_ms": 10.0, "e2e_visible_ms": 620.0, "cache_hit": False, "status": "completed"},
            },
        ],
        days=7,
    )
    assert dedup_summary["metrics"]["render_ms"]["count"] == 1
    assert dedup_summary["metrics"]["queue_wait_ms"]["count"] == 1
    assert dedup_summary["metrics"]["e2e_visible_ms"]["count"] == 1
    assert dedup_summary["cache_eligible_count"] == 1


def test_admin_telemetry_summary_and_csv_export_utf8_sig_and_formula_safety(tmp_path, monkeypatch):
    from web_app.backend import account_api

    store = IdentityStore(f"sqlite:///{(tmp_path / 'telemetry_csv.db').as_posix()}")
    monkeypatch.setattr(account_api, "store", store)
    try:
        admin_id, admin_token = _create_user_and_token(
            store, email="admin_v59@forcecon.com.tw", display_name="=ADMIN_CMD()", role="ADMIN"
        )
        eng_id, eng_token = _create_user_and_token(
            store, email="eng@forcecon.com.tw", display_name="工程師乙", role="ENGINEER"
        )

        # Insert timed events including CSV formula-injection payloads
        store.record_audit_event(
            admin_id,
            "V3_RENDER_COMPLETED",
            "MODEL_PART",
            "M1/P1",
            {
                "operation_id": "v3r-csv-01",
                "render_id": "rid-csv-01",
                "model_id": "=cmd|' /C calc'!A0",
                "part_id": "+SUM(A1:A2)",
                "cache_hit": False,
                "queue_wait_ms": 15.5,
                "render_ms": 845.2,
                "total_server_ms": 860.7,
                "view_count": 4,
                "dimension_count": 18,
                "engine_version": ENGINE_VERSION,
                "status": "completed",
            },
        )
        store.record_audit_event(
            eng_id,
            "V3_ANALYSE_FAILED",
            "MODEL_PART",
            "M2/P2",
            {
                "operation_id": "v3a-csv-02",
                "model_id": "@IMPORTXML('http://evil')",
                "part_id": "-2+3",
                "cache_hit": False,
                "queue_wait_ms": 5.0,
                "analysis_ms": 120.0,
                "total_server_ms": 125.0,
                "engine_version": ENGINE_VERSION,
                "status": "failed",
                "error_or_abort_reason": "\t=HYPERLINK(\"http://evil\",\"click\")\nsecond line",
            },
        )

        # Pure cell sanitizer check
        assert sanitize_csv_cell("=1+1") == "'=1+1"
        assert sanitize_csv_cell("  +2+2") == "'  +2+2"
        assert sanitize_csv_cell("-cmd") == "'-cmd"
        assert sanitize_csv_cell("@SUM(1,2)") == "'@SUM(1,2)"
        assert sanitize_csv_cell("\t=bad") == "'\t=bad"
        assert sanitize_csv_cell(42.5) == "42.5"
        assert sanitize_csv_cell(True) == "true"

        client = TestClient(_build_test_app(store))

        # RBAC: Engineer gets 403 on admin telemetry endpoints
        assert client.get("/api/admin/telemetry/summary?days=7", headers={"Authorization": f"Bearer {eng_token}"}).status_code == 403
        assert client.get("/api/admin/telemetry/export.csv?days=7", headers={"Authorization": f"Bearer {eng_token}"}).status_code == 403

        admin_headers = {"Authorization": f"Bearer {admin_token}"}
        summary_res = client.get("/api/admin/telemetry/summary?days=7", headers=admin_headers)
        assert summary_res.status_code == 200
        summary = summary_res.json()
        assert summary["total_events"] == 2
        assert summary["error_count"] == 1
        assert summary["metrics"]["render_ms"]["p50_ms"] == 845.2
        assert summary["metrics"]["analysis_ms"]["p50_ms"] == 120.0

        csv_res = client.get("/api/admin/telemetry/export.csv?days=7", headers=admin_headers)
        assert csv_res.status_code == 200
        assert "text/csv" in csv_res.headers.get("content-type", "")
        assert csv_res.content.startswith(b"\xef\xbb\xbf")  # UTF-8-SIG BOM

        decoded = csv_res.content.decode("utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(decoded)))
        assert len(rows) == 2
        assert tuple(rows[0].keys()) == TELEMETRY_CSV_COLUMNS

        by_op = {r["operation_id"]: r for r in rows}
        r1 = by_op["v3r-csv-01"]
        assert r1["user"].startswith("'") and "=ADMIN_CMD()" in r1["user"]
        assert r1["model_id"].startswith("'=cmd")
        assert r1["part_id"].startswith("'+SUM")
        assert r1["cache_hit"] == "false"
        assert r1["render_ms"] == "845.2"
        assert r1["view_count"] == "4"
        assert r1["dimension_count"] == "18"
        assert r1["engine_version"] == ENGINE_VERSION

        r2 = by_op["v3a-csv-02"]
        assert r2["model_id"].startswith("'@IMPORTXML")
        assert r2["part_id"].startswith("'-2+3")
        assert r2["error_reason"].startswith("'=HYPERLINK")
        assert "\n" not in r2["error_reason"]
    finally:
        store.close()


def test_v3_server_operations_emit_structured_timing_audit_fields(tmp_path, monkeypatch):
    from web_app.backend import v3_aag_api

    out_root = tmp_path / "output"
    out_root.mkdir(parents=True)
    stp_path = out_root / "MODEL_T" / "_parts" / "PART_T.stp"
    stp_path.parent.mkdir(parents=True)
    stp_path.write_text("ISO-10303-21;END-ISO-10303-21;", encoding="utf-8")

    recorded: List[tuple[Any, str, Any, Any, Dict[str, Any]]] = []
    analysis_limiter = _DummySlotLimiter(delay_sec=0.01)
    annotation_limiter = _DummySlotLimiter(delay_sec=0.01)

    fake_bridge = v3_aag_api.V3RuntimeBridge(
        output_root=out_root,
        models_root=tmp_path / "models",
        analysis_slots=analysis_limiter,
        annotation_slots=annotation_limiter,
        analysis_capacity_fn=lambda: 2,
        annotation_capacity_fn=lambda: 2,
        reject_heavy_fn=lambda: None,
        assert_model_access_fn=lambda user, mid: None,
        resolve_step_fn=lambda mid, pid: stp_path,
        audit_event_fn=lambda uid, action, ttype, tid, details: recorded.append(
            (uid, action, ttype, tid, details)
        ),
    )

    class _FakeStore:
        def get_profile(self, profile_id: str) -> Dict[str, Any]:
            return {
                "reference_source_mode": "COMPANY_ONLY",
                "default_render_theme": "dark",
                "auto_load_render_history": True,
            }

        def find_cached_render(self, **kwargs):
            return None

        def save_render_history(self, **kwargs):
            return {"history_id": "hist-001"}, []

    class _FakeService:
        def __init__(self) -> None:
            self.store = _FakeStore()
            self.tolerance = SimpleNamespace(_get_v3_hist_store=lambda: None)
            self.runs_dir = out_root / "_v3_aag_runs"
            self.personal_db_path = tmp_path / "p.db"
            self.historical_db_path = tmp_path / "h.db"
            self.analyse_cached = True
            self.apply_cached = True
            self.fail_next_analyse = False
            self.fail_next_render = False

        def is_analysis_cached(self, *args, **kwargs) -> bool:
            return self.analyse_cached

        def is_company_apply_cached(self, *args, **kwargs) -> bool:
            return self.apply_cached

        def load_and_analyse(self, *args, **kwargs) -> Dict[str, Any]:
            if self.fail_next_analyse:
                raise RuntimeError("B-Rep analyse boom")
            return {
                "aag_summary": {"face_count": 48, "size": [70.0, 70.0, 25.0]},
                "classification": {"part_family": "fan_blade", "is_rotationally_symmetric": True},
                "intents": [{"intent_id": "INT_1"}, {"intent_id": "INT_2"}],
                "similar_drawings": [{"drawing_file": "1AL0W5000H-R03.dxf", "similarity": 0.91}],
                "reference_source_mode": "COMPANY_ONLY",
            }

        def map_company_drawing_rules(self, *args, **kwargs) -> Dict[str, Any]:
            return {
                "drawing_file": "1AL0W5000H-R03.dxf",
                "matched_count": 5,
                "matched_items": [{"intent_id": f"INT_{i}"} for i in range(5)],
                "recommended_views": ["front", "right", "section"],
            }

        def render_and_optionally_archive(self, stp, selections, out_dir: Path, **kwargs) -> Dict[str, Any]:
            if self.fail_next_render:
                raise RuntimeError("OCC HLR crash")
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "v3_multiview.dxf").write_text("0\nEOF\n", encoding="utf-8")
            (out_dir / "v3_multiview_modelspace.dxf").write_text("0\nEOF\n", encoding="utf-8")
            (out_dir / "v3_multiview_dark.svg").write_text("<svg></svg>", encoding="utf-8")
            return {
                "success": True,
                "render_theme": "dark",
                "rendered_views": ["front", "right", "section"],
                "paper_scale": 1.0,
                "paper_scale_label": "1:1",
                "audit": {"gates_passed_count": 14, "gates_total": 14, "dimension_count": len(selections)},
            }

        def save_drawing_to_reference_db(self, *args, **kwargs) -> Dict[str, Any]:
            return {"snapshot_id": "snap-v59-01", "saved_count": 2}

    fake_svc = _FakeService()
    fake_user = CurrentUser(
        id="u-v59-test",
        username="eng@forcecon.com.tw",
        display_name="測試工程師",
        email="eng@forcecon.com.tw",
        role="ENGINEER",
        is_active=True,
        must_change_password=False,
    )

    monkeypatch.setattr(v3_aag_api, "_bridge", fake_bridge)
    monkeypatch.setattr(v3_aag_api, "_v3_service", fake_svc)
    monkeypatch.setattr(v3_aag_api, "is_subprocess_isolation_enabled", lambda: False)

    # 1. Analyse cache hit -> V3_ANALYSE_COMPLETED (cache_hit=True, queue_wait_ms=0.0)
    res_acache = v3_aag_api.submit_v3_analyse_job(
        {"model_id": "MODEL_T", "part_id": "PART_T"},
        current_user=fake_user,
    )
    assert res_acache["cache_hit"] is True
    assert res_acache["timing"]["queue_wait_ms"] == 0.0

    # 2. Analyse cold queued job -> V3_ANALYSE_COMPLETED (cache_hit=False, queue_wait_ms > 0)
    fake_svc.analyse_cached = False
    res_aqueue = v3_aag_api.submit_v3_analyse_job(
        {"model_id": "MODEL_T", "part_id": "PART_T"},
        current_user=fake_user,
    )
    done_ana = _wait_for_job_terminal(v3_aag_api._v3_analysis_jobs, res_aqueue["job_id"])
    assert done_ana["status"] == "completed"
    assert done_ana["timing"]["queue_wait_ms"] >= 5.0

    # 3. Analyse failure -> V3_ANALYSE_FAILED with error_or_abort_reason
    fake_svc.fail_next_analyse = True
    res_afail = v3_aag_api.submit_v3_analyse_job(
        {"model_id": "MODEL_T", "part_id": "PART_T"},
        current_user=fake_user,
    )
    done_afail = _wait_for_job_terminal(v3_aag_api._v3_analysis_jobs, res_afail["job_id"])
    assert done_afail["status"] == "error"
    fake_svc.fail_next_analyse = False

    # 4. Apply company drawing cache hit -> V3_APPLY_COMPANY_COMPLETED
    res_apply = v3_aag_api.submit_v3_apply_company_job(
        {"model_id": "MODEL_T", "part_id": "PART_T", "drawing_ref": "1AL0W5000H-R03.dxf"},
        current_user=fake_user,
    )
    assert res_apply["cache_hit"] is True

    # 5. Render queued job -> V3_RENDER_COMPLETED
    res_rjob = v3_aag_api.submit_v3_render_job(
        {
            "model_id": "MODEL_T",
            "part_id": "PART_T",
            "part_name": "測試扇葉",
            "selections": [{"intent_id": "INT_1", "category": "DIAMETER", "nominal_value": 70.0}],
            "reference_drawing_file": "1AL0W5000H-R03.dxf",
        },
        current_user=fake_user,
    )
    done_render = _wait_for_job_terminal(v3_aag_api._v3_render_jobs, res_rjob["job_id"])
    assert done_render["status"] == "completed"

    # 6. Render failure -> V3_RENDER_FAILED
    fake_svc.fail_next_render = True
    res_rfail = v3_aag_api.submit_v3_render_job(
        {
            "model_id": "MODEL_T",
            "part_id": "PART_T",
            "selections": [{"intent_id": "INT_1", "category": "DIAMETER", "nominal_value": 70.0}],
            "force_rerender": True,
        },
        current_user=fake_user,
    )
    done_rfail = _wait_for_job_terminal(v3_aag_api._v3_render_jobs, res_rfail["job_id"])
    assert done_rfail["status"] == "error"
    fake_svc.fail_next_render = False

    # 7. Save reference DB -> V3_SAVE_REFERENCE_DB
    res_save = v3_aag_api.save_to_reference_db(
        {
            "model_id": "MODEL_T",
            "part_id": "PART_T",
            "target_db": "personal",
            "selections": [{"intent_id": "INT_1"}, {"intent_id": "INT_2"}],
            "enabled_views": ["front", "right"],
            "render_id": "rid-save-01",
            "reference_drawing_file": "1AL0W5000H-R03.dxf",
        },
        current_user=fake_user,
    )
    assert res_save["status"] == "saved"

    by_action: Dict[str, List[Dict[str, Any]]] = {}
    for _uid, action, _ttype, _tid, details in recorded:
        by_action.setdefault(action, []).append(details)

    assert len(by_action.get("V3_ANALYSE_COMPLETED", [])) == 2
    cache_ana = next(d for d in by_action["V3_ANALYSE_COMPLETED"] if d["cache_hit"] is True)
    cold_ana = next(d for d in by_action["V3_ANALYSE_COMPLETED"] if d["cache_hit"] is False)
    assert cache_ana["queue_wait_ms"] == 0.0
    assert cache_ana["analysis_ms"] >= 0.0
    assert cache_ana["face_count"] == 48
    assert cache_ana["intent_count"] == 2
    assert cache_ana["matched_drawing"] == "1AL0W5000H-R03.dxf"
    assert cache_ana["engine_version"] == ENGINE_VERSION
    assert cold_ana["queue_wait_ms"] >= 5.0
    assert cold_ana["total_server_ms"] >= cold_ana["queue_wait_ms"]

    assert len(by_action.get("V3_ANALYSE_FAILED", [])) == 1
    assert "B-Rep analyse boom" in by_action["V3_ANALYSE_FAILED"][0]["error_or_abort_reason"]

    assert len(by_action.get("V3_APPLY_COMPANY_COMPLETED", [])) == 1
    app_d = by_action["V3_APPLY_COMPANY_COMPLETED"][0]
    assert app_d["queue_wait_ms"] == 0.0
    assert app_d["apply_ms"] >= 0.0
    assert app_d["retrieval_ms"] >= 0.0
    assert app_d["matched_drawing"] == "1AL0W5000H-R03.dxf"
    assert app_d["dimension_count"] == 5
    assert app_d["view_count"] == 3

    assert len(by_action.get("V3_RENDER_COMPLETED", [])) == 1
    ren_d = by_action["V3_RENDER_COMPLETED"][0]
    assert ren_d["queue_wait_ms"] >= 5.0
    assert ren_d["render_ms"] >= 0.0
    assert ren_d["total_server_ms"] >= ren_d["queue_wait_ms"]
    assert ren_d["view_count"] == 3
    assert ren_d["dimension_count"] == 1
    assert ren_d["render_id"]
    assert ren_d["operation_id"] == res_rjob["job_id"]
    assert ren_d["matched_drawing"] == "1AL0W5000H-R03.dxf"
    assert ren_d["engine_version"] == ENGINE_VERSION

    assert len(by_action.get("V3_RENDER_FAILED", [])) == 1
    rfail_d = by_action["V3_RENDER_FAILED"][0]
    assert "OCC HLR crash" in rfail_d["error_or_abort_reason"]
    assert rfail_d["status"] == "failed"

    assert len(by_action.get("V3_SAVE_REFERENCE_DB", [])) == 1
    save_d = by_action["V3_SAVE_REFERENCE_DB"][0]
    assert save_d["queue_wait_ms"] == 0.0
    assert save_d["total_server_ms"] >= 0.0
    assert save_d["dimension_count"] == 2
    assert save_d["view_count"] == 2
    assert save_d["render_id"] == "rid-save-01"
    assert save_d["operation_id"] == "snap-v59-01"
    assert save_d["engine_version"] == ENGINE_VERSION
