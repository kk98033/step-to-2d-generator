"""Tests for 24/7 persistent admin monitoring history, RBAC endpoint, crash messages, and HLR telemetry."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert

from web_app.backend.identity_store import IdentityStore, audit_events

UTC = timezone.utc


def _insert_audit_row(
    store: IdentityStore,
    *,
    actor_user_id: str | None,
    action: str,
    created_at: datetime,
    details: dict | None = None,
    target_type: str = "MODEL_PART",
    target_id: str | None = "m1/p1",
) -> None:
    with store.engine.begin() as conn:
        conn.execute(
            insert(audit_events).values(
                id=str(uuid.uuid4()),
                actor_user_id=actor_user_id,
                action=action,
                target_type=target_type,
                target_id=target_id,
                details_json=json.dumps(details or {}, ensure_ascii=False),
                created_at=created_at,
            )
        )


def test_metrics_snapshots_buckets_peaks_prune_and_audit_aggregation(tmp_path: Path):
    db_path = tmp_path / "monitoring_history.db"
    store = IdentityStore(f"sqlite:///{db_path.as_posix()}")
    try:
        assert "system_metrics_snapshots" in store.metadata.tables
        admin_user = store.list_users()[0]
        eng_a = store.create_user(
            {"email": "alice@forcecon.com.tw", "display_name": "Alice Chen", "role": "ENGINEER"},
            actor_user_id=admin_user["id"],
        )
        eng_b = store.create_user(
            {"email": "bob@forcecon.com.tw", "display_name": "Bob Lin", "role": "ENGINEER"},
            actor_user_id=admin_user["id"],
        )

        # Anchor inside a deterministic UTC+8 14:00-15:00 slot within the last 24h
        now = datetime.now(UTC)
        local_tz = timezone(timedelta(hours=8))
        now_local = now.astimezone(local_tz)
        # Pick 14:10 local time today if it's in the past, else yesterday 14:10 local time (still within 24h if >14:10? Use 2h ago for 24h guarantee + test exact hour)
        anchor_local = now_local.replace(minute=10, second=0, microsecond=0) - timedelta(hours=2)
        anchor_utc = anchor_local.astimezone(UTC)
        anchor_hour = anchor_local.hour

        # Two samples inside the same 5-min bucket (anchor_utc + 15s, anchor_utc + 95s)
        t1 = anchor_utc + timedelta(seconds=15)
        t2 = anchor_utc + timedelta(seconds=95)
        # One sample in a later 5-min bucket (+12 min)
        t3 = anchor_utc + timedelta(minutes=12, seconds=20)
        # One sample 5 days ago (visible in 7d and 30d, excluded from 24h)
        t_5d = now - timedelta(days=5)
        # One sample 20 days ago (visible in 30d only)
        t_20d = now - timedelta(days=20)
        # One stale sample 45 days ago (to be pruned)
        t_45d = now - timedelta(days=45)

        store.record_system_metrics_snapshot(
            online_users=10,
            idle_users=2,
            active_cad_users=3,
            queued_cad_users=1,
            running_jobs=3,
            queued_jobs=1,
            cpu_percent=40.0,
            memory_percent=55.0,
            disk_free_gb=120.5,
            maintenance_mode=False,
            sampled_at=t1,
        )
        store.record_system_metrics_snapshot(
            online_users=18,
            idle_users=4,
            active_cad_users=7,
            queued_cad_users=5,
            running_jobs=8,
            queued_jobs=6,
            cpu_percent=82.5,
            memory_percent=65.0,
            disk_free_gb=119.8,
            maintenance_mode=False,
            sampled_at=t2,
        )
        store.record_system_metrics_snapshot(
            online_users=12,
            idle_users=3,
            active_cad_users=4,
            queued_cad_users=0,
            running_jobs=4,
            queued_jobs=0,
            cpu_percent=50.0,
            memory_percent=78.4,
            disk_free_gb=118.2,
            maintenance_mode=True,
            sampled_at=t3,
        )
        store.record_system_metrics_snapshot(
            online_users=25,
            idle_users=5,
            active_cad_users=9,
            queued_cad_users=2,
            running_jobs=9,
            queued_jobs=2,
            cpu_percent=91.0,
            memory_percent=84.0,
            disk_free_gb=115.0,
            sampled_at=t_5d,
        )
        store.record_system_metrics_snapshot(
            online_users=30,
            idle_users=6,
            active_cad_users=11,
            queued_cad_users=3,
            running_jobs=12,
            queued_jobs=4,
            cpu_percent=70.0,
            memory_percent=60.0,
            disk_free_gb=130.0,
            sampled_at=t_20d,
        )
        store.record_system_metrics_snapshot(
            online_users=99,
            idle_users=0,
            active_cad_users=50,
            queued_cad_users=10,
            running_jobs=50,
            queued_jobs=10,
            cpu_percent=99.9,
            memory_percent=99.9,
            disk_free_gb=10.0,
            sampled_at=t_45d,
        )

        # Insert historical audit_events (within 24h + 5d ago)
        # Alice: 2 renders, 1 analyse, 1 upload, 1 render error (all in anchor_hour)
        # Also add V3_RENDER_SUBMITTED on same day to verify NO double counting!
        _insert_audit_row(store, actor_user_id=eng_a["id"], action="V3_RENDER_SUBMITTED", created_at=t1)
        _insert_audit_row(store, actor_user_id=eng_a["id"], action="V3_RENDER_COMPLETED", created_at=t1)
        _insert_audit_row(store, actor_user_id=eng_a["id"], action="V3_RENDER_COMPLETED", created_at=t2)
        _insert_audit_row(store, actor_user_id=eng_a["id"], action="V3_ANALYSE_COMPLETED", created_at=t2)
        _insert_audit_row(store, actor_user_id=eng_a["id"], action="MODEL_UPLOAD", created_at=t1)
        _insert_audit_row(
            store,
            actor_user_id=eng_a["id"],
            action="V3_RENDER_FAILED",
            created_at=t3,
            details={"status": "failed", "result": "FAILURE", "error_or_abort_reason": "crash"},
        )
        # Bob: 1 render + 1 watchdog release in 24h, plus 1 legacy V3_RENDER_SUBMITTED 5 days ago
        _insert_audit_row(store, actor_user_id=eng_b["id"], action="V3_RENDER_COMPLETED", created_at=t3)
        _insert_audit_row(
            store,
            actor_user_id=eng_b["id"],
            action="CAD_JOB_WATCHDOG_RELEASED",
            created_at=t3,
            details={"job_id": "v3r-stuck", "watchdog_released": True},
        )
        _insert_audit_row(
            store,
            actor_user_id=eng_b["id"],
            action="V3_RENDER_SUBMITTED",
            created_at=t_5d,
            details={"status_code": 200, "result": "SUCCESS"},
        )

        # Verify 24h history
        h24 = store.get_system_monitoring_history(range_key="24h", tz_offset_hours=8)
        assert h24["range"] == "24h"
        assert h24["bucket_seconds"] == 300
        assert len(h24["series"]) == 2  # t1+t2 grouped into 1 5-min bucket, t3 in second bucket

        b0 = h24["series"][0]
        assert b0["online_max"] == 18
        assert b0["online_avg"] == 14.0
        assert b0["idle_avg"] == 3.0
        assert b0["active_cad_max"] == 7
        assert b0["queued_cad_max"] == 5
        assert b0["running_jobs_max"] == 8
        assert b0["queued_jobs_max"] == 6
        assert b0["cpu_avg"] == 61.25
        assert b0["cpu_max"] == 82.5
        assert b0["memory_avg"] == 60.0
        assert b0["memory_max"] == 65.0

        peaks24 = h24["peaks"]
        assert peaks24["sample_count"] == 3
        assert peaks24["peak_online_users"] == 18
        assert peaks24["peak_online_at"] == t2.isoformat()
        assert peaks24["peak_active_cad_users"] == 7
        assert peaks24["peak_active_cad_at"] == t2.isoformat()
        assert peaks24["peak_queued_cad_users"] == 5
        assert peaks24["peak_queued_cad_at"] == t2.isoformat()
        assert peaks24["peak_running_jobs"] == 8
        assert peaks24["peak_running_jobs_at"] == t2.isoformat()
        assert peaks24["peak_cpu_percent"] == 82.5
        assert peaks24["peak_cpu_at"] == t2.isoformat()
        assert peaks24["peak_memory_percent"] == 78.4
        assert peaks24["peak_memory_at"] == t3.isoformat()
        assert peaks24["oldest_sample_at"] == t1.isoformat()
        assert peaks24["newest_sample_at"] == t3.isoformat()

        assert len(h24["hourly_profile"]) == 24
        assert h24["busiest_hour"] == f"{anchor_hour:02d}:00-{anchor_hour + 1:02d}:00"
        assert h24["hourly_profile"][anchor_hour]["online_max"] == 18
        assert h24["hourly_profile"][anchor_hour]["active_cad_max"] == 7
        assert h24["hourly_profile"][anchor_hour]["online_avg"] == pytest.approx(13.33, abs=0.05)
        assert h24["hourly_profile"][anchor_hour]["max_online_users"] == 18
        assert h24["hourly_profile"][anchor_hour]["max_active_cad_users"] == 7
        assert h24["hourly_profile"][anchor_hour]["cad_ops"] == 6

        usage24 = h24["usage_summary"]
        assert usage24["unique_active_users"] == 3  # admin (USER_CREATED) + Alice + Bob
        assert usage24["total_v3_renders"] == 3  # 2 Alice + 1 Bob (SUBMITTED not double-counted!)
        assert usage24["total_v3_analyses"] == 1
        assert usage24["total_uploads"] == 1
        assert usage24["total_errors"] == 1
        assert usage24["watchdog_releases"] == 1
        assert usage24["success_rate_pct"] == pytest.approx(83.33, abs=0.05)

        assert len(h24["top_users"]) == 2
        assert h24["top_users"][0]["display_name"] == "Alice Chen"
        assert h24["top_users"][0]["email"] == "alice@forcecon.com.tw"
        assert h24["top_users"][0]["renders"] == 2
        assert h24["top_users"][0]["errors"] == 1
        assert h24["top_users"][0]["cad_ops"] == 5
        assert h24["top_users"][1]["display_name"] == "Bob Lin"
        assert h24["top_users"][1]["renders"] == 1

        # Verify 7d includes t_5d peak + legacy pre-V5.9 V3_RENDER_SUBMITTED fallback
        h7 = store.get_system_monitoring_history(range_key="7d", tz_offset_hours=8)
        assert h7["range"] == "7d"
        assert h7["bucket_seconds"] == 1800
        assert h7["peaks"]["peak_online_users"] == 25
        assert h7["peaks"]["peak_online_at"] == t_5d.isoformat()
        assert h7["usage_summary"]["total_v3_renders"] == 4
        assert len(h7["daily_usage"]) >= 7

        # Verify 30d includes t_20d peak but NOT t_45d
        h30 = store.get_system_monitoring_history(range_key="30d", tz_offset_hours=8)
        assert h30["range"] == "30d"
        assert h30["bucket_seconds"] == 7200
        assert h30["peaks"]["peak_online_users"] == 30
        assert h30["peaks"]["peak_online_at"] == t_20d.isoformat()
        assert h30["peaks"]["sample_count"] == 5

        # Prune snapshots older than 30 days -> removes only t_45d
        pruned = store.prune_system_metrics_snapshots(retention_days=30)
        assert pruned == 1
        assert store.prune_system_metrics_snapshots(retention_days=30) == 0
    finally:
        store.close()


def test_admin_monitoring_history_endpoint_rbac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from web_app.backend import account_api, server

    monkeypatch.setenv("CAD_DISABLE_METRICS_SAMPLER", "1")
    test_store = IdentityStore(f"sqlite:///{(tmp_path / 'api_monitor.db').as_posix()}")
    monkeypatch.setattr(account_api, "store", test_store)
    monkeypatch.setattr(server, "identity_store", test_store)
    server.app.middleware_stack = None

    test_store.record_system_metrics_snapshot(
        online_users=6,
        idle_users=1,
        active_cad_users=2,
        queued_cad_users=0,
        running_jobs=2,
        queued_jobs=0,
        cpu_percent=31.5,
        memory_percent=48.2,
        disk_free_gb=250.0,
    )

    client = TestClient(server.app)
    try:
        # Unauthenticated -> 401
        unauth = client.get("/api/admin/monitoring/history?range=24h")
        assert unauth.status_code == 401

        # Admin login -> 200
        login_admin = client.post(
            "/api/auth/login",
            json={
                "email_local": "admin",
                "email_domain": "forcecon.com.tw",
                "password": "ForceconAdmin!2026",
            },
        )
        assert login_admin.status_code == 200
        admin_id = login_admin.json()["user"]["id"]

        resp = client.get("/api/admin/monitoring/history?range=24h")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["status"] == "ok"
        assert data["range"] == "24h"
        assert data["peaks"]["peak_online_users"] == 6
        assert "live" in data
        assert "online_users" in data["live"]
        assert "sampler_interval_seconds" in data
        assert len(data["hourly_profile"]) == 24

        # Invalid range -> 400
        bad = client.get("/api/admin/monitoring/history?range=999y")
        assert bad.status_code == 400

        # Create non-admin ENGINEER (complete first-login password change) and verify true RBAC HTTP 403
        created = test_store.create_user(
            {
                "email": "eng_mon@forcecon.com.tw",
                "display_name": "Engineer Mon",
                "role": "ENGINEER",
            },
            actor_user_id=admin_id,
        )
        test_store.change_password(created["id"], created["initial_password"], "EngMonPass!2026")
        eng_token, _ = test_store.create_session(created["id"])
        eng_resp = client.get(
            "/api/admin/monitoring/history?range=7d",
            headers={"Authorization": f"Bearer {eng_token}"},
        )
        assert eng_resp.status_code == 403
        assert "Administrator" in str(eng_resp.json().get("detail") or "")
    finally:
        client.close()
        test_store.close()
        server.app.middleware_stack = None


def test_isolated_batch_generate_friendly_crash_and_timeout_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from web_app.backend import server

    crash_worker = tmp_path / "crash_133_worker.py"
    crash_worker.write_text("import sys\nsys.exit(133)\n", encoding="utf-8")

    err_worker = tmp_path / "structured_err_worker.py"
    err_worker.write_text(
        """
