"""Phase 4 verification: V3 AAG isolated stress worker, auto-safe runner, and FastAPI config/gate."""

from __future__ import annotations

import http.server
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _find_sample_step() -> Path:
    candidates = [
        REPO_ROOT / "auto_2d_drawing" / "output" / "1AL0W5000H-R03_batch" / "_parts" / "2AL0W5010H-R01_1.stp",
        REPO_ROOT / "models" / "1AL0W5000H-R03.stp",
    ]
    for c in candidates:
        if c.is_file():
            return c
    raise FileNotFoundError("No sample STEP file available for Phase 4 stress test")


class _MiniHealthHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')

    def log_message(self, format, *args):  # noqa: A002
        return


class TestPhase4StressTuner(unittest.TestCase):
    def test_01_isolated_v3_aag_worker_actions(self):
        step_path = _find_sample_step()
        worker = REPO_ROOT / "tools" / "cad_annotation_worker.py"
        with tempfile.TemporaryDirectory(prefix="v3_stress_worker_", ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)

            def _run(name: str, job: dict) -> dict:
                jdir = root / name
                jdir.mkdir(parents=True, exist_ok=True)
                jp = jdir / "job.json"
                rp = jdir / "result.json"
                jp.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
                proc = subprocess.run(
                    [sys.executable, str(worker), "--job", str(jp), "--result", str(rp)],
                    cwd=REPO_ROOT,
                    capture_output=True,
                    text=True,
                    timeout=180,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"{name} failed:\n{proc.stderr}\n{proc.stdout}")
                return json.loads(rp.read_text(encoding="utf-8"))

            cand = _run(
                "cand",
                {
                    "action": "v3_aag_candidates",
                    "step_path": str(step_path),
                    "part_id": step_path.stem,
                    "output_dir": str(root / "cand" / "out"),
                },
            )
            self.assertEqual(cand["status"], "ok")
            self.assertEqual(cand["candidate_engine"], "v3_aag")
            self.assertGreater(cand["rule_count"], 0)

            ana = _run(
                "ana",
                {
                    "action": "v3_aag_analysis",
                    "step_path": str(step_path),
                    "part_id": step_path.stem,
                    "output_dir": str(root / "ana" / "out"),
                },
            )
            self.assertEqual(ana["status"], "ok")
            self.assertGreater(ana["intent_count"], 0)
            self.assertGreater(ana["triangle_count"], 0)

            ren = _run(
                "ren",
                {
                    "action": "v3_aag_render",
                    "step_path": str(step_path),
                    "part_id": step_path.stem,
                    "output_dir": str(root / "ren" / "out"),
                    "selections": cand["rules"],
                },
            )
            self.assertEqual(ren["status"], "ok")
            self.assertTrue(ren["audit"]["passed"])
            for ext in ("dxf", "svg", "pdf", "png"):
                self.assertTrue(ren["files"][ext]["exists"], f"Missing {ext}")
                self.assertGreater(ren["files"][ext]["bytes"], 0)

    def test_02_v3_aag_auto_dual_capacity_runner_and_policy(self):
        from tools import admin_stress_test_runner as runner
        from web_app.backend.stress_capacity_policy import select_capacity

        step_path = _find_sample_step()
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MiniHealthHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory(prefix="v3_stress_run_", ignore_cleanup_errors=True) as tmp:
                run_dir = Path(tmp)
                config = {
                    "schema_version": 1,
                    "run_id": "stress-phase4-test",
                    "step_path": str(step_path),
                    "part_id": step_path.stem,
                    "engine": "v3_aag",
                    "test_mode": "auto_dual_capacity",
                    "max_concurrency": 1,
                    "rounds": 1,
                    "job_timeout_seconds": 180,
                    "sample_interval_seconds": 0.25,
                    "health_url": f"http://127.0.0.1:{port}/api/health",
                    "settings_before": {"analysis_max_concurrency": 1, "annotation_max_concurrency": 1},
                    "exclusive": True,
                }
                report = runner.run(config, run_dir, run_dir / "status.json", run_dir / "stop.requested")
                self.assertEqual(report["status"], "completed")
                self.assertEqual(report["engine"], "v3_aag")
                self.assertTrue(report["recommendation"]["mixed_verified"])
                self.assertGreaterEqual(report["recommendation"]["recommended_analysis_concurrency"], 1)
                self.assertGreaterEqual(report["recommendation"]["recommended_annotation_concurrency"], 1)

                selected = select_capacity(report, mode="recommendation")
                self.assertEqual(selected["scope"], "analysis_and_annotation")
                self.assertGreaterEqual(selected["analysis_max_concurrency"], 1)
                self.assertGreaterEqual(selected["annotation_max_concurrency"], 1)
                print(
                    f"[Phase4 Runner OK] engine=v3_aag mixed=PASS "
                    f"rec=({selected['analysis_max_concurrency']}/{selected['annotation_max_concurrency']})"
                )
        finally:
            server.shutdown()
            server.server_close()

    def test_03_stress_config_and_role_gate(self):
        from web_app.backend import account_api, server as web_server
        from web_app.backend.identity_store import CurrentUser

        admin = CurrentUser(
            id="adm_p4",
            username="adm_p4",
            display_name="Admin",
            email="adm_p4@local.test",
            role="ADMIN",
            is_active=True,
            must_change_password=False,
        )
        regular = CurrentUser(
            id="usr_p4",
            username="usr_p4",
            display_name="Eng",
            email="usr_p4@local.test",
            role="USER",
            is_active=True,
            must_change_password=False,
        )
        client = TestClient(web_server.app)

        # Admin sees host_profile with v3_aag default
        web_server.app.dependency_overrides[account_api.require_admin] = lambda: admin
        try:
            r = client.get("/api/admin/stress-tests/config")
            self.assertEqual(r.status_code, 200)
            data = r.json()
            hp = data.get("host_profile") or {}
            self.assertEqual(hp.get("default_engine"), "v3_aag")
            self.assertGreaterEqual(int(hp.get("cpu_count") or 0), 1)
            self.assertGreaterEqual(int(hp.get("recommended_probe_ceiling") or 0), 2)
            print(
                f"[Phase4 API OK] host_profile cpu={hp.get('cpu_count')} "
                f"ceiling={hp.get('recommended_probe_ceiling')} default_fixture={hp.get('default_fixture_name')}"
            )
        finally:
            web_server.app.dependency_overrides.clear()

        # Non-admin blocked from auto-safe endpoint
        web_server.app.dependency_overrides[account_api.require_user] = lambda: regular
        try:
            r = client.post("/api/admin/stress-tests/auto-safe", json={})
            self.assertIn(r.status_code, (401, 403))
        finally:
            web_server.app.dependency_overrides.clear()


if __name__ == "__main__":
    unittest.main()
