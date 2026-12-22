"""V5.8 Batch 2 verification: Subprocess crash isolation + Dynamic server-limit & container stress report."""

from __future__ import annotations

from pathlib import Path
import pytest

from tools.admin_stress_test_runner import _capacity_planning, _markdown
from web_app.backend.v3_isolated_worker import (
    IsolatedWorkerCrashError,
    is_subprocess_isolation_enabled,
    run_isolated_v3_job,
)


def test_isolated_worker_survives_hard_segfault_and_oom_exit(tmp_path: Path):
    # Simulate Linux SIGSEGV (128+11 = 139) -> parent MUST survive & classify as NATIVE_SEGFAULT
    with pytest.raises(IsolatedWorkerCrashError) as exc_seg:
        run_isolated_v3_job(
            "v3_prod_simulate_crash",
            {"exit_code": 139},
            runs_dir=tmp_path / "runs",
            personal_db_path=tmp_path / "personal.db",
            historical_db_path=None,
            timeout_seconds=30,
        )
    assert exc_seg.value.crash_kind == "NATIVE_SEGFAULT"
    assert "隔離" in str(exc_seg.value)

    # Simulate Linux OOM SIGKILL (128+9 = 137) -> parent MUST survive & classify as OOM_KILLED
    with pytest.raises(IsolatedWorkerCrashError) as exc_oom:
        run_isolated_v3_job(
            "v3_prod_simulate_crash",
            {"exit_code": 137},
            runs_dir=tmp_path / "runs",
            personal_db_path=tmp_path / "personal.db",
            historical_db_path=None,
            timeout_seconds=30,
        )
    assert exc_oom.value.crash_kind == "OOM_KILLED"
    assert "記憶體" in str(exc_oom.value)


def test_subprocess_isolation_default_enabled(monkeypatch):
    monkeypatch.delenv("CAD_V3_SUBPROCESS_ISOLATION", raising=False)
    assert is_subprocess_isolation_enabled() is True
    monkeypatch.setenv("CAD_V3_SUBPROCESS_ISOLATION", "0")
    assert is_subprocess_isolation_enabled() is False


def test_dynamic_server_limit_capacity_planning_and_container_recommendation():
    results = [
        {
            "workload": "analysis",
            "level": 2,
            "round": 1,
            "analysis_workers": 2,
            "annotation_workers": 0,
            "failures": 0,
            "successes": 2,
            "wall_seconds": 10.5,
            "workers": [
                {"worker": 1, "workload": "analysis", "elapsed_seconds": 9.8, "peak_rss_bytes": 420 * 1024 * 1024, "status": "ok", "exit_code": 0},
                {"worker": 2, "workload": "analysis", "elapsed_seconds": 10.2, "peak_rss_bytes": 440 * 1024 * 1024, "status": "ok", "exit_code": 0},
            ],
        },
        {
            "workload": "annotation",
            "level": 4,
            "round": 1,
            "analysis_workers": 0,
            "annotation_workers": 4,
            "failures": 0,
            "successes": 4,
            "wall_seconds": 12.5,
            "workers": [
                {"worker": i, "workload": "annotation", "elapsed_seconds": 12.0, "peak_rss_bytes": 480 * 1024 * 1024, "status": "ok", "exit_code": 0}
                for i in range(1, 5)
            ],
        },
    ]
    recommendation = {
        "recommended_analysis_concurrency": 2,
        "recommended_annotation_concurrency": 4,
        "verified_analysis_ceiling": 3,
        "verified_annotation_ceiling": 5,
        "recommended_active_heavy_users": 6,
        "verified_active_heavy_user_ceiling": 8,
        "capacity_boundary_found": True,
        "mixed_verified": True,
        "level_assessments": [],
    }
    samples = [{"cpu_count": 16, "memory_total_bytes": 32 * 1024 ** 3}]

    cp = _capacity_planning(results, recommendation, resource_samples=samples)
    assert cp["model"] == "DYNAMIC_SERVER_LIMIT_FIFO_V2"
    assert cp["recommended_simultaneous_heavy_users"] == 6

    crec = cp["container_recommendation"]
    assert crec["host_cpu_count"] == 16
    assert crec["host_memory_gb"] == 32.0
    assert crec["recommended_container_cpus"] == 14
    assert crec["measured_per_worker_peak_mb"] == pytest.approx(480.0, rel=0.05)
    assert crec["isolation_mode"] == "SUBPROCESS_PER_JOB"
    assert 'CAD_V3_SUBPROCESS_ISOLATION: "1"' in crec["docker_compose_snippet"]
    assert "免排隊" in crec["executive_summary_zh"]

    ann_pool = next(p for p in cp["pools"] if p["workload"] == "annotation")
    lim = ann_pool["server_limits"]
    # 4 slots, 12s per job -> 300s drain = 25 waves * 4 = 100 users; 600s drain = 50 waves * 4 = 200 users
    assert lim["max_zero_wait_users"] == 4
    assert lim["max_users_within_300s_drain"] == 100
    assert lim["max_users_within_600s_drain"] == 200
    assert any("免排隊極限" in s["scenario_label"] for s in ann_pool["queue_scenarios"])
    assert any("5 分鐘整批清空極限" in s["scenario_label"] for s in ann_pool["queue_scenarios"])
    assert any("10 分鐘整批清空極限" in s["scenario_label"] for s in ann_pool["queue_scenarios"])

    # Verify Markdown report builds cleanly with container YAML & server-limit table
    report = {
        "run_id": "test_run",
        "generated_at": "2026-12-23T05:30:00+08:00",
        "engine": "v3_aag",
        "fixture": {"name": "demo.stp", "bytes": 123456},
        "candidate_rule_count": 18,
        "recommendation": recommendation,
        "capacity_planning": cp,
    }
    md = _markdown(report)
    assert "本機最佳容器與隔離設定建議" in md
    assert "CAD_V3_SUBPROCESS_ISOLATION" in md
    assert "伺服器動態極限與排隊等待報告" in md
