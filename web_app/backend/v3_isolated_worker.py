"""Isolated subprocess worker for production V5.8 OCCT analysis and 2D rendering.

Runs heavy OpenCASCADE B-Rep analysis and 2D DXF/SVG rendering in a dedicated child OS
process so that:
1. A native C++ crash (OpenCASCADE SIGSEGV / Access Violation) or OS OOM kill ONLY
   terminates the single failing job's child process — NEVER the main FastAPI server,
   NEVER other concurrent users, and NEVER the FIFO queue.
2. Each concurrent heavy job gets its own Python GIL and multi-core CPU parallelism,
   matching the multi-process stress-test worker model 1:1.
3. Every job enforces a hard wall-clock timeout and returns structured crash feedback.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Dict, Optional

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class IsolatedWorkerCrashError(RuntimeError):
    """Raised when an isolated V3/V5 worker subprocess crashes, times out, or hits OOM."""

    def __init__(
        self,
        message: str,
        *,
        crash_kind: str = "WORKER_CRASH",
        exit_code: Optional[int] = None,
        stderr_tail: str = "",
    ) -> None:
        super().__init__(message)
        self.crash_kind = crash_kind
        self.exit_code = exit_code
        self.stderr_tail = stderr_tail


class IsolatedWorkerCancelledError(RuntimeError):
    """Raised when a queued or running isolated worker is explicitly cancelled or watchdog-released."""


_ACTIVE_PROCS_LOCK = threading.RLock()
_ACTIVE_PROCS: Dict[str, subprocess.Popen] = {}


def terminate_isolated_job(job_id: str) -> bool:
    """Force-terminate an active isolated subprocess by job_id (if running)."""
    with _ACTIVE_PROCS_LOCK:
        proc = _ACTIVE_PROCS.get(str(job_id))
    if proc is None:
        return False
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3.0)
        return True
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        return True


def is_subprocess_isolation_enabled() -> bool:
    raw = str(os.environ.get("CAD_V3_SUBPROCESS_ISOLATION", "1")).strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _default_timeout_seconds(action: str) -> int:
    if action == "v3_prod_render":
        return max(30, int(os.environ.get("CAD_V3_RENDER_TIMEOUT_SEC", "420") or 420))
    return max(30, int(os.environ.get("CAD_V3_ANALYSIS_TIMEOUT_SEC", "300") or 300))


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8")
    os.replace(tmp, path)


def _classify_crash(exit_code: int, stderr_tail: str) -> tuple[str, str]:
    """Translate OS exit code / signal into an engineer-friendly crash explanation."""
    lower_err = (stderr_tail or "").lower()
    # Linux negative signal codes (-9 SIGKILL/OOM, -11 SIGSEGV, -6 SIGABRT) or 128+sig
    sig_num: Optional[int] = None
    if exit_code < 0:
        sig_num = -exit_code
    elif 128 < exit_code <= 192:
        sig_num = exit_code - 128

    if sig_num == 9 or "memoryerror" in lower_err or "oom" in lower_err or "killed" in lower_err:
        return (
            "OOM_KILLED",
            "此模型幾何運算超出記憶體上限，系統已自動隔離終止（不影響其他使用者與排隊任務），建議改選單一零件或聯絡管理員。",
        )
    # Windows Access Violation (0xC0000005 = 3221225477 or signed -1073741819), Stack Overflow (0xC00000FD)
    if (
        sig_num in (6, 11, 7, 4, 8)
        or exit_code in (3221225477, -1073741819, 3221225725, -1073741571, 3221226505, -1073740791)
        or "segmentation fault" in lower_err
        or "access violation" in lower_err
    ):
        return (
            "NATIVE_SEGFAULT",
            "此 STEP 模型在 3D 幾何核心處理時發生底層異常中斷，系統已自動隔離保護伺服器（不影響其他使用者與排隊任務），請檢查 STEP 檔案完整性或重試。",
        )
    return (
        "WORKER_EXITED",
        f"背景 CAD 獨立行程異常終止（exit code {exit_code}），系統已自動隔離保護不影響其他任務，請稍後重試。",
    )


def _apply_optional_posix_mem_limit() -> None:
    """Apply optional soft virtual memory cap on Linux when CAD_V3_WORKER_MEM_LIMIT_MB is set."""
    if os.name == "nt":
        return
    raw_mb = str(os.environ.get("CAD_V3_WORKER_MEM_LIMIT_MB", "")).strip()
    if not raw_mb:
        return
    try:
        mb = int(raw_mb)
        if mb < 512:
            return
        import resource

        limit_bytes = mb * 1024 * 1024
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        if hard == resource.RLIM_INFINITY or limit_bytes <= hard:
            resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, hard))
    except Exception:
        pass


def run_isolated_v3_job(
    action: str,
    payload: Dict[str, Any],
    *,
    runs_dir: Path,
    personal_db_path: Path,
    historical_db_path: Optional[Path],
    timeout_seconds: Optional[int] = None,
    job_id: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Execute ``action`` inside an isolated child OS process and return its JSON output."""
    if cancel_event is not None and cancel_event.is_set():
        raise IsolatedWorkerCancelledError("背景任務在啟動前已取消並釋放資源。")
    eff_timeout = int(timeout_seconds or _default_timeout_seconds(action))
    with tempfile.TemporaryDirectory(prefix=f"v3_iso_{action}_") as tmp_str:
        tdir = Path(tmp_str)
        job_path = tdir / "job.json"
        res_path = tdir / "result.json"
        log_path = tdir / "worker.log"

        envelope = {
            "action": action,
            "runs_dir": str(Path(runs_dir).resolve()),
            "personal_db_path": str(Path(personal_db_path).resolve()),
            "historical_db_path": str(Path(historical_db_path).resolve()) if historical_db_path else None,
            "payload": payload,
        }
        _atomic_write_json(job_path, envelope)

        cmd = [
            sys.executable,
            "-m",
            "web_app.backend.v3_isolated_worker",
            "--job",
            str(job_path),
            "--result",
            str(res_path),
        ]
        env = os.environ.copy()
        py_path = env.get("PYTHONPATH", "")
        root_str = str(REPO_ROOT)
        if root_str not in py_path.split(os.pathsep):
            env["PYTHONPATH"] = f"{root_str}{os.pathsep}{py_path}" if py_path else root_str
        # Prevent nested isolation inside child
        env["CAD_V3_SUBPROCESS_ISOLATION"] = "0"

        with log_path.open("wb") as log_fh:
            proc = subprocess.Popen(
                cmd,
                cwd=str(REPO_ROOT),
                env=env,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
            )
            if job_id:
                with _ACTIVE_PROCS_LOCK:
                    _ACTIVE_PROCS[str(job_id)] = proc
            started_mono = time.monotonic()
            exit_code: Optional[int] = None
            try:
                while True:
                    rc = proc.poll()
                    if rc is not None:
                        exit_code = int(rc)
                        break
                    if cancel_event is not None and cancel_event.is_set():
                        try:
                            proc.terminate()
                            proc.wait(timeout=2.0)
                        except Exception:
                            try:
                                proc.kill()
                                proc.wait(timeout=3.0)
                            except Exception:
                                pass
                        raise IsolatedWorkerCancelledError("背景 CAD 任務已終止並釋放伺服器算力。")
                    if time.monotonic() - started_mono > eff_timeout:
                        try:
                            proc.kill()
                            proc.wait(timeout=5)
                        except Exception:
                            pass
                        raise IsolatedWorkerCrashError(
                            f"此模型運算超過單任務上限（{eff_timeout} 秒），系統已自動安全終止並釋放排隊資源。",
                            crash_kind="TIMEOUT",
                            exit_code=-1,
                        )
                    time.sleep(0.2)
            finally:
                if job_id:
                    with _ACTIVE_PROCS_LOCK:
                        _ACTIVE_PROCS.pop(str(job_id), None)

        stderr_tail = ""
        try:
            stderr_tail = log_path.read_text(encoding="utf-8", errors="replace")[-1200:]
        except Exception:
            pass

        if res_path.is_file():
            try:
                out = json.loads(res_path.read_text(encoding="utf-8"))
            except Exception as exc:
                raise IsolatedWorkerCrashError(
                    f"背景工作行程結果解析失敗：{exc}",
                    crash_kind="BAD_RESULT",
                    exit_code=exit_code,
                    stderr_tail=stderr_tail,
                ) from exc
            if out.get("ok"):
                return dict(out.get("result") or {})
            err_msg = str(out.get("error") or "未知執行錯誤")
            raise RuntimeError(err_msg)

        # No result.json produced -> hard crash (segfault / OOM / abrupt exit)
        kind, friendly = _classify_crash(int(exit_code), stderr_tail)
        raise IsolatedWorkerCrashError(
            friendly,
            crash_kind=kind,
            exit_code=int(exit_code),
            stderr_tail=stderr_tail,
        )


