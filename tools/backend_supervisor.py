"""Loopback-only supervisor for safely restarting the CAD FastAPI process.

Run this script instead of launching uvicorn directly in a company deployment.
The child backend receives the supervisor URL and a per-launch secret through
environment variables; browser clients never receive that secret.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]


class BackendSupervisor:
    def __init__(self, host: str, port: int, backend_host: str, backend_port: int):
        if host not in {"127.0.0.1", "localhost"}:
            raise ValueError("Supervisor must bind to loopback only")
        self.host = host
        self.port = port
        self.backend_host = backend_host
        self.backend_port = backend_port
        self.token = secrets.token_urlsafe(32)
        self._lock = threading.RLock()
        self._process: subprocess.Popen[bytes] | None = None
        self._log_handle: Any = None
        self._stopping = False
        self._restarting = False
        self._crash_restarts = 0
        self._recent_crash_ts: list[float] = []
        self._last_crash_at: str | None = None
        self._last_exit_code: int | None = None
        self._watchdog_thread: threading.Thread | None = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            running = self._process is not None and self._process.poll() is None
            return {
                "status": "ok",
                "backend_running": running,
                "backend_pid": self._process.pid if running else None,
                "backend_port": self.backend_port,
                "watchdog_enabled": True,
                "crash_restarts": self._crash_restarts,
                "last_crash_at": self._last_crash_at,
                "last_exit_code": self._last_exit_code,
            }

    def _log_watchdog(self, message: str) -> None:
        try:
            runtime_dir = REPO_ROOT / ".codex_runtime"
            runtime_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with (runtime_dir / "supervisor_watchdog.log").open("a", encoding="utf-8") as fh:
                fh.write(f"[{stamp}] {message}\n")
        except Exception:
            pass

    def start_watchdog(self) -> None:
        if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
            return
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop,
            name="cad-supervisor-watchdog",
            daemon=True,
        )
        self._watchdog_thread.start()

    def _watchdog_loop(self) -> None:
        backoffs = (1.0, 2.0, 5.0, 10.0)
        while not self._stopping:
            time.sleep(2.0)
            if self._stopping:
                break
            crashed_code: int | None = None
            with self._lock:
                if (
                    not self._restarting
                    and not self._stopping
                    and self._process is not None
                    and self._process.poll() is not None
                ):
                    crashed_code = int(self._process.returncode or 0)
                    self._process = None
                    if self._log_handle is not None:
                        try:
                            self._log_handle.close()
                        except Exception:
                            pass
                        self._log_handle = None
            if crashed_code is None:
                continue

            now_ts = time.monotonic()
            self._recent_crash_ts = [t for t in self._recent_crash_ts if now_ts - t <= 60.0]
            self._recent_crash_ts.append(now_ts)
            self._crash_restarts += 1
            self._last_crash_at = datetime.now().isoformat(timespec="seconds")
            self._last_exit_code = crashed_code

            if len(self._recent_crash_ts) >= 5:
                delay = 30.0
                self._log_watchdog(
                    f"Backend crashed {len(self._recent_crash_ts)} times in 60s (exit={crashed_code}); "
                    f"cooling down {delay:.0f}s before restart #{self._crash_restarts}"
                )
            else:
                delay = backoffs[min(len(self._recent_crash_ts) - 1, len(backoffs) - 1)]
                self._log_watchdog(
                    f"Backend exited unexpectedly (exit={crashed_code}); "
                    f"auto-restarting in {delay:.1f}s (restart #{self._crash_restarts})"
                )
            time.sleep(delay)
            if not self._stopping and not self._restarting:
                try:
                    info = self.start_backend()
                    self._log_watchdog(f"Backend auto-restarted cleanly (pid={info.get('backend_pid')})")
                except Exception as exc:
                    self._log_watchdog(f"Backend auto-restart failed: {exc}")

    def start_backend(self) -> dict[str, Any]:
        with self._lock:
            if self._process is not None and self._process.poll() is None:
                return self.status()
            runtime_dir = REPO_ROOT / ".codex_runtime"
            runtime_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            self._log_handle = (runtime_dir / f"supervised_backend_{stamp}.log").open("ab")
            environment = os.environ.copy()
            environment["CAD_BACKEND_SUPERVISOR_URL"] = f"http://{self.host}:{self.port}"
            environment["CAD_BACKEND_SUPERVISOR_TOKEN"] = self.token
            self._process = subprocess.Popen(
                [
                    sys.executable, "-m", "uvicorn", "web_app.backend.server:app",
                    "--host", self.backend_host, "--port", str(self.backend_port),
                ],
                cwd=REPO_ROOT,
                env=environment,
                stdout=self._log_handle,
                stderr=subprocess.STDOUT,
            )
            return self.status()

    def stop_backend(self) -> None:
        with self._lock:
            process = self._process
            if process is not None and process.poll() is None:
                if os.name == "nt":
                    completed = subprocess.run(
                        ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                        timeout=20,
                    )
                    if completed.returncode != 0 and process.poll() is None:
                        process.terminate()
                else:
                    process.terminate()
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            self._process = None
            if self._log_handle is not None:
                self._log_handle.close()
                self._log_handle = None

    def restart_after_response(self) -> None:
        self._restarting = True
        try:
            time.sleep(0.5)
            self.stop_backend()
            time.sleep(0.5)
            self.start_backend()
        finally:
            self._restarting = False


def handler_for(supervisor: BackendSupervisor):
    class Handler(BaseHTTPRequestHandler):
        server_version = "CADBackendSupervisor/1.0"

        def _authorized(self) -> bool:
            return secrets.compare_digest(
                self.headers.get("Authorization", ""), f"Bearer {supervisor.token}"
            )

        def _send(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - stdlib handler contract
            if not self._authorized():
                self._send(401, {"detail": "Unauthorized"})
                return
            if self.path != "/health":
                self._send(404, {"detail": "Not found"})
                return
            self._send(200, supervisor.status())

        def do_POST(self) -> None:  # noqa: N802 - stdlib handler contract
            if not self._authorized():
                self._send(401, {"detail": "Unauthorized"})
                return
            if self.path != "/restart":
                self._send(404, {"detail": "Not found"})
                return
            threading.Thread(target=supervisor.restart_after_response, daemon=True).start()
            self._send(202, {"status": "accepted", "action": "restart"})

        def log_message(self, format_string: str, *args: Any) -> None:
            return

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--backend-host", default="0.0.0.0")
    parser.add_argument("--backend-port", type=int, default=8000)
    args = parser.parse_args()
    supervisor = BackendSupervisor(args.host, args.port, args.backend_host, args.backend_port)
    server = ThreadingHTTPServer((args.host, args.port), handler_for(supervisor))
    supervisor.start_backend()
    supervisor.start_watchdog()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        supervisor._stopping = True
        server.server_close()
        supervisor.stop_backend()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