import argparse, json
from pathlib import Path
p = argparse.ArgumentParser()
p.add_argument("--source")
p.add_argument("--staging")
p.add_argument("--progress")
p.add_argument("--result")
p.add_argument("--assembly-name", default="")
a = p.parse_args()
Path(a.result).write_text(json.dumps({"status": "error", "error_type": "ValueError", "error": "STEP 幾何為空"}), encoding="utf-8")
raise SystemExit(1)
""",
        encoding="utf-8",
    )

    slow_worker = tmp_path / "slow_worker.py"
    slow_worker.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")

    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(server, "OUTPUT_DIR", str(out_dir))
    dummy_stp = tmp_path / "part.stp"
    dummy_stp.write_text("ISO-10303-21;", encoding="utf-8")

    job_crash = str(uuid.uuid4())
    job_err = str(uuid.uuid4())
    job_timeout = str(uuid.uuid4())
    with server.jobs_lock:
        saved_jobs = dict(server.jobs)
        server.jobs[job_crash] = {"status": "processing", "total": 0, "current": 0, "message": "init"}
        server.jobs[job_err] = {"status": "processing", "total": 0, "current": 0, "message": "init"}
        server.jobs[job_timeout] = {"status": "processing", "total": 0, "current": 0, "message": "init"}

    try:
        # 1. Native signal / crash exit=133 -> friendly Traditional Chinese + [exit=133]
        monkeypatch.setattr(server, "MODEL_REANALYSIS_WORKER", str(crash_worker))
        with pytest.raises(RuntimeError) as exc_info:
            server._run_isolated_batch_generate(job_crash, str(dummy_stp), str(out_dir / "m1"))
        msg = str(exc_info.value)
        assert "此 STEP 模型在初始幾何解析時發生底層異常中斷" in msg
        assert "系統已自動隔離保護伺服器（不影響其他使用者與排隊任務）" in msg
        assert "[exit=133]" in msg

        # 2. Structured Python error from worker -> friendly Traditional Chinese with detail
        monkeypatch.setattr(server, "MODEL_REANALYSIS_WORKER", str(err_worker))
        with pytest.raises(RuntimeError) as exc_err:
            server._run_isolated_batch_generate(job_err, str(dummy_stp), str(out_dir / "m2"))
        err_msg = str(exc_err.value)
        assert "STEP 初始解析失敗" in err_msg
        assert "STEP 幾何為空" in err_msg

        # 3. Timeout -> friendly Traditional Chinese RuntimeError (advance monotonic past deadline immediately)
        import time as _time_mod

        calls = {"n": 0}
        base_mono = _time_mod.monotonic()

        def _fast_forward_monotonic() -> float:
            calls["n"] += 1
            return base_mono if calls["n"] == 1 else base_mono + 10_000.0

        monkeypatch.setattr(server, "MODEL_REANALYSIS_WORKER", str(slow_worker))
        monkeypatch.setattr(_time_mod, "monotonic", _fast_forward_monotonic)
        with pytest.raises(RuntimeError) as exc_to:
            server._run_isolated_batch_generate(job_timeout, str(dummy_stp), str(out_dir / "m3"))
        assert (
            str(exc_to.value)
            == "STEP 初始解析超過上限時間，系統已自動終止並釋放算力（不影響其他使用者），請檢查檔案大小或稍後重試。"
        )
    finally:
        with server.jobs_lock:
            server.jobs.clear()
            server.jobs.update(saved_jobs)


def test_sqlite_backward_compat_creates_metrics_table_non_destructively(tmp_path: Path):
    from sqlalchemy import inspect as sa_inspect, text

    db_url = f"sqlite:///{(tmp_path / 'legacy_upgrade.db').as_posix()}"
    store1 = IdentityStore(db_url)
    admin = store1.list_users()[0]
    eng = store1.create_user(
        {"email": "keepme@forcecon.com.tw", "display_name": "Keep Me", "role": "ENGINEER"},
        actor_user_id=admin["id"],
    )
    # Simulate an older production SQLite DB that did not yet have system_metrics_snapshots
    with store1.engine.begin() as conn:
        conn.execute(text("DROP TABLE system_metrics_snapshots"))
    assert "system_metrics_snapshots" not in sa_inspect(store1.engine).get_table_names()
    store1.close()

    # Re-opening IdentityStore must auto-create the table with zero data loss
    store2 = IdentityStore(db_url)
    try:
        assert "system_metrics_snapshots" in sa_inspect(store2.engine).get_table_names()
        emails = {u["email"] for u in store2.list_users()}
        assert eng["email"] in emails
        store2.record_system_metrics_snapshot(
            online_users=4,
            idle_users=1,
            active_cad_users=1,
            queued_cad_users=0,
            running_jobs=1,
            queued_jobs=0,
        )
        hist = store2.get_system_monitoring_history(range_key="24h")
        assert hist["peaks"]["peak_online_users"] == 4
    finally:
        store2.close()


def test_v3_render_telemetry_surfaces_optional_hlr_fields():
    from web_app.backend.v3_aag_api import _build_v3_telemetry_details, _extract_render_telemetry_meta

    payload_with_hlr = {
        "render_id": "r-hlr-1",
        "operation_id": "op-hlr-1",
        "rendered_views": ["front", "top", "left"],
        "audit": {
            "dimension_count": 12,
            "hlr_outliers_dropped": 4,
            "scale_bbox_sanity_ok": True,
        },
    }
    meta = _extract_render_telemetry_meta(payload_with_hlr, {"selections": []})
    assert meta["hlr_outliers_dropped"] == 4
    assert meta["scale_bbox_sanity_ok"] is True

    details = _build_v3_telemetry_details(
        model_id="M1",
        part_id="P1",
        dimension_count=meta["dimension_count"],
        view_count=meta["view_count"],
        hlr_outliers_dropped=meta["hlr_outliers_dropped"],
        scale_bbox_sanity_ok=meta["scale_bbox_sanity_ok"],
    )
    assert details["hlr_outliers_dropped"] == 4
    assert details["scale_bbox_sanity_ok"] is True

    # Absent on audit -> omitted cleanly (zero breaking changes)
    meta_absent = _extract_render_telemetry_meta({"audit": {"dimension_count": 5}}, {"selections": []})
    assert meta_absent["hlr_outliers_dropped"] is None
    assert meta_absent["scale_bbox_sanity_ok"] is None
    details_absent = _build_v3_telemetry_details(
        model_id="M1",
        part_id="P1",
        hlr_outliers_dropped=meta_absent["hlr_outliers_dropped"],
        scale_bbox_sanity_ok=meta_absent["scale_bbox_sanity_ok"],
    )
    assert "hlr_outliers_dropped" not in details_absent
    assert "scale_bbox_sanity_ok" not in details_absent


def test_log_retention_policy_pruning_and_admin_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from fastapi.testclient import TestClient
    from sqlalchemy import insert

    from web_app.backend import account_api, server
    from web_app.backend.identity_store import IdentityStore, audit_events

    test_store = IdentityStore(f"sqlite:///{(tmp_path / 'retention.db').as_posix()}")
    monkeypatch.setattr(account_api, "store", test_store)
    monkeypatch.setattr(server, "identity_store", test_store)
    monkeypatch.setenv("CAD_DISABLE_METRICS_SAMPLER", "1")
    server.app.middleware_stack = None

    now = datetime.now(UTC)
    # Seed old & fresh snapshots + old & fresh audit events
    test_store.record_system_metrics_snapshot(
        online_users=5, idle_users=1, active_cad_users=2, queued_cad_users=0,
        running_jobs=2, queued_jobs=0, sampled_at=now - timedelta(days=45),
    )
    test_store.record_system_metrics_snapshot(
        online_users=9, idle_users=2, active_cad_users=3, queued_cad_users=1,
        running_jobs=3, queued_jobs=1, sampled_at=now - timedelta(days=2),
    )
    with test_store.engine.begin() as conn:
        conn.execute(
            insert(audit_events).values(
                id=str(uuid.uuid4()),
                actor_user_id=None,
                action="OLD_TEST_AUDIT",
                target_type="SYSTEM",
                target_id=None,
                details_json="{}",
                created_at=now - timedelta(days=120),
            )
        )
        conn.execute(
            insert(audit_events).values(
                id=str(uuid.uuid4()),
                actor_user_id=None,
                action="RECENT_TEST_AUDIT",
                target_type="SYSTEM",
                target_id=None,
                details_json="{}",
                created_at=now - timedelta(days=5),
            )
        )

    client = TestClient(server.app)
    try:
        # Admin login
        login = client.post(
            "/api/auth/login",
            json={
                "email_local": "admin",
                "email_domain": "forcecon.com.tw",
                "password": "ForceconAdmin!2026",
            },
        )
        assert login.status_code == 200

        r_get = client.get("/api/admin/settings/log-retention")
        assert r_get.status_code == 200, r_get.text
        d_get = r_get.json()
        assert d_get["metrics_retention_days"] == 30
        assert d_get["audit_retention_days"] == 90
        assert d_get["metrics_snapshot_count"] == 2
        assert d_get["audit_event_count"] >= 2
        assert d_get["db_size_mb"] is not None

        # Out-of-range rejected (422)
        r_bad = client.put(
            "/api/admin/settings/log-retention",
            json={"metrics_retention_days": 2, "audit_retention_days": 90},
        )
        assert r_bad.status_code == 422

        # Update policy
        r_put = client.put(
            "/api/admin/settings/log-retention",
            json={"metrics_retention_days": 14, "audit_retention_days": 60},
        )
        assert r_put.status_code == 200, r_put.text
        assert r_put.json()["metrics_retention_days"] == 14
        assert r_put.json()["audit_retention_days"] == 60

        # Manual cleanup deletes 45d snapshot + 120d audit while preserving 2d snapshot + 5d audit
        r_clean = client.post("/api/admin/settings/log-retention/cleanup")
        assert r_clean.status_code == 200, r_clean.text
        d_clean = r_clean.json()
        assert d_clean["metrics_deleted"] == 1
        assert d_clean["audit_deleted"] == 1
        assert d_clean["storage"]["metrics_snapshot_count"] == 1

        # RBAC check: ENGINEER gets 403
        admin_id = login.json()["user"]["id"]
        created_eng = test_store.create_user(
            {
                "email": "ret_eng@forcecon.com.tw",
                "display_name": "Retention Engineer",
                "role": "ENGINEER",
            },
            actor_user_id=admin_id,
        )
        test_store.change_password(created_eng["id"], created_eng["initial_password"], "RetEngPass!2026")
        eng_token, _ = test_store.create_session(created_eng["id"])
        eng_headers = {"Authorization": f"Bearer {eng_token}"}
        assert client.get("/api/admin/settings/log-retention", headers=eng_headers).status_code == 403
        assert client.post("/api/admin/settings/log-retention/cleanup", headers=eng_headers).status_code == 403
    finally:
        client.close()
        test_store.close()
        server.app.middleware_stack = None