def _execute_worker_action(envelope: Dict[str, Any]) -> Dict[str, Any]:
    from drawing_v3_aag import V3EngineService

    _apply_optional_posix_mem_limit()
    action = str(envelope.get("action") or "")
    runs_dir = Path(envelope["runs_dir"])
    personal_db = Path(envelope["personal_db_path"])
    hist_raw = envelope.get("historical_db_path")
    hist_db = Path(hist_raw) if hist_raw else None
    p = dict(envelope.get("payload") or {})

    if action == "v3_prod_simulate_crash":
        # Dedicated test hook for verifying parent resilience against abrupt C-level/process exit
        os._exit(int(p.get("exit_code", 139)))

    svc = V3EngineService(
        runs_dir=runs_dir,
        personal_db_path=personal_db,
        historical_db_path=hist_db,
    )

    if action == "v3_prod_analyse":
        return svc.load_and_analyse(
            Path(p["stp_path"]),
            profile_id=str(p["profile_id"]),
            customer_id=p.get("customer_id") or None,
            reference_source_mode=p.get("reference_source_mode") or None,
            force_refresh=bool(p.get("force_refresh", False)),
        )

    if action == "v3_prod_apply_company_drawing":
        return svc.map_company_drawing_rules(
            Path(p["stp_path"]),
            str(p["drawing_file"]),
            profile_id=str(p["profile_id"]),
            customer_id=p.get("customer_id") or None,
        )

    if action == "v3_prod_render":
        return svc.render_and_optionally_archive(
            Path(p["stp_path"]),
            list(p.get("selections") or []),
            Path(p["out_dir"]),
            part_name=str(p.get("part_name") or "PART"),
            profile_id=str(p["profile_id"]),
            customer_id=p.get("customer_id") or None,
            material_process=str(p.get("material_process") or "UNSPECIFIED"),
            drawing_notes=list(p.get("drawing_notes") or []),
            include_section=bool(p.get("include_section", False)),
            simplified_views=bool(p.get("simplified_views", False)),
            archive_to_personal=bool(p.get("archive_to_personal", False)),
            enabled_views=p.get("enabled_views"),
            render_theme=str(p.get("render_theme") or "dark"),
            reference_drawing_file=p.get("reference_drawing_file") or None,
            general_tolerance_table=p.get("general_tolerance_table"),
            approved_process_callouts=p.get("approved_process_callouts"),
            view_alignment_plan=p.get("view_alignment_plan"),
            surface_zone_overrides=p.get("surface_zone_overrides"),
            thermal_zone_override=p.get("thermal_zone_override"),
            show_datum_symbols=bool(p.get("show_datum_symbols", True)),
            show_overlay_circles=bool(p.get("show_overlay_circles", True)),
            balloon_mode=str(p.get("balloon_mode") or "all_sequential"),
            balloon_color_scheme=str(p.get("balloon_color_scheme") or "dual"),
            balloon_numbering_mode=str(p.get("balloon_numbering_mode") or "dual"),
            show_bom_balloons=bool(p.get("show_bom_balloons", False)),
            include_iso=p.get("include_iso"),
        )

    raise ValueError(f"Unsupported isolated worker action: {action}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job", required=True)
    parser.add_argument("--result", required=True)
    args = parser.parse_args()

    job_path = Path(args.job)
    res_path = Path(args.result)
    started = time.perf_counter()
    try:
        envelope = json.loads(job_path.read_text(encoding="utf-8"))
        result = _execute_worker_action(envelope)
        _atomic_write_json(
            res_path,
            {
                "ok": True,
                "pid": os.getpid(),
                "elapsed_seconds": round(time.perf_counter() - started, 3),
                "result": result,
            },
        )
        return 0
    except Exception as exc:
        _atomic_write_json(
            res_path,
            {
                "ok": False,
                "pid": os.getpid(),
                "elapsed_seconds": round(time.perf_counter() - started, 3),
                "error_type": type(exc).__name__,
                "error": str(exc),
                "traceback": traceback.format_exc()[-2000:],
            },
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
