"""Production FastAPI router integrating top-level `drawing_v3_aag` into CAD `web_app`.

Key production invariants:
1. Imports strictly from top-level `drawing_v3_aag` (zero `experimental_lab` runtime dependency).
2. Every request is strictly scoped to `current_user.id` (`profile_id`) for multi-engineer isolation.
3. Heavy 3D AAG analysis and 2D HLR rendering are governed by the main server's
   `DynamicCapacityLimiter` (`analysis_slots` / `annotation_slots`), maintenance mode, and
   exclusive stress-test gates, and report live counts to `/api/system/status` and `/api/admin/runtime`.
4. Regular engineers default directly to `v3_aag` with archived engines hidden; administrators can
   still inspect/switch to archived `experimental_v026` and `legacy_smart` engines.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import FileResponse

from drawing_v3_aag import (
    DEFAULT_PERSONAL_DB,
    DEFAULT_V3_HIST_DB,
    ENGINE_DISPLAY_NAME,
    ENGINE_ID,
    ENGINE_VERSION,
    V3EngineService,
)
from web_app.backend.account_api import require_user
from web_app.backend.identity_store import CurrentUser
from web_app.backend.v3_isolated_worker import (
    IsolatedWorkerCancelledError,
    IsolatedWorkerCrashError,
    is_subprocess_isolation_enabled,
    run_isolated_v3_job,
    terminate_isolated_job,
)

router = APIRouter(prefix="/api/v3", tags=["v3-aag"])

REPO_ROOT = Path(__file__).resolve().parents[2]


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class V3RuntimeBridge:
    """Dependency bridge injected by `web_app/backend/server.py`."""

    output_root: Path
    models_root: Path
    analysis_slots: Any
    annotation_slots: Any
    analysis_capacity_fn: Callable[[], int]
    annotation_capacity_fn: Callable[[], int]
    reject_heavy_fn: Callable[[], None]
    assert_model_access_fn: Callable[[CurrentUser, str], None]
    resolve_step_fn: Callable[[str, str], Path]
    audit_event_fn: Optional[Callable[[Optional[str], str, Optional[str], Optional[str], Dict[str, Any]], None]] = None


_bridge: Optional[V3RuntimeBridge] = None
_service_lock = threading.RLock()
_v3_service: Optional[V3EngineService] = None

_v3_jobs_lock = threading.RLock()
_v3_active_jobs: Dict[str, Dict[str, Any]] = {}
_v3_render_jobs: Dict[str, Dict[str, Any]] = {}
_v3_analysis_jobs: Dict[str, Dict[str, Any]] = {}
_v3_job_cancels: Dict[str, tuple[threading.Event, str]] = {}
_v3_watchdog_started = False
_v3_git_commit_cache: Optional[str] = None
_v3_render_executor = ThreadPoolExecutor(max_workers=16, thread_name_prefix="v3-render")
_v3_analysis_executor = ThreadPoolExecutor(max_workers=16, thread_name_prefix="v3-analysis")
_V3_ACTIVE_RENDER_STATUSES = ("queued", "processing", "finalizing")
_V3_RENDER_JOB_RETENTION = 300

FULL_ASSEMBLY_PART_IDS = ("_full_assembly", "__full_assembly__")

_OPERATION_LABELS: Dict[str, str] = {
    "v3_analyse": "V3 B-Rep AAG 特徵分析",
    "v3_mesh": "V3 3D 面網格匯出",
    "v3_recommend_tolerances": "V3 公差推薦計算",
    "v3_apply_company_drawing": "V3 套用參考圖規則",
    "v3_render": "V3 多視圖工程圖產出",
    "v4_generate_notes": "V4 工程註記生成",
    "v4_derived_materials": "V4 BOM 衍生包材解析",
    "v4_generate_2d_sheet": "V4 參數化 2D 圖紙產出",
}


def is_full_assembly_part_id(part_id: Optional[str]) -> bool:
    """Return True for both canonical single-underscore and double-underscore full-assembly tokens."""
    return str(part_id or "").strip() in FULL_ASSEMBLY_PART_IDS


def configure_v3_runtime_bridge(bridge: V3RuntimeBridge) -> None:
    """Wire main server's concurrency limiters, model access guard, and paths."""
    global _bridge, _v3_service
    with _service_lock:
        _bridge = bridge
        runs_dir = bridge.output_root / "_v3_aag_runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        personal_db_env = os.environ.get("CAD_V3_PERSONAL_DB", "").strip()
        personal_db = Path(personal_db_env) if personal_db_env else DEFAULT_PERSONAL_DB
        hist_db_env = os.environ.get("CAD_V3_HISTORICAL_DB", "").strip()
        hist_db = Path(hist_db_env) if hist_db_env else DEFAULT_V3_HIST_DB
        _v3_service = V3EngineService(
            runs_dir,
            personal_db_path=personal_db,
            historical_db_path=hist_db,
        )
    _ensure_v3_watchdog_started()


def _emit_v3_audit(
    actor_user_id: Optional[str],
    action: str,
    target_type: Optional[str],
    target_id: Optional[str],
    details: Dict[str, Any],
) -> None:
    bridge = _bridge
    if bridge is None or bridge.audit_event_fn is None:
        return
    try:
        bridge.audit_event_fn(actor_user_id, action, target_type, target_id, details)
    except Exception:
        pass


def _get_cancel_event(job_id: str) -> threading.Event:
    with _v3_jobs_lock:
        entry = _v3_job_cancels.get(job_id)
        if entry is None:
            ev = threading.Event()
            _v3_job_cancels[job_id] = (ev, "")
            return ev
        return entry[0]


def _get_cancel_reason(job_id: str) -> str:
    with _v3_jobs_lock:
        entry = _v3_job_cancels.get(job_id)
        return entry[1] if entry else ""


def _set_job_cancelled(
    job_id: str,
    reason: str,
    *,
    stage: str = "cancelled",
    watchdog_released: bool = False,
) -> bool:
    """Mark a queued or running V3 analysis/render job as cancelled and kill its child process."""
    matched = False
    with _v3_jobs_lock:
        entry = _v3_job_cancels.get(job_id)
        if entry is None:
            ev = threading.Event()
            ev.set()
            _v3_job_cancels[job_id] = (ev, reason)
        else:
            ev, _ = entry
            ev.set()
            _v3_job_cancels[job_id] = (ev, reason)

        done_at = _utc_iso()
        for store_dict in (_v3_analysis_jobs, _v3_render_jobs):
            job = store_dict.get(job_id)
            if job is not None and job.get("status") in _V3_ACTIVE_RENDER_STATUSES:
                matched = True
                job.update(
                    status="error",
                    stage=stage,
                    progress=1.0,
                    error=reason,
                    message=reason,
                    watchdog_released=bool(watchdog_released),
                    cancelled=True,
                    completed_at=done_at,
                )
        if matched:
            _v3_active_jobs.pop(job_id, None)
    terminate_isolated_job(job_id)
    return matched


def _acquire_slot_cancellable(slots: Any, capacity_fn: Callable[[], int], cancel_event: threading.Event, job_id: str) -> None:
    """Wait for a dynamic capacity slot while checking cancellation every 0.25s."""
    while True:
        if cancel_event.is_set():
            raise IsolatedWorkerCancelledError(_get_cancel_reason(job_id) or "背景排隊任務已取消並釋放資源。")
        if slots.acquire(capacity_fn, blocking=False):
            return
        cancel_event.wait(timeout=0.25)


def cancel_user_v3_jobs(
    user_id: str,
    reason: str,
    *,
    audit_action: str = "CAD_JOB_CANCELLED_BY_AUTH",
) -> int:
    """Cancel all queued/running V3 analysis & render jobs for ``user_id`` and terminate subprocesses."""
    uid = str(user_id or "").strip()
    if not uid:
        return 0
    targets: List[tuple[str, Dict[str, Any]]] = []
    with _v3_jobs_lock:
        for store_dict in (_v3_analysis_jobs, _v3_render_jobs):
            for jid, item in store_dict.items():
                if str(item.get("owner_user_id") or "") == uid and item.get("status") in _V3_ACTIVE_RENDER_STATUSES:
                    targets.append((jid, dict(item)))
    cancelled_ids: List[str] = []
    for jid, _ in targets:
        if _set_job_cancelled(jid, reason, stage="cancelled", watchdog_released=False):
            cancelled_ids.append(jid)
    if cancelled_ids:
        _emit_v3_audit(
            uid,
            audit_action,
            "USER",
            uid,
            {
                "cancelled_count": len(cancelled_ids),
                "cancelled_job_ids": cancelled_ids,
                "reason": reason,
            },
        )
    return len(cancelled_ids)


def _parse_iso_ts(raw: Optional[str]) -> Optional[float]:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def run_v3_watchdog_sweep(
    *,
    analysis_max_sec: Optional[float] = None,
    render_max_sec: Optional[float] = None,
    queue_max_sec: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Inspect all active/queued V3 jobs and force-release stuck or timed-out processes."""
    now_ts = time.time()
    eff_ana_sec = float(
        analysis_max_sec
        if analysis_max_sec is not None
        else max(60, int(os.environ.get("CAD_V3_ANALYSIS_WATCHDOG_SEC", "360") or 360))
    )
    eff_ren_sec = float(
        render_max_sec
        if render_max_sec is not None
        else max(60, int(os.environ.get("CAD_V3_RENDER_WATCHDOG_SEC", "480") or 480))
    )
    eff_q_sec = float(
        queue_max_sec
        if queue_max_sec is not None
        else max(120, int(os.environ.get("CAD_V3_QUEUE_STALE_SEC", "1800") or 1800))
    )

    to_release: List[Dict[str, Any]] = []
    with _v3_jobs_lock:
        for kind, store_dict, max_run in (
            ("analysis", _v3_analysis_jobs, eff_ana_sec),
            ("annotation", _v3_render_jobs, eff_ren_sec),
        ):
            for jid, item in list(store_dict.items()):
                st = item.get("status")
                if st not in _V3_ACTIVE_RENDER_STATUSES:
                    continue
                if st == "queued":
                    created_ts = _parse_iso_ts(item.get("created_at"))
                    if created_ts is not None and (now_ts - created_ts) > eff_q_sec:
                        to_release.append({
                            "job_id": jid,
                            "kind": kind,
                            "owner_user_id": item.get("owner_user_id"),
                            "model_id": item.get("model_id"),
                            "part_id": item.get("part_id"),
                            "elapsed_seconds": round(now_ts - created_ts, 1),
                            "reason": f"排隊等待已超過 {int(eff_q_sec)} 秒未取得算力，系統看門狗已自動取消並通知釋放，請重新操作。",
                        })
                else:
                    started_ts = _parse_iso_ts(item.get("started_at")) or _parse_iso_ts(item.get("created_at"))
                    if started_ts is not None and (now_ts - started_ts) > max_run:
                        to_release.append({
                            "job_id": jid,
                            "kind": kind,
                            "owner_user_id": item.get("owner_user_id"),
                            "model_id": item.get("model_id"),
                            "part_id": item.get("part_id"),
                            "elapsed_seconds": round(now_ts - started_ts, 1),
                            "reason": f"此任務執行超過 {int(max_run)} 秒疑似卡住或無回應，系統定期巡檢已自動安全終止並釋放伺服器算力，請重試。",
                        })

    released: List[Dict[str, Any]] = []
    for entry in to_release:
        if _set_job_cancelled(
            entry["job_id"],
            entry["reason"],
            stage="timeout",
            watchdog_released=True,
        ):
            released.append(entry)
            _emit_v3_audit(
                entry.get("owner_user_id"),
                "CAD_JOB_WATCHDOG_RELEASED",
                "CAD_JOB",
                entry["job_id"],
                entry,
            )
    return released


def _ensure_v3_watchdog_started() -> None:
    global _v3_watchdog_started
    with _service_lock:
        if _v3_watchdog_started:
            return
        _v3_watchdog_started = True

    interval = max(5, int(os.environ.get("CAD_V3_WATCHDOG_INTERVAL_SEC", "15") or 15))

    def _loop() -> None:
        while True:
            time.sleep(interval)
            try:
                run_v3_watchdog_sweep()
            except Exception:
                pass

    t = threading.Thread(target=_loop, name="v3-job-watchdog", daemon=True)
    t.start()


def _current_git_commit() -> str:
    global _v3_git_commit_cache
    if _v3_git_commit_cache is not None:
        return _v3_git_commit_cache
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(REPO_ROOT),
            stderr=subprocess.DEVNULL,
            timeout=3,
        ).decode("utf-8", errors="replace").strip()
        _v3_git_commit_cache = out or "unknown"
    except Exception:
        _v3_git_commit_cache = "unknown"
    return _v3_git_commit_cache


def _file_sha256_safe(path: Path) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _write_v3_operation_audit(
    bridge: V3RuntimeBridge,
    current_user: CurrentUser,
    operation_id: str,
    params: Dict[str, Any],
    *,
    status: str,
    message: str,
    started_at: Optional[str],
    completed_at: str,
    elapsed_seconds: float,
    result_payload: Optional[Dict[str, Any]] = None,
    failure: Optional[Dict[str, Any]] = None,
    source_operation_id: Optional[str] = None,
) -> Optional[Path]:
    """Write standardized V5.8 audit JSON + gzipped replay snapshot readable by AdminOperationReplayPage."""
    try:
        model_id = str(params.get("model_id") or "")
        part_id = str(params.get("part_id") or "")
        if not model_id or not part_id:
            return None
        safe_part = re.sub(r"[^A-Za-z0-9._-]+", "_", part_id).strip("_") or "part"
        audit_dir = bridge.output_root / model_id / "_users" / str(current_user.id) / "_annotation_audit" / safe_part
        audit_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        audit_path = audit_dir / f"{stamp}_{operation_id}.json"
        replay_gz_path = audit_dir / f"{stamp}_{operation_id}_replay.json.gz"

        stp_path = Path(str(params["stp_path"]))
        stp_stat = stp_path.stat() if stp_path.is_file() else None
        model_fp = {
            "sha256": _file_sha256_safe(stp_path) if stp_stat else None,
            "size_bytes": stp_stat.st_size if stp_stat else None,
            "mtime_ns": stp_stat.st_mtime_ns if stp_stat else None,
        }
        runtime_fp = {
            "git_commit": _current_git_commit(),
            "python": sys.version.split()[0],
            "engine_id": ENGINE_ID,
            "engine_version": ENGINE_VERSION,
        }

        selections = list(params.get("selections") or [])
        feature_records = []
        for idx, sel in enumerate(selections):
            if not isinstance(sel, dict):
                continue
            feature_records.append({
                "id": str(sel.get("intent_id") or f"v3_{idx}"),
                "rule_id": str(sel.get("intent_id") or f"v3_{idx}"),
                "name": str(sel.get("label") or sel.get("feature_role") or sel.get("category") or sel.get("intent_id") or f"特徵 #{idx + 1}"),
                "category": str(sel.get("category") or "LINEAR"),
                "feature_family": str(sel.get("feature_role") or ""),
                "preferred_view": str(sel.get("preferred_view") or ""),
                "nominal_value": sel.get("nominal_value"),
                "tolerance": sel.get("tolerance_spec"),
                "tolerance_config": sel.get("tolerance_spec"),
                "pattern_count": sel.get("pattern_count"),
                "enabled": True,
            })

        ref_file = str(params.get("reference_drawing_file") or "").strip()
        ref_meta_in = params.get("reference_drawing_meta") if isinstance(params.get("reference_drawing_meta"), dict) else {}
        ref_drawing_obj: Optional[Dict[str, Any]] = None
        if ref_file:
            ref_drawing_obj = {
                "drawing_file": ref_file,
                "similarity": ref_meta_in.get("similarity"),
                "source": ref_meta_in.get("source") or "company_kb",
                "title": ref_meta_in.get("title") or "",
                "preview_url": f"/api/v3/reference-drawing/{quote(ref_file, safe='')}",
            }

        req_snapshot_clean = {k: v for k, v in params.items() if k != "stp_path"}
        req_hash = hashlib.sha256(
            json.dumps(req_snapshot_clean, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        ).hexdigest()[:16]

        replay_snapshot_payload = {
            "schema_version": 2,
            "engine_id": ENGINE_ID,
            "engine_version": ENGINE_VERSION,
            "model": model_fp,
            "runtime": runtime_fp,
            "worker_request": {
                "candidate_engine": ENGINE_ID,
                "model_id": model_id,
                "part_id": part_id,
                "step_path": str(stp_path),
                "include_half_section": bool(params.get("include_section", False)),
                "feature_records": feature_records,
                "reference_drawing": ref_drawing_obj,
                "v3_params": {
                    **req_snapshot_clean,
                    "stp_path": str(stp_path),
                },
            },
        }
        with gzip.open(replay_gz_path, "wt", encoding="utf-8") as gz_fh:
            json.dump(replay_snapshot_payload, gz_fh, ensure_ascii=False, default=str)

        files_out = dict((result_payload or {}).get("files") or {})
        if result_payload:
            for k in ("svg_url", "svg_dark_url", "svg_light_url", "png_url", "png_dark_url"):
                if result_payload.get(k):
                    files_out[k] = result_payload[k]

        aud_metrics = (result_payload or {}).get("audit") or {}
        audit_doc = {
            "operation_id": operation_id,
            "status": status,
            "message": message,
            "created_at": started_at or completed_at,
            "started_at": started_at,
            "completed_at": completed_at,
            "updated_at": completed_at,
            "engineer": {
                "id": str(current_user.id),
                "display_name": str(getattr(current_user, "display_name", "") or ""),
                "email": str(getattr(current_user, "email", "") or ""),
                "role": str(getattr(current_user, "role", "") or ""),
            },
            "request": {
                "model_id": model_id,
                "part_id": part_id,
                "part_name": str(params.get("part_name") or part_id),
                "candidate_engine": ENGINE_ID,
                "engine_version": ENGINE_VERSION,
                "include_half_section": bool(params.get("include_section", False)),
                "material_process": str(params.get("material_process") or "UNSPECIFIED"),
                "render_theme": str(params.get("render_theme") or "dark"),
                "enabled_views": list(params.get("enabled_views") or []),
                "customer_id": params.get("customer_id"),
                "reference_drawing_file": ref_file,
                "reference_drawing": ref_drawing_obj,
                "request_hash": req_hash,
                "feature_records": feature_records,
            },
            "execution": {
                "worker_elapsed_seconds": round(float(elapsed_seconds), 2),
                "rendered_views": list((result_payload or {}).get("rendered_views") or []),
                "paper_scale_label": str((result_payload or {}).get("paper_scale_label") or ""),
                "gates_passed_count": aud_metrics.get("gates_passed_count"),
                "gates_total": aud_metrics.get("gates_total"),
                "dimension_count": aud_metrics.get("dimension_count") or len(feature_records),
                "output_files": files_out,
                "diagnostic_files": {
                    "replay_snapshot": str(replay_gz_path),
                },
            },
            "reproduction": {
                "model": model_fp,
                "runtime": runtime_fp,
                "source_operation_id": source_operation_id,
            },
            "failure": failure,
            "events": [
                {"at": started_at or completed_at, "event": "V3_RENDER_STARTED", "message": f"啟動 {ENGINE_DISPLAY_NAME} 隔離出圖"},
                {"at": completed_at, "event": "V3_RENDER_FINISHED" if status == "completed" else "V3_RENDER_FAILED", "message": message},
            ],
        }
        audit_path.write_text(json.dumps(audit_doc, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        return audit_path
    except Exception:
        return None


def get_v3_service() -> V3EngineService:
    with _service_lock:
        if _v3_service is None:
            fallback_runs = REPO_ROOT / "auto_2d_drawing" / "output" / "_v3_aag_runs"
            fallback_runs.mkdir(parents=True, exist_ok=True)
            personal_db_env = os.environ.get("CAD_V3_PERSONAL_DB", "").strip()
            personal_db = Path(personal_db_env) if personal_db_env else DEFAULT_PERSONAL_DB
            hist_db_env = os.environ.get("CAD_V3_HISTORICAL_DB", "").strip()
            hist_db = Path(hist_db_env) if hist_db_env else DEFAULT_V3_HIST_DB
            svc = V3EngineService(
                fallback_runs,
                personal_db_path=personal_db,
                historical_db_path=hist_db,
            )
            globals()["_v3_service"] = svc
        return _v3_service


def get_v3_active_jobs_snapshot() -> List[Dict[str, Any]]:
    """Exposed to `/api/system/status` and `/api/admin/runtime` for unified observability."""
    with _v3_jobs_lock:
        return [dict(v) for v in _v3_active_jobs.values()]


def _require_bridge() -> V3RuntimeBridge:
    if _bridge is None:
        raise HTTPException(status_code=503, detail="V3 runtime bridge is not initialized")
    return _bridge


def _safe_segment(value: str, label: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise HTTPException(status_code=400, detail=f"Invalid {label}")
    return cleaned


def _resolve_model_step(current_user: CurrentUser, model_id: str, part_id: str) -> Path:
    bridge = _require_bridge()
    _safe_segment(model_id, "model_id")
    _safe_segment(part_id, "part_id")
    bridge.assert_model_access_fn(current_user, model_id)
    stp_path = bridge.resolve_step_fn(model_id, part_id)
    if not stp_path or not stp_path.is_file():
        raise HTTPException(status_code=404, detail=f"STEP file not found for {model_id}/{part_id}")
    return stp_path


def _run_with_capacity_slot(
    *,
    kind: str,  # "analysis" | "annotation"
    current_user: CurrentUser,
    model_id: str,
    part_id: str,
    fn: Callable[[], Any],
    operation: str = "",
    engine: str = ENGINE_ID,
    fast_cached: bool = False,
    allow_unbridged: bool = False,
) -> Any:
    bridge = _bridge
    if bridge is None:
        if not allow_unbridged:
            bridge = _require_bridge()
    else:
        bridge.reject_heavy_fn()

    if fast_cached:
        return fn()

    op_name = str(operation or kind)
    job_id = f"v3-{kind[:4]}-{uuid.uuid4().hex[:8]}"
    owner_id = str(getattr(current_user, "id", "") or "")
    owner_name = str(getattr(current_user, "display_name", "") or owner_id)

    with _v3_jobs_lock:
        _v3_active_jobs[job_id] = {
            "job_id": job_id,
            "kind": kind,
            "engine": engine,
            "operation": op_name,
            "message": _OPERATION_LABELS.get(op_name, op_name),
            "status": "queued" if bridge is not None else "processing",
            "owner_user_id": owner_id,
            "owner_name": owner_name,
            "model_id": model_id,
            "part_id": part_id,
            "created_at": _utc_iso(),
        }

    limiter = None
    acquired = False
    try:
        if bridge is not None:
            limiter = bridge.analysis_slots if kind == "analysis" else bridge.annotation_slots
            cap_fn = bridge.analysis_capacity_fn if kind == "analysis" else bridge.annotation_capacity_fn
            limiter.acquire(cap_fn, blocking=True)
            acquired = True
        with _v3_jobs_lock:
            if job_id in _v3_active_jobs:
                _v3_active_jobs[job_id]["status"] = "processing"
                _v3_active_jobs[job_id]["started_at"] = _utc_iso()
        return fn()
    finally:
        if acquired and limiter is not None:
            limiter.release()
        with _v3_jobs_lock:
            _v3_active_jobs.pop(job_id, None)


def _file_url_from_output(bridge: V3RuntimeBridge, file_path: Path) -> str:
    rel = file_path.resolve().relative_to(bridge.output_root.resolve()).as_posix()
    return f"/api/files/{rel}"


# ---------------------------------------------------------------------------
# Engine Catalog & System Stats (Role-Aware: Archive Engines Admin-Only)
# ---------------------------------------------------------------------------


@router.get("/engines")
def list_available_engines(current_user: CurrentUser = Depends(require_user)):
    """Return available drawing engines. Regular users only see V3 AAG; admins also see Archived V1/V2."""
    engines: List[Dict[str, Any]] = [
        {
            "id": ENGINE_ID,
            "name": ENGINE_DISPLAY_NAME,
            "version": ENGINE_VERSION,
            "status": "ACTIVE",
            "archived": False,
            "is_default": True,
            "admin_only": False,
            "description": "B-Rep AAG 幾何拓樸引擎（V5.5 連續自動比例・ISO 128-20 線寬・參考圖對齊）· 公司歷史圖庫 · 個人／客戶持續學習公差推薦",
        }
    ]
    if getattr(current_user, "is_admin", False):
        engines.extend(
            [
                {
                    "id": "experimental_v026",
                    "name": "V2 實驗標註引擎 [Archive]",
                    "version": "2.6-archive",
                    "status": "ARCHIVED",
                    "archived": True,
                    "is_default": False,
                    "admin_only": True,
                    "description": "已封存舊版實驗引擎（僅供管理員對照與回歸查核）",
                },
                {
                    "id": "legacy_smart",
                    "name": "V1 舊版智慧標註引擎 [Archive]",
                    "version": "1.0-archive",
                    "status": "ARCHIVED",
                    "archived": True,
                    "is_default": False,
                    "admin_only": True,
                    "description": "已封存第一代規則引擎（僅供管理員對照與歷史相容）",
                },
            ]
        )
    return {
        "default_engine": ENGINE_ID,
        "is_admin": bool(getattr(current_user, "is_admin", False)),
        "engines": engines,
    }


@router.get("/stats")
def get_v3_stats(current_user: CurrentUser = Depends(require_user)):
    svc = get_v3_service()
    hist_stats = svc.tolerance.get_historical_db_stats()
    personal_cases = svc.store.list_personal_cases(profile_id=current_user.id)
    customers = svc.store.list_customers(profile_id=current_user.id)
    demo_rules = svc.store.list_demonstration_rules(profile_id=current_user.id)
    return {
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "subprocess_isolation_enabled": is_subprocess_isolation_enabled(),
        "historical_db": hist_stats,
        "personal_learning": {
            "profile_id": current_user.id,
            "display_name": current_user.display_name,
            "personal_cases_count": len(personal_cases),
            "customers_count": len(customers),
            "demonstration_rules_count": len(demo_rules),
        },
    }


# ---------------------------------------------------------------------------
# Per-Engineer Profile, Customers, Personal Cases & Demonstration Rules
# ---------------------------------------------------------------------------


@router.get("/profile")
def get_engineer_profile(current_user: CurrentUser = Depends(require_user)):
    svc = get_v3_service()
    return svc.store.get_profile(current_user.id)


@router.put("/profile")
def update_engineer_profile(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    svc = get_v3_service()
    res = svc.store.update_profile(
        current_user.id,
        display_name=body.get("display_name") or current_user.display_name,
        tolerance_display_format=body.get("tolerance_display_format"),
        default_material_process=body.get("default_material_process"),
        default_customer_id=body.get("default_customer_id"),
        reference_source_mode=body.get("reference_source_mode"),
        default_render_theme=body.get("default_render_theme"),
        auto_load_render_history=body.get("auto_load_render_history"),
    )
    svc.invalidate_analysis_cache(profile_id=current_user.id)
    return res


@router.get("/reference/snapshots")
def list_reference_snapshots(
    target_db: Optional[str] = Query(None),
    customer_id: Optional[str] = Query(None),
    include_company: bool = Query(False),
    current_user: CurrentUser = Depends(require_user),
):
    svc = get_v3_service()
    tdb = str(target_db or "").strip().lower() or None
    if tdb == "company" and not getattr(current_user, "is_admin", False):
        # Engineers can view active company-promoted snapshots read-only, or filter their own
        pass
    snaps = svc.store.list_active_snapshots(
        profile_id=current_user.id,
        target_db=tdb,
        customer_id=customer_id,
        include_company=bool(include_company),
    )
    return {"snapshots": snaps, "count": len(snaps)}


@router.post("/reference/save")
def save_to_reference_db(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    model_id = str(body.get("model_id") or "")
    part_id = str(body.get("part_id") or "")
    target_db = str(body.get("target_db") or "personal").strip().lower()
    if target_db not in ("personal", "customer", "company"):
        raise HTTPException(status_code=400, detail="target_db must be personal, customer, or company")
    if target_db == "company" and not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=403, detail="僅系統管理員可直接儲存納入全公司參考資料庫")

    customer_id = str(body.get("customer_id") or "").strip() or None
    if target_db == "customer" and not customer_id:
        customer_name = str(body.get("customer_name") or "").strip()
        if customer_name:
            created = get_v3_service().store.create_customer(name=customer_name, profile_id=current_user.id)
            customer_id = created["customer_id"]
        else:
            raise HTTPException(status_code=400, detail="選擇客戶專屬資料庫時，請指定或建立客戶名稱")

    svc = get_v3_service()
    history_id = str(body.get("history_id") or "").strip()
    selections = list(body.get("selections") or [])
    part_name = str(body.get("part_name") or part_id)
    material_process = str(body.get("material_process") or "UNSPECIFIED")
    render_id = str(body.get("render_id") or "")
    enabled_views = body.get("enabled_views")
    include_section = body.get("include_section")
    drawing_notes = body.get("drawing_notes")
    surface_zones = body.get("surface_zones")
    general_tolerance_table = body.get("general_tolerance_table")
    view_alignment_plan = body.get("view_alignment_plan")
    thermal_zone_override = body.get("thermal_zone_override")
    reference_drawing_file = body.get("reference_drawing_file")

    # Allow promoting directly from an existing render history entry (also fills missing layout/notes metadata!)
    if history_id:
        h_item = svc.store.get_render_history_item(history_id, current_user.id)
        if not h_item and (not selections or not model_id or not part_id):
            raise HTTPException(status_code=404, detail="找不到指定的歷史出圖紀錄")
        if h_item:
            model_id = model_id or str(h_item.get("model_id") or "")
            part_id = part_id or str(h_item.get("part_id") or "")
            part_name = str(body.get("part_name") or h_item.get("part_name") or part_id)
            render_id = render_id or str(h_item.get("render_id") or "")
            req_p = h_item.get("request_payload") or {}
            if not selections:
                selections = list(req_p.get("selections") or [])
            if material_process == "UNSPECIFIED" and req_p.get("material_process"):
                material_process = str(req_p.get("material_process"))
            if enabled_views is None and isinstance(req_p.get("enabled_views"), list):
                enabled_views = list(req_p.get("enabled_views") or [])
            if include_section is None and req_p.get("include_section") is not None:
                include_section = bool(req_p.get("include_section"))
            if drawing_notes is None and isinstance(req_p.get("drawing_notes"), list):
                drawing_notes = list(req_p.get("drawing_notes") or [])
            if surface_zones is None and isinstance(req_p.get("surface_zone_overrides"), list):
                surface_zones = list(req_p.get("surface_zone_overrides") or [])
            if general_tolerance_table is None and isinstance(req_p.get("general_tolerance_table"), list):
                general_tolerance_table = list(req_p.get("general_tolerance_table") or [])
            if view_alignment_plan is None and isinstance(req_p.get("view_alignment_plan"), dict):
                view_alignment_plan = dict(req_p.get("view_alignment_plan") or {})
            if thermal_zone_override is None and isinstance(req_p.get("thermal_zone_override"), dict):
                thermal_zone_override = dict(req_p.get("thermal_zone_override") or {})
            if reference_drawing_file is None and req_p.get("reference_drawing_file"):
                reference_drawing_file = str(req_p.get("reference_drawing_file"))

    if not selections:
        raise HTTPException(status_code=400, detail="selections 不可為空，請先選擇標註特徵或指定歷史出圖")

    stp_path = _resolve_model_step(current_user, model_id, part_id)
    saved = svc.save_drawing_to_reference_db(
        stp_path,
        selections,
        part_name=part_name,
        model_id=model_id,
        part_id=part_id,
        profile_id=current_user.id,
        target_db=target_db,
        customer_id=customer_id,
        material_process=material_process,
        render_id=render_id,
        enabled_views=enabled_views if isinstance(enabled_views, list) else None,
        include_section=include_section if isinstance(include_section, bool) else None,
        drawing_notes=drawing_notes if isinstance(drawing_notes, list) else None,
        surface_zones=surface_zones if isinstance(surface_zones, list) else None,
        general_tolerance_table=general_tolerance_table if isinstance(general_tolerance_table, list) else None,
        view_alignment_plan=view_alignment_plan if isinstance(view_alignment_plan, dict) else None,
        thermal_zone_override=thermal_zone_override if isinstance(thermal_zone_override, dict) else None,
        reference_drawing_file=str(reference_drawing_file).strip() if reference_drawing_file else None,
    )
    if history_id:
        svc.store.mark_render_history_saved(
            history_id,
            current_user.id,
            target_db=target_db,
            snapshot_id=saved["snapshot_id"],
        )
    profile = svc.store.get_profile(current_user.id)
    return {
        "status": "saved",
        **saved,
        "reference_source_mode": profile.get("reference_source_mode", "COMPANY_ONLY"),
    }


@router.delete("/reference/snapshots/{snapshot_id}")
def delete_reference_snapshot(
    snapshot_id: str,
    current_user: CurrentUser = Depends(require_user),
):
    svc = get_v3_service()
    ok = svc.store.delete_snapshot(
        snapshot_id,
        current_user.id,
        is_admin=bool(getattr(current_user, "is_admin", False)),
    )
    if not ok:
        raise HTTPException(status_code=404, detail="找不到參考快照或權限不足")
    svc.invalidate_analysis_cache(profile_id=None if getattr(current_user, "is_admin", False) else current_user.id)
    return {"status": "deleted", "snapshot_id": snapshot_id}


@router.post("/reference/reset-habits")
def reset_personal_habits_endpoint(current_user: CurrentUser = Depends(require_user)):
    svc = get_v3_service()
    svc.store.reset_personal_habits(current_user.id)
    svc.invalidate_analysis_cache(profile_id=current_user.id)
    return {"status": "reset"}


@router.get("/customers")
def list_engineer_customers(current_user: CurrentUser = Depends(require_user)):
    svc = get_v3_service()
    return {"customers": svc.store.list_customers(profile_id=current_user.id)}


@router.post("/customers")
def create_engineer_customer(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Customer name is required")
    svc = get_v3_service()
    res = svc.store.create_customer(
        name=name,
        profile_id=current_user.id,
        notes=str(body.get("notes") or ""),
    )
    svc.invalidate_analysis_cache(profile_id=current_user.id)
    return res


@router.delete("/customers/{customer_id}")
def delete_engineer_customer(
    customer_id: str,
    delete_snapshots: bool = Query(False),
    current_user: CurrentUser = Depends(require_user),
):
    svc = get_v3_service()
    res = svc.store.delete_customer(
        customer_id=customer_id,
        profile_id=current_user.id,
        delete_snapshots=bool(delete_snapshots),
    )
    if res.get("deleted_customer", 0) == 0:
        raise HTTPException(status_code=404, detail="找不到此客戶分組")
    svc.invalidate_analysis_cache(profile_id=current_user.id)
    return {"status": "ok", **res}


@router.get("/personal-cases")
def list_personal_cases(
    customer_id: Optional[str] = Query(None),
    current_user: CurrentUser = Depends(require_user),
):
    svc = get_v3_service()
    return {
        "cases": svc.store.list_personal_cases(
            profile_id=current_user.id,
            customer_id=customer_id,
        )
    }


@router.delete("/personal-cases/{case_id}")
def delete_personal_case(
    case_id: str,
    current_user: CurrentUser = Depends(require_user),
):
    svc = get_v3_service()
    deleted = svc.store.delete_personal_case(case_id=case_id, profile_id=current_user.id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Personal case not found")
    svc.invalidate_analysis_cache(profile_id=current_user.id)
    return {"status": "deleted", "case_id": case_id}


@router.get("/demonstration-rules")
def list_demo_rules(
    customer_id: Optional[str] = Query(None),
    current_user: CurrentUser = Depends(require_user),
):
    svc = get_v3_service()
    return {
        "rules": svc.store.list_demonstration_rules(
            profile_id=current_user.id,
            customer_id=customer_id,
        )
    }


@router.post("/demonstration-rules")
def save_demo_rule(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    model_id = str(body.get("model_id") or "")
    part_id = str(body.get("part_id") or "")
    face_ids = list(body.get("face_ids") or [])
    if len(face_ids) < 1:
        raise HTTPException(status_code=400, detail="face_ids is required")
    stp_path = _resolve_model_step(current_user, model_id, part_id)
    svc = get_v3_service()
    rule = svc.save_demonstration_rule_from_faces(
        stp_path,
        face_ids,
        profile_id=current_user.id,
        customer_id=body.get("customer_id"),
        rule_name=str(body.get("rule_name") or ""),
        measurement_role=str(body.get("measurement_role") or ""),
        tolerance_config=body.get("tolerance_config"),
    )
    svc.invalidate_analysis_cache(profile_id=current_user.id)
    return {"status": "saved", "rule": rule}


# ---------------------------------------------------------------------------
# Core V3 AAG Workflow Endpoints (Queue-Governed Heavy Ops + Fast Queries)
# ---------------------------------------------------------------------------


_ASSEMBLY_HINT_KEYWORDS = ("組合", "組件", "總成", "ASSY", "ASM", "ASSEMBLY")


def _compute_assembly_hint(
    result: Dict[str, Any],
    part_id: str,
    svc: V3EngineService,
) -> Optional[Dict[str, Any]]:
    """Detect when a single child part matches a historical assembly drawing whose envelope
    height exceeds the child part's height with matching outer diameter, recommending a
    switch to full-assembly mode (part_id='_full_assembly' or '__full_assembly__').
    """
    if is_full_assembly_part_id(part_id):
        return None
    similar = result.get("similar_drawings") or []
    top_comp = next(
        (m for m in similar if m.get("source_type") == "COMPANY_HISTORICAL"),
        None,
    )
    if not top_comp:
        return None
    top_sim = float(top_comp.get("similarity") or 0.0)
    if top_sim < 0.45:
        return None

    ref_drawing = str(top_comp.get("drawing_file") or top_comp.get("part_name") or "").strip()
    if not ref_drawing:
        return None
    title_raw = str(top_comp.get("title_raw") or "")
    combined_label = f"{title_raw} {ref_drawing}".upper()
    is_assembly_label = any(kw in combined_label for kw in _ASSEMBLY_HINT_KEYWORDS)

    # Measure child part height & outer diameter from AAG geometry
    aag_size = (result.get("aag_summary") or {}).get("size") or []
    if len(aag_size) != 3:
        return None
    sz = [float(v) for v in aag_size]
    cls = result.get("classification") or {}
    p_ax = cls.get("primary_axis")
    if cls.get("is_rotationally_symmetric") and p_ax and len(p_ax) == 3:
        ax_idx = max(range(3), key=lambda k: abs(float(p_ax[k])))
        part_height_mm = sz[ax_idx]
        part_od_mm = max(sz[k] for k in range(3) if k != ax_idx)
    else:
        s_sorted = sorted(sz)
        part_height_mm = s_sorted[0]
        part_od_mm = s_sorted[2]

    # Query reference drawing's extracted dimensions (including general-tolerance dims)
    ref_cases: List[Dict[str, Any]] = []
    hstore = svc.tolerance._get_v3_hist_store()
    if hstore is not None:
        try:
            _meta, ref_cases = hstore.get_drawing_cases(
                ref_drawing, only_eligible=False, include_general_tol=True, include_reference=False
            )
        except Exception:
            ref_cases = []
    if not ref_cases:
        ref_cases = [
            {
                "feature_role": str(s.get("measurement_role") or ""),
                "nominal_value": float(s.get("nominal_value") or 0.0),
                "dimension_category": "DIAMETER" if "diam" in str(s.get("measurement_role") or "").lower() else "LINEAR",
            }
            for s in (top_comp.get("selections") or [])
        ]

    ref_od_mm = 0.0
    ref_height_mm = 0.0
    for c in ref_cases:
        nom = float(c.get("nominal_value") or 0.0)
        if nom <= 0.0:
            continue
        role = str(c.get("feature_role") or "").lower()
        cat = str(c.get("dimension_category") or "").upper()
        if cat == "DIAMETER" or role in ("outer_diameter", "boss_od", "shaft_od"):
            if nom > ref_od_mm:
                ref_od_mm = nom
        if role in ("overall_height", "step_height") or (
            cat == "LINEAR" and role in ("overall_height", "overall_depth")
        ):
            if role == "overall_height" and nom > ref_height_mm:
                ref_height_mm = nom
    if ref_height_mm <= 0.0:
        for c in ref_cases:
            nom = float(c.get("nominal_value") or 0.0)
            role = str(c.get("feature_role") or "").lower()
            if role in ("step_height", "overall_length") and (ref_od_mm <= 0.0 or nom < 0.85 * ref_od_mm):
                if nom > ref_height_mm:
                    ref_height_mm = nom

    diam_matches = (
        ref_od_mm > 0.0
        and part_od_mm > 0.0
        and abs(ref_od_mm - part_od_mm) / max(ref_od_mm, part_od_mm, 1.0) <= 0.08
    )
    height_exceeds_115 = (
        ref_height_mm > 0.0
        and part_height_mm > 0.0
        and ref_height_mm > 1.15 * part_height_mm
    )

    if height_exceeds_115 and diam_matches:
        return {
            "recommended": True,
            "should_suggest_full_assembly": True,
            "similarity": round(top_sim, 4),
            "is_assembly_drawing": bool(is_assembly_label),
            "title_raw": title_raw or None,
            "reason": (
                f"最相似原圖 {ref_drawing} 外徑相符（約 {ref_od_mm:.1f} mm），"
                f"但原圖軸向總高 {ref_height_mm:.2f} mm 大於目前單一零件高度 {part_height_mm:.2f} mm"
                f"（{ref_height_mm / max(part_height_mm, 1e-6):.2f}x），建議切換至完整組合件模式。"
            ),
            "ref_drawing": ref_drawing,
            "ref_height_mm": round(ref_height_mm, 2),
            "part_height_mm": round(part_height_mm, 2),
        }

    if is_assembly_label and part_height_mm > 0.0 and (
        (ref_height_mm > 1.05 * part_height_mm) or diam_matches or top_sim >= 0.65
    ):
        return {
            "recommended": True,
            "should_suggest_full_assembly": True,
            "similarity": round(top_sim, 4),
            "is_assembly_drawing": True,
            "title_raw": title_raw or None,
            "reason": (
                f"最相似原圖 {ref_drawing}"
                + (f"（{title_raw}）" if title_raw else "")
                + "為組合件圖面，目前僅選取單一子零件，建議切換至完整組合件模式以匹配完整尺寸。"
            ),
            "ref_drawing": ref_drawing,
            "ref_height_mm": round(ref_height_mm if ref_height_mm > 0.0 else part_height_mm, 2),
            "part_height_mm": round(part_height_mm, 2),
        }

    return None


def _v3_analysis_queue_position(job_id: str) -> tuple[int, int]:
    with _v3_jobs_lock:
        queued = sorted(
            [
                (jid, item)
                for jid, item in _v3_analysis_jobs.items()
                if item.get("status") == "queued"
            ],
            key=lambda kv: (kv[1].get("created_at") or "", kv[0]),
        )
        pos = next((idx for idx, (jid, _) in enumerate(queued, start=1) if jid == job_id), 0)
        return pos, len(queued)


def _v3_analysis_job_payload(job_id: str, job: Dict[str, Any]) -> Dict[str, Any]:
    pos, qlen = _v3_analysis_queue_position(job_id)
    cap = int(_bridge.analysis_capacity_fn()) if _bridge is not None else 1
    out: Dict[str, Any] = {
        "job_id": job_id,
        "kind": "analysis",
        "operation": job.get("operation") or "v3_analyse",
        "status": job.get("status"),
        "stage": job.get("stage") or job.get("status"),
        "progress": float(job.get("progress") or 0.0),
        "message": job.get("message") or "",
        "error": job.get("error"),
        "model_id": job.get("model_id"),
        "part_id": job.get("part_id"),
        "part_name": job.get("part_name"),
        "engine": ENGINE_ID,
        "queue_position": pos,
        "queue_length": qlen,
        "worker_limit": cap,
        "cache_hit": bool(job.get("cache_hit", False)),
        "watchdog_released": bool(job.get("watchdog_released", False)),
        "cancelled": bool(job.get("cancelled", False)),
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "completed_at": job.get("completed_at"),
    }
    if job.get("status") == "completed" and job.get("result") is not None:
        out["result"] = job["result"]
    return out


def _active_v3_analysis_job_for_user(user_id: str) -> Optional[tuple[str, Dict[str, Any]]]:
    with _v3_jobs_lock:
        for jid, item in _v3_analysis_jobs.items():
            if item.get("owner_user_id") == user_id and item.get("status") in _V3_ACTIVE_RENDER_STATUSES:
                return jid, item
    return None


def _prune_terminal_v3_analysis_jobs() -> None:
    with _v3_jobs_lock:
        if len(_v3_analysis_jobs) <= _V3_RENDER_JOB_RETENTION:
            return
        terminals = sorted(
            [
                (jid, item.get("completed_at") or item.get("created_at") or "")
                for jid, item in _v3_analysis_jobs.items()
                if item.get("status") not in _V3_ACTIVE_RENDER_STATUSES
            ],
            key=lambda kv: kv[1],
        )
        drop = len(_v3_analysis_jobs) - _V3_RENDER_JOB_RETENTION
        for jid, _ in terminals[:max(0, drop)]:
            _v3_analysis_jobs.pop(jid, None)


def _run_async_v3_analysis_job(
    job_id: str,
    bridge: V3RuntimeBridge,
    operation: str,
    work_fn: Callable[[], Dict[str, Any]],
) -> None:
    acquired = False
    cancel_ev = _get_cancel_event(job_id)
    try:
        _acquire_slot_cancellable(bridge.analysis_slots, bridge.analysis_capacity_fn, cancel_ev, job_id)
        acquired = True
        now = _utc_iso()
        running_msg = (
            "已取得算力，正在比對公司歷史圖庫並映射特徵規則..."
            if operation == "v3_apply_company_drawing"
            else "已取得算力，正在執行 3D B-Rep AAG 幾何特徵分析..."
        )
        with _v3_jobs_lock:
            if job_id in _v3_analysis_jobs:
                _v3_analysis_jobs[job_id].update(
                    status="processing",
                    stage="processing",
                    progress=0.45,
                    message=running_msg,
                    started_at=now,
                )
            if job_id in _v3_active_jobs:
                _v3_active_jobs[job_id].update(status="processing", started_at=now)

        payload = work_fn()
        if cancel_ev.is_set():
            raise IsolatedWorkerCancelledError(_get_cancel_reason(job_id) or "背景分析任務已取消並釋放資源。")
        done_at = _utc_iso()
        done_msg = (
            "歷史參考圖規則套用完成"
            if operation == "v3_apply_company_drawing"
            else "3D 幾何特徵分析完成"
        )
        with _v3_jobs_lock:
            if job_id in _v3_analysis_jobs:
                _v3_analysis_jobs[job_id].update(
                    status="completed",
                    stage="completed",
                    progress=1.0,
                    message=done_msg,
                    result=payload,
                    completed_at=done_at,
                )
    except IsolatedWorkerCancelledError as exc:
        done_at = _utc_iso()
        reason = _get_cancel_reason(job_id) or str(exc)
        with _v3_jobs_lock:
            if job_id in _v3_analysis_jobs:
                cur_stage = _v3_analysis_jobs[job_id].get("stage")
                _v3_analysis_jobs[job_id].update(
                    status="error",
                    stage="timeout" if cur_stage == "timeout" else "cancelled",
                    progress=1.0,
                    error=reason,
                    message=reason,
                    cancelled=True,
                    completed_at=done_at,
                )
    except Exception as exc:
        done_at = _utc_iso()
        with _v3_jobs_lock:
            if job_id in _v3_analysis_jobs:
                _v3_analysis_jobs[job_id].update(
                    status="error",
                    stage="error",
                    progress=1.0,
                    error=str(exc),
                    message=f"分析處理失敗：{exc}",
                    completed_at=done_at,
                )
    finally:
        if acquired:
            bridge.analysis_slots.release()
        with _v3_jobs_lock:
            _v3_active_jobs.pop(job_id, None)
            _v3_job_cancels.pop(job_id, None)
        _prune_terminal_v3_analysis_jobs()


def _run_v3_isolated_or_direct(
    svc: V3EngineService,
    action: str,
    payload: Dict[str, Any],
    fallback_fn: Callable[[], Dict[str, Any]],
    *,
    job_id: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    if not is_subprocess_isolation_enabled():
        return fallback_fn()
    return run_isolated_v3_job(
        action,
        payload,
        runs_dir=svc.runs_dir,
        personal_db_path=svc.personal_db_path,
        historical_db_path=svc.historical_db_path,
        job_id=job_id,
        cancel_event=cancel_event,
    )


def _sanitize_analysis_for_role(result: Dict[str, Any], is_admin: bool) -> Dict[str, Any]:
    """Strip personal drafter names (`drawn_by`) from non-admin API responses."""
    if is_admin or not isinstance(result, dict):
        return result
    cleaned = dict(result)
    sim = result.get("similar_drawings")
    if isinstance(sim, list):
        cleaned["similar_drawings"] = [
            {k: v for k, v in item.items() if k != "drawn_by"} if isinstance(item, dict) else item
            for item in sim
        ]
    return cleaned


@router.post("/analyse/jobs")
def submit_v3_analyse_job(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    """Non-blocking FIFO queued 3D B-Rep AAG analysis with instant cache bypass & per-account lock."""
    bridge = _require_bridge()
    bridge.reject_heavy_fn()
    model_id = str(body.get("model_id") or "")
    part_id = str(body.get("part_id") or "")
    customer_id = body.get("customer_id") or None
    ref_source_mode = str(body.get("reference_source_mode") or "").strip().upper() or None
    force_refresh = bool(body.get("force_refresh", False))
    stp_path = _resolve_model_step(current_user, model_id, part_id)
    svc = get_v3_service()

    def _build_payload(*, use_isolation: bool = False, job_id_ref: Optional[str] = None) -> Dict[str, Any]:
        if use_isolation:
            result = _run_v3_isolated_or_direct(
                svc,
                "v3_prod_analyse",
                {
                    "stp_path": str(stp_path),
                    "profile_id": str(current_user.id),
                    "customer_id": customer_id,
                    "reference_source_mode": ref_source_mode,
                    "force_refresh": force_refresh,
                },
                lambda: svc.load_and_analyse(
                    stp_path,
                    profile_id=current_user.id,
                    customer_id=customer_id,
                    reference_source_mode=ref_source_mode,
                    force_refresh=force_refresh,
                ),
                job_id=job_id_ref,
                cancel_event=_get_cancel_event(job_id_ref) if job_id_ref else None,
            )
        else:
            result = svc.load_and_analyse(
                stp_path,
                profile_id=current_user.id,
                customer_id=customer_id,
                reference_source_mode=ref_source_mode,
                force_refresh=force_refresh,
            )
        assembly_hint = _compute_assembly_hint(result, part_id, svc)
        safe_result = _sanitize_analysis_for_role(result, bool(getattr(current_user, "is_admin", False)))
        profile = svc.store.get_profile(current_user.id)
        return {
            "engine_id": ENGINE_ID,
            "model_id": model_id,
            "part_id": part_id,
            **safe_result,
            "profile_preferences": {
                "reference_source_mode": profile.get("reference_source_mode", "COMPANY_ONLY"),
                "default_render_theme": profile.get("default_render_theme", "dark"),
                "auto_load_render_history": bool(profile.get("auto_load_render_history", True)),
            },
            "assembly_hint": assembly_hint,
        }

    # Instant cache hit (RAM payload OR persistent disk 3D geometry cache) -> zero queue wait, zero slot consumed!
    if (not force_refresh) and svc.is_analysis_cached(
        stp_path,
        profile_id=current_user.id,
        customer_id=customer_id,
        reference_source_mode=ref_source_mode,
    ):
        payload = _build_payload()
        return {
            "job_id": f"acache-{uuid.uuid4().hex[:8]}",
            "kind": "analysis",
            "operation": "v3_analyse",
            "status": "completed",
            "stage": "completed",
            "progress": 1.0,
            "message": "命中 3D 幾何分析快取（零等待）",
            "model_id": model_id,
            "part_id": part_id,
            "queue_position": 0,
            "queue_length": 0,
            "worker_limit": int(bridge.analysis_capacity_fn()),
            "cache_hit": True,
            "result": payload,
        }

    job_id = f"v3a-{uuid.uuid4().hex[:10]}"
    now = _utc_iso()
    owner_id = str(current_user.id)
    owner_name = str(getattr(current_user, "display_name", "") or owner_id)
    with _v3_jobs_lock:
        existing = _active_v3_analysis_job_for_user(owner_id)
        if existing is not None:
            ex_id, ex_job = existing
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "ACTIVE_ANALYSIS_EXISTS",
                    "message": "此帳號目前已有 1 筆 3D 分析或圖庫比對正在排隊／執行中，請稍候完成",
                    "job": _v3_analysis_job_payload(ex_id, ex_job),
                },
            )
        job_rec: Dict[str, Any] = {
            "job_id": job_id,
            "operation": "v3_analyse",
            "status": "queued",
            "stage": "queued",
            "progress": 0.08,
            "message": "已加入 3D 幾何特徵分析排隊佇列，等待算力...",
            "error": None,
            "owner_user_id": owner_id,
            "owner_name": owner_name,
            "model_id": model_id,
            "part_id": part_id,
            "part_name": str(body.get("part_name") or part_id),
            "cache_hit": False,
            "result": None,
            "created_at": now,
            "started_at": None,
            "completed_at": None,
        }
        _v3_analysis_jobs[job_id] = job_rec
        _v3_active_jobs[job_id] = {
            "job_id": job_id,
            "kind": "analysis",
            "engine": ENGINE_ID,
            "operation": "v3_analyse",
            "message": _OPERATION_LABELS.get("v3_analyse", "v3_analyse"),
            "status": "queued",
            "owner_user_id": owner_id,
            "owner_name": owner_name,
            "model_id": model_id,
            "part_id": part_id,
            "created_at": now,
        }
        snap_payload = _v3_analysis_job_payload(job_id, job_rec)

    _v3_analysis_executor.submit(
        _run_async_v3_analysis_job,
        job_id,
        bridge,
        "v3_analyse",
        lambda: _build_payload(use_isolation=True, job_id_ref=job_id),
    )
    return snap_payload


@router.post("/apply-company-drawing/jobs")
def submit_v3_apply_company_job(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    """Non-blocking FIFO queued historical company drawing rule matching & mapping."""
    bridge = _require_bridge()
    bridge.reject_heavy_fn()
    model_id = str(body.get("model_id") or "")
    part_id = str(body.get("part_id") or "")
    drawing_ref = str(body.get("drawing_ref") or "").strip()
    if not drawing_ref:
        raise HTTPException(status_code=400, detail="drawing_ref is required")
    force_refresh = bool(body.get("force_refresh", False))
    customer_id = body.get("customer_id") or None
    stp_path = _resolve_model_step(current_user, model_id, part_id)
    svc = get_v3_service()

    def _work(*, use_isolation: bool = False, job_id_ref: Optional[str] = None) -> Dict[str, Any]:
        if use_isolation:
            return _run_v3_isolated_or_direct(
                svc,
                "v3_prod_apply_company_drawing",
                {
                    "stp_path": str(stp_path),
                    "drawing_file": drawing_ref,
                    "profile_id": str(current_user.id),
                    "customer_id": customer_id,
                },
                lambda: svc.map_company_drawing_rules(
                    stp_path,
                    drawing_ref,
                    profile_id=current_user.id,
                    customer_id=customer_id,
                    force_refresh=force_refresh,
                ),
                job_id=job_id_ref,
                cancel_event=_get_cancel_event(job_id_ref) if job_id_ref else None,
            )
        return svc.map_company_drawing_rules(
            stp_path,
            drawing_ref,
            profile_id=current_user.id,
            customer_id=customer_id,
            force_refresh=force_refresh,
        )

    # Instant cache hit (RAM or persistent disk alignment cache) -> zero queue wait, zero slot consumed!
    if (not force_refresh) and svc.is_company_apply_cached(
        stp_path,
        drawing_ref,
        profile_id=current_user.id,
        customer_id=customer_id,
    ):
        payload = _work()
        return {
            "job_id": f"mcache-{uuid.uuid4().hex[:8]}",
            "kind": "analysis",
            "operation": "v3_apply_company_drawing",
            "status": "completed",
            "stage": "completed",
            "progress": 1.0,
            "message": "命中歷史圖庫規則快取（零等待）",
            "model_id": model_id,
            "part_id": part_id,
            "part_name": drawing_ref,
            "queue_position": 0,
            "queue_length": 0,
            "worker_limit": int(bridge.analysis_capacity_fn()),
            "cache_hit": True,
            "result": payload,
        }

    job_id = f"v3m-{uuid.uuid4().hex[:10]}"
    now = _utc_iso()
    owner_id = str(current_user.id)
    owner_name = str(getattr(current_user, "display_name", "") or owner_id)
    with _v3_jobs_lock:
        existing = _active_v3_analysis_job_for_user(owner_id)
        if existing is not None:
            ex_id, ex_job = existing
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "ACTIVE_ANALYSIS_EXISTS",
                    "message": "此帳號目前已有 1 筆 3D 分析或圖庫比對正在排隊／執行中，請稍候完成",
                    "job": _v3_analysis_job_payload(ex_id, ex_job),
                },
            )
        job_rec: Dict[str, Any] = {
            "job_id": job_id,
            "operation": "v3_apply_company_drawing",
            "status": "queued",
            "stage": "queued",
            "progress": 0.1,
            "message": f"已加入歷史圖庫比對排隊佇列（{drawing_ref}），等待算力...",
            "error": None,
            "owner_user_id": owner_id,
            "owner_name": owner_name,
            "model_id": model_id,
            "part_id": part_id,
            "part_name": drawing_ref,
            "cache_hit": False,
            "result": None,
            "created_at": now,
            "started_at": None,
            "completed_at": None,
        }
        _v3_analysis_jobs[job_id] = job_rec
        _v3_active_jobs[job_id] = {
            "job_id": job_id,
            "kind": "analysis",
            "engine": ENGINE_ID,
            "operation": "v3_apply_company_drawing",
            "message": _OPERATION_LABELS.get("v3_apply_company_drawing", "v3_apply_company_drawing"),
            "status": "queued",
            "owner_user_id": owner_id,
            "owner_name": owner_name,
            "model_id": model_id,
            "part_id": part_id,
            "created_at": now,
        }
        snap_payload = _v3_analysis_job_payload(job_id, job_rec)

    _v3_analysis_executor.submit(
        _run_async_v3_analysis_job,
        job_id,
        bridge,
        "v3_apply_company_drawing",
        lambda: _work(use_isolation=True, job_id_ref=job_id),
    )
    return snap_payload


@router.get("/analysis/jobs/active")
async def get_active_v3_analysis_job(current_user: CurrentUser = Depends(require_user)):
    existing = _active_v3_analysis_job_for_user(str(current_user.id))
    if existing is None:
        return {"active": False, "job": None}
    ex_id, ex_job = existing
    return {"active": True, "job": _v3_analysis_job_payload(ex_id, ex_job)}


@router.get("/analysis/jobs/{job_id}")
async def get_v3_analysis_job_status(
    job_id: str,
    current_user: CurrentUser = Depends(require_user),
):
    with _v3_jobs_lock:
        job = _v3_analysis_jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="找不到此分析任務")
        if job.get("owner_user_id") != str(current_user.id) and not getattr(current_user, "is_admin", False):
            raise HTTPException(status_code=404, detail="找不到此分析任務")
        return _v3_analysis_job_payload(job_id, job)


@router.post("/analyse")
def analyse_part_v3(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    model_id = str(body.get("model_id") or "")
    part_id = str(body.get("part_id") or "")
    customer_id = body.get("customer_id") or None
    ref_source_mode = str(body.get("reference_source_mode") or "").strip().upper() or None
    force_refresh = bool(body.get("force_refresh", False))
    stp_path = _resolve_model_step(current_user, model_id, part_id)
    svc = get_v3_service()

    def _work():
        return svc.load_and_analyse(
            stp_path,
            profile_id=current_user.id,
            customer_id=customer_id,
            reference_source_mode=ref_source_mode,
            force_refresh=force_refresh,
        )

    fast_hit = (not force_refresh) and svc.is_analysis_cached(
        stp_path,
        profile_id=current_user.id,
        customer_id=customer_id,
        reference_source_mode=ref_source_mode,
    )
    result = _run_with_capacity_slot(
        kind="analysis",
        current_user=current_user,
        model_id=model_id,
        part_id=part_id,
        operation="v3_analyse",
        fast_cached=fast_hit,
        fn=_work,
    )
    assembly_hint = _compute_assembly_hint(result, part_id, svc)
    safe_result = _sanitize_analysis_for_role(result, bool(getattr(current_user, "is_admin", False)))
    profile = svc.store.get_profile(current_user.id)
    return {
        "engine_id": ENGINE_ID,
        "model_id": model_id,
        "part_id": part_id,
        **safe_result,
        "profile_preferences": {
            "reference_source_mode": profile.get("reference_source_mode", "COMPANY_ONLY"),
            "default_render_theme": profile.get("default_render_theme", "dark"),
            "auto_load_render_history": bool(profile.get("auto_load_render_history", True)),
        },
        "assembly_hint": assembly_hint,
    }


@router.get("/mesh/{model_id}/{part_id}")
def get_face_mesh_v3(
    model_id: str,
    part_id: str,
    refresh: bool = Query(False),
    current_user: CurrentUser = Depends(require_user),
):
    stp_path = _resolve_model_step(current_user, model_id, part_id)
    svc = get_v3_service()
    fast_hit = (not refresh) and svc.is_mesh_cached(stp_path)
    return _run_with_capacity_slot(
        kind="analysis",
        current_user=current_user,
        model_id=model_id,
        part_id=part_id,
        operation="v3_mesh",
        fast_cached=fast_hit,
        fn=lambda: svc.get_face_mesh(stp_path, force_refresh=refresh),
    )


@router.post("/measure-faces")
def measure_faces_v3(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    model_id = str(body.get("model_id") or "")
    part_id = str(body.get("part_id") or "")
    face_ids = list(body.get("face_ids") or [])
    if not face_ids:
        raise HTTPException(status_code=400, detail="face_ids must not be empty")
    stp_path = _resolve_model_step(current_user, model_id, part_id)
    svc = get_v3_service()
    return {"intents": svc.measure_picked_faces(stp_path, face_ids)}


@router.post("/recommend-tolerances")
def recommend_tolerances_v3(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    model_id = str(body.get("model_id") or "")
    part_id = str(body.get("part_id") or "")
    stp_path = _resolve_model_step(current_user, model_id, part_id)
    svc = get_v3_service()
    ref_dwg = body.get("reference_drawing_file")
    ref_source_mode = str(body.get("reference_source_mode") or "").strip().upper() or None

    def _work():
        return svc.recommend_tolerances(
            stp_path,
            extra_intents=body.get("extra_intents") or (),
            profile_id=current_user.id,
            customer_id=body.get("customer_id") or None,
            material_process=str(body.get("material_process") or "UNSPECIFIED"),
            fit_functions=body.get("fit_functions") or None,
            include_company_cases=bool(body.get("include_company_cases", True)),
            company_source=str(body.get("company_source") or "auto"),
            reference_drawing_file=str(ref_dwg).strip() if ref_dwg else None,
            reference_source_mode=ref_source_mode,
        )

    return _run_with_capacity_slot(
        kind="analysis",
        current_user=current_user,
        model_id=model_id,
        part_id=part_id,
        operation="v3_recommend_tolerances",
        allow_unbridged=True,
        fn=_work,
    )


@router.post("/apply-company-drawing")
def apply_company_drawing_v3(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    model_id = str(body.get("model_id") or "")
    part_id = str(body.get("part_id") or "")
    drawing_ref = str(body.get("drawing_ref") or "").strip()
    if not drawing_ref:
        raise HTTPException(status_code=400, detail="drawing_ref is required")
    stp_path = _resolve_model_step(current_user, model_id, part_id)
    svc = get_v3_service()

    def _work():
        return svc.map_company_drawing_rules(
            stp_path,
            drawing_ref,
            profile_id=current_user.id,
            customer_id=body.get("customer_id") or None,
        )

    fast_hit = svc.is_company_apply_cached(
        stp_path,
        drawing_ref,
        profile_id=current_user.id,
        customer_id=body.get("customer_id") or None,
    )
    try:
        return _run_with_capacity_slot(
            kind="analysis",
            current_user=current_user,
            model_id=model_id,
            part_id=part_id,
            operation="v3_apply_company_drawing",
            fast_cached=fast_hit,
            fn=_work,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _normalize_render_request(
    body: Dict[str, Any],
    current_user: CurrentUser,
) -> Dict[str, Any]:
    model_id = str(body.get("model_id") or "")
    part_id = str(body.get("part_id") or "")
    raw_selections = list(body.get("selections") or [])
    if not raw_selections:
        raise HTTPException(status_code=400, detail="selections must not be empty")
    selections: List[Dict[str, Any]] = []
    for raw_sel in raw_selections:
        if not isinstance(raw_sel, dict):
            continue
        sel_item = dict(raw_sel)
        if "pattern_count" in sel_item:
            raw_pat = sel_item.get("pattern_count")
            try:
                pat_val = 0 if (raw_pat is None or isinstance(raw_pat, bool)) else int(raw_pat)
            except (TypeError, ValueError):
                pat_val = 0
            if pat_val >= 1:
                sel_item["pattern_count"] = pat_val
            else:
                sel_item.pop("pattern_count", None)
        selections.append(sel_item)
    if not selections:
        raise HTTPException(status_code=400, detail="selections must not be empty")
    stp_path = _resolve_model_step(current_user, model_id, part_id)
    render_theme_raw = str(body.get("render_theme") or "dark").strip().lower()
    render_theme = "light" if render_theme_raw == "light" else "dark"
    enabled_views_raw = body.get("enabled_views")
    enabled_views = (
        list(enabled_views_raw)
        if isinstance(enabled_views_raw, (list, tuple)) and len(enabled_views_raw) > 0
        else None
    )
    ref_dwg_file = str(body.get("reference_drawing_file") or "").strip() or None
    gen_tol_raw = body.get("general_tolerance_table")
    gen_tol_table = list(gen_tol_raw) if isinstance(gen_tol_raw, list) and len(gen_tol_raw) > 0 else None
    callouts_raw = body.get("approved_process_callouts")
    approved_callouts = list(callouts_raw) if isinstance(callouts_raw, list) and len(callouts_raw) > 0 else None
    align_plan_raw = body.get("view_alignment_plan")
    view_alignment_plan = dict(align_plan_raw) if isinstance(align_plan_raw, dict) and len(align_plan_raw) > 0 else None
    sz_ov_raw = body.get("surface_zone_overrides")
    surface_zone_overrides = list(sz_ov_raw) if isinstance(sz_ov_raw, list) and len(sz_ov_raw) > 0 else None
    tz_ov_raw = body.get("thermal_zone_override")
    thermal_zone_override = dict(tz_ov_raw) if isinstance(tz_ov_raw, dict) and len(tz_ov_raw) > 0 else None
    show_datum_symbols = bool(body.get("show_datum_symbols", True))
    show_overlay_circles = bool(body.get("show_overlay_circles", True))
    return {
        "model_id": model_id,
        "part_id": part_id,
        "part_name": str(body.get("part_name") or part_id),
        "stp_path": stp_path,
        "selections": selections,
        "customer_id": body.get("customer_id") or None,
        "material_process": str(body.get("material_process") or "UNSPECIFIED"),
        "drawing_notes": list(body.get("drawing_notes") or ()),
        "include_section": bool(body.get("include_section", False)),
        "simplified_views": bool(body.get("simplified_views", False)),
        "archive_to_personal": bool(body.get("archive_to_personal", False)),
        "enabled_views": enabled_views,
        "render_theme": render_theme,
        "reference_drawing_file": ref_dwg_file,
        "reference_drawing_meta": dict(body.get("reference_drawing_meta")) if isinstance(body.get("reference_drawing_meta"), dict) else None,
        "general_tolerance_table": gen_tol_table,
        "approved_process_callouts": approved_callouts,
        "view_alignment_plan": view_alignment_plan,
        "surface_zone_overrides": surface_zone_overrides,
        "thermal_zone_override": thermal_zone_override,
        "show_datum_symbols": show_datum_symbols,
        "show_overlay_circles": show_overlay_circles,
        "force_rerender": bool(body.get("force_rerender", False)),
    }


def _compute_render_cache_key(params: Dict[str, Any]) -> str:
    stp: Path = params["stp_path"]
    try:
        st = stp.stat()
        stp_sig = f"{stp.name}:{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        stp_sig = str(stp)
    canonical = {
        "engine_version": ENGINE_VERSION,
        "stp": stp_sig,
        "part_name": params["part_name"],
        "material_process": params["material_process"],
        "drawing_notes": params["drawing_notes"],
        "include_section": params["include_section"],
        "simplified_views": params["simplified_views"],
        "enabled_views": params["enabled_views"],
        "render_theme": params["render_theme"],
        "reference_drawing_file": params["reference_drawing_file"],
        "general_tolerance_table": params["general_tolerance_table"],
        "approved_process_callouts": params["approved_process_callouts"],
        "view_alignment_plan": params["view_alignment_plan"],
        "surface_zone_overrides": params.get("surface_zone_overrides"),
        "thermal_zone_override": params.get("thermal_zone_override"),
        "show_datum_symbols": params.get("show_datum_symbols", True),
        "show_overlay_circles": params.get("show_overlay_circles", True),
        "selections": params["selections"],
    }
    raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


def _render_files_still_exist(bridge: V3RuntimeBridge, output_dir_rel: str) -> bool:
    if not output_dir_rel:
        return False
    target = (bridge.output_root / output_dir_rel).resolve()
    try:
        target.relative_to(bridge.output_root.resolve())
    except ValueError:
        return False
    return (target / "v3_multiview.dxf").is_file() and (
        (target / "v3_multiview.svg").is_file()
        or (target / "v3_multiview_dark.svg").is_file()
        or (target / "v3_multiview.png").is_file()
    )


def _safe_remove_render_dir(bridge: V3RuntimeBridge, output_dir_rel: str) -> None:
    if not output_dir_rel or "_v3_renders" not in output_dir_rel:
        return
    try:
        root = bridge.output_root.resolve()
        target = (root / output_dir_rel).resolve()
        target.relative_to(root)
        if target.is_dir() and target != root:
            shutil.rmtree(target, ignore_errors=True)
    except Exception:
        pass


def _lookup_valid_cached_render(
    bridge: V3RuntimeBridge,
    svc: V3EngineService,
    profile_id: str,
    params: Dict[str, Any],
    cache_key: str,
) -> Optional[Dict[str, Any]]:
    if params.get("force_rerender") or params.get("archive_to_personal"):
        return None
    cached = svc.store.find_cached_render(
        profile_id=profile_id,
        model_id=params["model_id"],
        part_id=params["part_id"],
        render_cache_key=cache_key,
    )
    if not cached:
        return None
    if not _render_files_still_exist(bridge, str(cached.get("output_dir_rel") or "")):
        return None
    res_payload = dict(cached.get("result") or {})
    res_payload["history_id"] = cached["history_id"]
    res_payload["cache_hit"] = True
    res_payload["saved_to_ref_db"] = cached.get("saved_to_ref_db") or ""
    res_payload["saved_snapshot_id"] = cached.get("saved_snapshot_id") or ""
    return res_payload


def _execute_v3_render_payload(
    bridge: V3RuntimeBridge,
    svc: V3EngineService,
    current_user: CurrentUser,
    params: Dict[str, Any],
    cache_key: str,
    *,
    job_id: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
    is_replay: bool = False,
    source_operation_id: Optional[str] = None,
) -> Dict[str, Any]:
    model_id = params["model_id"]
    part_id = params["part_id"]
    operation_id = job_id or f"v3op-{uuid.uuid4().hex[:10]}"
    render_id = f"{part_id}_{uuid.uuid4().hex[:8]}"
    if is_replay:
        out_dir = bridge.output_root / "_v3_aag_runs" / "_admin_replays" / operation_id
    else:
        out_dir = bridge.output_root / model_id / "_users" / current_user.id / "_v3_renders" / render_id
    out_dir.mkdir(parents=True, exist_ok=True)

    started_at = _utc_iso()
    started_mono = time.monotonic()
    try:
        res = _run_v3_isolated_or_direct(
            svc,
            "v3_prod_render",
            {
                "stp_path": str(params["stp_path"]),
                "selections": params["selections"],
                "out_dir": str(out_dir),
                "part_name": params["part_name"],
                "profile_id": str(current_user.id),
                "customer_id": params["customer_id"],
                "material_process": params["material_process"],
                "drawing_notes": list(params["drawing_notes"]),
                "include_section": params["include_section"],
                "simplified_views": params["simplified_views"],
                "archive_to_personal": False if is_replay else params["archive_to_personal"],
                "enabled_views": params["enabled_views"],
                "render_theme": params["render_theme"],
                "reference_drawing_file": params["reference_drawing_file"],
                "general_tolerance_table": params["general_tolerance_table"],
                "approved_process_callouts": params["approved_process_callouts"],
                "view_alignment_plan": params["view_alignment_plan"],
                "surface_zone_overrides": params.get("surface_zone_overrides"),
                "thermal_zone_override": params.get("thermal_zone_override"),
                "show_datum_symbols": bool(params.get("show_datum_symbols", True)),
                "show_overlay_circles": bool(params.get("show_overlay_circles", True)),
            },
            lambda: svc.render_and_optionally_archive(
                params["stp_path"],
                params["selections"],
                out_dir,
                part_name=params["part_name"],
                profile_id=current_user.id,
                customer_id=params["customer_id"],
                material_process=params["material_process"],
                drawing_notes=tuple(params["drawing_notes"]),
                include_section=params["include_section"],
                simplified_views=params["simplified_views"],
                archive_to_personal=False if is_replay else params["archive_to_personal"],
                enabled_views=params["enabled_views"],
                render_theme=params["render_theme"],
                reference_drawing_file=params["reference_drawing_file"],
                general_tolerance_table=params["general_tolerance_table"],
                approved_process_callouts=params["approved_process_callouts"],
                view_alignment_plan=params["view_alignment_plan"],
                surface_zone_overrides=params.get("surface_zone_overrides"),
                thermal_zone_override=params.get("thermal_zone_override"),
                show_datum_symbols=bool(params.get("show_datum_symbols", True)),
                show_overlay_circles=bool(params.get("show_overlay_circles", True)),
            ),
            job_id=job_id,
            cancel_event=cancel_event,
        )
    except Exception as exc:
        _write_v3_operation_audit(
            bridge,
            current_user,
            operation_id,
            params,
            status="error",
            message=f"V5.8 出圖失敗：{exc}",
            started_at=started_at,
            completed_at=_utc_iso(),
            elapsed_seconds=time.monotonic() - started_mono,
            result_payload=None,
            failure={
                "error_type": type(exc).__name__,
                "public_error": str(exc),
                "full_error": str(exc),
                "traceback": traceback.format_exc(),
            },
            source_operation_id=source_operation_id,
        )
        raise

    files_urls: Dict[str, str] = {}
    for key, fname in (
        ("dxf_paperspace", "v3_multiview.dxf"),
        ("dxf_modelspace", "v3_multiview_modelspace.dxf"),
        ("svg", "v3_multiview.svg"),
        ("svg_dark", "v3_multiview_dark.svg"),
        ("svg_light", "v3_multiview_light.svg"),
        ("pdf", "v3_multiview.pdf"),
        ("png", "v3_multiview.png"),
        ("png_dark", "v3_multiview_dark.png"),
        ("png_light", "v3_multiview_light.png"),
    ):
        fp = out_dir / fname
        if fp.is_file():
            files_urls[key] = _file_url_from_output(bridge, fp)
    # Default DXF download serves the AutoCAD Model+Paper unified sheet (falls back to PaperSpace)
    if files_urls.get("dxf_modelspace"):
        files_urls["dxf"] = files_urls["dxf_modelspace"]
    elif files_urls.get("dxf_paperspace"):
        files_urls["dxf"] = files_urls["dxf_paperspace"]

    eff_theme = str(res.get("render_theme") or params["render_theme"])
    rendered_views = list(res.get("rendered_views") or res.get("views") or [])
    svg_dark_url = files_urls.get("svg_dark") or files_urls.get("svg") or ""
    svg_light_url = files_urls.get("svg_light") or files_urls.get("svg") or ""
    svg_url = files_urls.get("svg") or (svg_dark_url if eff_theme == "dark" else svg_light_url)
    png_dark_url = files_urls.get("png_dark") or files_urls.get("png") or ""
    png_light_url = files_urls.get("png_light") or files_urls.get("png") or ""
    png_url = files_urls.get("png") or (png_dark_url if eff_theme == "dark" else png_light_url)

    payload: Dict[str, Any] = {
        "success": bool(res.get("success", True)),
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "render_id": render_id,
        "model_id": model_id,
        "part_id": part_id,
        "part_name": params["part_name"],
        "files": files_urls,
        "svg_url": svg_url,
        "svg_dark_url": svg_dark_url,
        "svg_light_url": svg_light_url,
        "png_url": png_url,
        "png_dark_url": png_dark_url,
        "png_light_url": png_light_url,
        "render_theme": eff_theme,
        "rendered_views": rendered_views,
        "views": rendered_views,
        "paper_scale": res.get("paper_scale"),
        "paper_scale_label": res.get("paper_scale_label"),
        "layout_strategy": res.get("layout_strategy"),
        "view_alignment_plan": res.get("view_alignment_plan"),
        "audit": res.get("audit"),
        "archived": res.get("archived"),
        "archived_snapshot_id": (res.get("archived") or {}).get("snapshot_id"),
        "cache_hit": False,
    }

    # Auto-save into non-recommending render history whenever valid DXF+SVG outputs exist
    # (skip history write for isolated admin replays!)
    has_valid_output = bool(files_urls.get("dxf")) and bool(svg_url or svg_dark_url)
    payload["operation_id"] = operation_id
    if (not is_replay) and (payload["success"] or has_valid_output):
        aud = res.get("audit") or {}
        rel_dir = out_dir.resolve().relative_to(bridge.output_root.resolve()).as_posix()
        req_snapshot = {k: v for k, v in params.items() if k != "stp_path"}
        hist_item, pruned_dirs = svc.store.save_render_history(
            profile_id=current_user.id,
            model_id=model_id,
            part_id=part_id,
            part_name=params["part_name"],
            render_id=render_id,
            render_cache_key=cache_key,
            engine_version=ENGINE_VERSION,
            render_theme=eff_theme,
            paper_scale_label=str(res.get("paper_scale_label") or ""),
            dimension_count=int(aud.get("dimension_count") or len(params["selections"])),
            gates_passed_count=int(aud.get("gates_passed_count") or 0),
            gates_total=int(aud.get("gates_total") or 14),
            material_process=params["material_process"],
            reference_drawing_file=str(params["reference_drawing_file"] or ""),
            output_dir_rel=rel_dir,
            result_payload=payload,
            request_payload=req_snapshot,
            max_unpinned_per_part=10,
        )
        payload["history_id"] = hist_item["history_id"]
        payload["saved_to_ref_db"] = ""
        payload["saved_snapshot_id"] = ""
        for pdir in pruned_dirs:
            _safe_remove_render_dir(bridge, pdir)

    _write_v3_operation_audit(
        bridge,
        current_user,
        operation_id,
        params,
        status="completed",
        message="V5.8 隔離重跑完成" if is_replay else "V5.8 工程圖已完成並保存稽核快照",
        started_at=started_at,
        completed_at=_utc_iso(),
        elapsed_seconds=time.monotonic() - started_mono,
        result_payload=payload,
        failure=None,
        source_operation_id=source_operation_id,
    )
    return payload


def _v3_render_queue_position(job_id: str) -> tuple[int, int]:
    with _v3_jobs_lock:
        queued = sorted(
            [
                (jid, item)
                for jid, item in _v3_render_jobs.items()
                if item.get("status") == "queued"
            ],
            key=lambda kv: (kv[1].get("created_at") or "", kv[0]),
        )
        pos = next((idx for idx, (jid, _) in enumerate(queued, start=1) if jid == job_id), 0)
        return pos, len(queued)


def _v3_render_job_payload(job_id: str, job: Dict[str, Any]) -> Dict[str, Any]:
    pos, qlen = _v3_render_queue_position(job_id)
    cap = int(_bridge.annotation_capacity_fn()) if _bridge is not None else 1
    out = {
        "job_id": job_id,
        "kind": "annotation",
        "operation": "v3_render",
        "status": job.get("status"),
        "stage": job.get("stage") or job.get("status"),
        "progress": float(job.get("progress") or 0.0),
        "message": job.get("message") or "",
        "error": job.get("error"),
        "model_id": job.get("model_id"),
        "part_id": job.get("part_id"),
        "part_name": job.get("part_name"),
        "engine": ENGINE_ID,
        "queue_position": pos,
        "queue_length": qlen,
        "worker_limit": cap,
        "cache_hit": bool(job.get("cache_hit", False)),
        "watchdog_released": bool(job.get("watchdog_released", False)),
        "cancelled": bool(job.get("cancelled", False)),
        "operation_id": job.get("operation_id") or job_id,
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "completed_at": job.get("completed_at"),
    }
    if job.get("status") == "completed" and job.get("result") is not None:
        out["result"] = job["result"]
    return out


def _active_v3_render_job_for_user(user_id: str) -> Optional[tuple[str, Dict[str, Any]]]:
    with _v3_jobs_lock:
        for jid, item in _v3_render_jobs.items():
            if item.get("owner_user_id") == user_id and item.get("status") in _V3_ACTIVE_RENDER_STATUSES:
                return jid, item
    return None


def _prune_terminal_v3_render_jobs() -> None:
    with _v3_jobs_lock:
        if len(_v3_render_jobs) <= _V3_RENDER_JOB_RETENTION:
            return
        terminals = sorted(
            [
                (jid, item.get("completed_at") or item.get("created_at") or "")
                for jid, item in _v3_render_jobs.items()
                if item.get("status") not in _V3_ACTIVE_RENDER_STATUSES
            ],
            key=lambda kv: kv[1],
        )
        drop = len(_v3_render_jobs) - _V3_RENDER_JOB_RETENTION
        for jid, _ in terminals[:max(0, drop)]:
            _v3_render_jobs.pop(jid, None)


def _run_async_v3_render_job(
    job_id: str,
    bridge: V3RuntimeBridge,
    svc: V3EngineService,
    current_user: CurrentUser,
    params: Dict[str, Any],
    cache_key: str,
    *,
    is_replay: bool = False,
    source_operation_id: Optional[str] = None,
) -> None:
    acquired = False
    cancel_ev = _get_cancel_event(job_id)
    try:
        _acquire_slot_cancellable(bridge.annotation_slots, bridge.annotation_capacity_fn, cancel_ev, job_id)
        acquired = True
        now = _utc_iso()
        with _v3_jobs_lock:
            if job_id in _v3_render_jobs:
                _v3_render_jobs[job_id].update(
                    status="processing",
                    stage="rendering",
                    progress=0.35,
                    message="已取得伺服器算力，V5.8 獨立子行程正在計算多視圖投影與尺寸排版（單任務崩潰隔離中）...",
                    started_at=now,
                )
            if job_id in _v3_active_jobs:
                _v3_active_jobs[job_id].update(status="processing", started_at=now)

        payload = _execute_v3_render_payload(
            bridge,
            svc,
            current_user,
            params,
            cache_key,
            job_id=job_id,
            cancel_event=cancel_ev,
            is_replay=is_replay,
            source_operation_id=source_operation_id,
        )
        if cancel_ev.is_set():
            raise IsolatedWorkerCancelledError(_get_cancel_reason(job_id) or "背景出圖任務已取消並釋放資源。")
        done_at = _utc_iso()
        with _v3_jobs_lock:
            if job_id in _v3_render_jobs:
                _v3_render_jobs[job_id].update(
                    status="completed",
                    stage="completed",
                    progress=1.0,
                    message="V5.8 隔離重跑已完成" if is_replay else "V5.8 工程圖已完成並自動保存至歷史紀錄",
                    result=payload,
                    completed_at=done_at,
                )
    except IsolatedWorkerCancelledError as exc:
        done_at = _utc_iso()
        reason = _get_cancel_reason(job_id) or str(exc)
        with _v3_jobs_lock:
            if job_id in _v3_render_jobs:
                cur_stage = _v3_render_jobs[job_id].get("stage")
                _v3_render_jobs[job_id].update(
                    status="error",
                    stage="timeout" if cur_stage == "timeout" else "cancelled",
                    progress=1.0,
                    error=reason,
                    message=reason,
                    cancelled=True,
                    completed_at=done_at,
                )
    except Exception as exc:
        done_at = _utc_iso()
        with _v3_jobs_lock:
            if job_id in _v3_render_jobs:
                _v3_render_jobs[job_id].update(
                    status="error",
                    stage="error",
                    progress=1.0,
                    error=str(exc),
                    message=f"工程圖生成失敗：{exc}",
                    completed_at=done_at,
                )
    finally:
        if acquired:
            bridge.annotation_slots.release()
        with _v3_jobs_lock:
            _v3_active_jobs.pop(job_id, None)
            _v3_job_cancels.pop(job_id, None)
        _prune_terminal_v3_render_jobs()


def submit_v3_replay_job(
    admin: CurrentUser,
    source_operation_id: str,
    worker_request: Dict[str, Any],
) -> Dict[str, Any]:
    """Launch an isolated V5.8 replay render without mutating engineer history or personal memory."""
    bridge = _require_bridge()
    bridge.reject_heavy_fn()
    raw_v3 = worker_request.get("v3_params")
    if not isinstance(raw_v3, dict):
        raise HTTPException(status_code=409, detail="此 V5.8 紀錄缺少完整參數快照，無法重跑")
    stp_str = str(raw_v3.get("stp_path") or worker_request.get("step_path") or "").strip()
    stp_path = Path(stp_str)
    if not stp_str or not stp_path.is_file():
        raise HTTPException(status_code=409, detail="原始 STEP 模型檔案已不存在，無法建立重現副本")
    params = dict(raw_v3)
    params["stp_path"] = stp_path
    params["archive_to_personal"] = False
    params["force_rerender"] = True
    svc = get_v3_service()
    cache_key = _compute_render_cache_key(params)
    job_id = f"v3rep-{uuid.uuid4().hex[:10]}"
    now = _utc_iso()
    owner_id = str(admin.id)
    owner_name = str(getattr(admin, "display_name", "") or owner_id)
    with _v3_jobs_lock:
        job_rec: Dict[str, Any] = {
            "job_id": job_id,
            "operation_id": job_id,
            "status": "queued",
            "stage": "queued",
            "progress": 0.08,
            "message": "已加入 V5.8 隔離重跑佇列（不覆蓋原輸出、不寫入學習庫）...",
            "error": None,
            "owner_user_id": owner_id,
            "owner_name": owner_name,
            "model_id": params.get("model_id"),
            "part_id": params.get("part_id"),
            "part_name": params.get("part_name") or params.get("part_id"),
            "cache_hit": False,
            "result": None,
            "created_at": now,
            "started_at": None,
            "completed_at": None,
        }
        _v3_render_jobs[job_id] = job_rec
        _v3_active_jobs[job_id] = {
            "job_id": job_id,
            "kind": "annotation",
            "engine": ENGINE_ID,
            "operation": "v3_render_replay",
            "message": "V5.8 隔離重跑驗證",
            "status": "queued",
            "owner_user_id": owner_id,
            "owner_name": owner_name,
            "model_id": params.get("model_id"),
            "part_id": params.get("part_id"),
            "created_at": now,
        }
        snap = _v3_render_job_payload(job_id, job_rec)

    _v3_render_executor.submit(
        _run_async_v3_render_job,
        job_id,
        bridge,
        svc,
        admin,
        params,
        cache_key,
        is_replay=True,
        source_operation_id=source_operation_id,
    )
    snap["poll_url"] = f"/api/v3/render/jobs/{job_id}"
    return snap


@router.post("/render/jobs")
def submit_v3_render_job(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    """80+ user queued V5.5 render with instant cache hit & atomic per-account 1-job concurrency lock."""
    bridge = _require_bridge()
    bridge.reject_heavy_fn()
    params = _normalize_render_request(body, current_user)
    svc = get_v3_service()
    cache_key = _compute_render_cache_key(params)

    # 1. Instant Cache Hit: zero queue wait, zero OCC recompute, zero slot consumed!
    cached_payload = _lookup_valid_cached_render(bridge, svc, current_user.id, params, cache_key)
    if cached_payload is not None:
        return {
            "job_id": f"cache-{uuid.uuid4().hex[:8]}",
            "status": "completed",
            "stage": "completed",
            "progress": 1.0,
            "message": "命中歷史出圖快取（未消耗伺服器運算資源）",
            "queue_position": 0,
            "queue_length": 0,
            "worker_limit": int(bridge.annotation_capacity_fn()),
            "cache_hit": True,
            "result": cached_payload,
        }

    # 2. Atomic Per-Account Single-Generation Lock (1 active render per user at a time!)
    job_id = f"v3r-{uuid.uuid4().hex[:10]}"
    now = _utc_iso()
    owner_id = str(current_user.id)
    owner_name = str(getattr(current_user, "display_name", "") or owner_id)
    with _v3_jobs_lock:
        existing = _active_v3_render_job_for_user(owner_id)
        if existing is not None:
            ex_id, ex_job = existing
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "ACTIVE_RENDER_EXISTS",
                    "message": "此帳號目前已有 1 筆工程圖任務排隊或生成中，請等待完成後再操作",
                    "job": _v3_render_job_payload(ex_id, ex_job),
                },
            )
        job_rec: Dict[str, Any] = {
            "job_id": job_id,
            "status": "queued",
            "stage": "queued",
            "progress": 0.08,
            "message": "已加入 V5.5 繪圖排隊佇列，等待伺服器算力...",
            "error": None,
            "owner_user_id": owner_id,
            "owner_name": owner_name,
            "model_id": params["model_id"],
            "part_id": params["part_id"],
            "part_name": params["part_name"],
            "cache_hit": False,
            "result": None,
            "created_at": now,
            "started_at": None,
            "completed_at": None,
        }
        _v3_render_jobs[job_id] = job_rec
        _v3_active_jobs[job_id] = {
            "job_id": job_id,
            "kind": "annotation",
            "engine": ENGINE_ID,
            "operation": "v3_render",
            "message": _OPERATION_LABELS.get("v3_render", "v3_render"),
            "status": "queued",
            "owner_user_id": owner_id,
            "owner_name": owner_name,
            "model_id": params["model_id"],
            "part_id": params["part_id"],
            "created_at": now,
        }
        snap_payload = _v3_render_job_payload(job_id, job_rec)

    _v3_render_executor.submit(_run_async_v3_render_job, job_id, bridge, svc, current_user, params, cache_key)
    return snap_payload


@router.get("/render/jobs/active")
async def get_active_v3_render_job(current_user: CurrentUser = Depends(require_user)):
    existing = _active_v3_render_job_for_user(str(current_user.id))
    if existing is None:
        return {"active": False, "job": None}
    ex_id, ex_job = existing
    return {"active": True, "job": _v3_render_job_payload(ex_id, ex_job)}


@router.get("/render/jobs/{job_id}")
async def get_v3_render_job_status(
    job_id: str,
    current_user: CurrentUser = Depends(require_user),
):
    with _v3_jobs_lock:
        job = _v3_render_jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="找不到此繪圖任務")
        if job.get("owner_user_id") != str(current_user.id) and not getattr(current_user, "is_admin", False):
            raise HTTPException(status_code=404, detail="找不到此繪圖任務")
        return _v3_render_job_payload(job_id, job)


@router.post("/render")
def render_drawing_v3(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    """Backwards-compatible synchronous V5.5 render (with instant cache hit + per-account lock + auto history)."""
    bridge = _require_bridge()
    params = _normalize_render_request(body, current_user)
    svc = get_v3_service()
    cache_key = _compute_render_cache_key(params)

    cached_payload = _lookup_valid_cached_render(bridge, svc, current_user.id, params, cache_key)
    if cached_payload is not None:
        return cached_payload

    existing = _active_v3_render_job_for_user(str(current_user.id))
    if existing is not None:
        ex_id, ex_job = existing
        raise HTTPException(
            status_code=409,
            detail={
                "code": "ACTIVE_RENDER_EXISTS",
                "message": "此帳號目前已有 1 筆工程圖任務排隊或生成中，請等待完成後再操作",
                "job": _v3_render_job_payload(ex_id, ex_job),
            },
        )

    return _run_with_capacity_slot(
        kind="annotation",
        current_user=current_user,
        model_id=params["model_id"],
        part_id=params["part_id"],
        operation="v3_render",
        fn=lambda: _execute_v3_render_payload(bridge, svc, current_user, params, cache_key),
    )


@router.get("/render-history")
def list_v3_render_history(
    model_id: Optional[str] = Query(None),
    part_id: Optional[str] = Query(None),
    limit: int = Query(80, ge=1, le=200),
    current_user: CurrentUser = Depends(require_user),
):
    svc = get_v3_service()
    items = svc.store.list_render_history(
        profile_id=current_user.id,
        model_id=model_id,
        part_id=part_id,
        limit=limit,
        include_payloads=False,
    )
    return {"items": items, "count": len(items)}


@router.get("/render-history/latest/{model_id}/{part_id}")
def get_latest_v3_render_for_part(
    model_id: str,
    part_id: str,
    current_user: CurrentUser = Depends(require_user),
):
    bridge = _require_bridge()
    _safe_segment(model_id, "model_id")
    _safe_segment(part_id, "part_id")
    bridge.assert_model_access_fn(current_user, model_id)
    svc = get_v3_service()
    item = svc.store.get_latest_render_history(
        profile_id=current_user.id,
        model_id=model_id,
        part_id=part_id,
    )
    if not item or not _render_files_still_exist(bridge, str(item.get("output_dir_rel") or "")):
        return {"found": False, "item": None}
    res_payload = dict(item.get("result") or {})
    res_payload["history_id"] = item["history_id"]
    res_payload["cache_hit"] = True
    res_payload["saved_to_ref_db"] = item.get("saved_to_ref_db") or ""
    res_payload["saved_snapshot_id"] = item.get("saved_snapshot_id") or ""
    return {
        "found": True,
        "item": {
            "history_id": item["history_id"],
            "created_at": item["created_at"],
            "paper_scale_label": item["paper_scale_label"],
            "dimension_count": item["dimension_count"],
            "saved_to_ref_db": item.get("saved_to_ref_db") or "",
            "saved_snapshot_id": item.get("saved_snapshot_id") or "",
            "result": res_payload,
            "request_payload": item.get("request_payload") or {},
        },
    }


@router.get("/render-history/{history_id}")
def get_v3_render_history_detail(
    history_id: str,
    current_user: CurrentUser = Depends(require_user),
):
    svc = get_v3_service()
    item = svc.store.get_render_history_item(history_id, current_user.id)
    if not item:
        raise HTTPException(status_code=404, detail="找不到此歷史出圖紀錄")
    return item


@router.delete("/render-history/{history_id}")
def delete_v3_render_history_item(
    history_id: str,
    current_user: CurrentUser = Depends(require_user),
):
    bridge = _require_bridge()
    svc = get_v3_service()
    rel = svc.store.delete_render_history(history_id, current_user.id)
    if rel is None:
        raise HTTPException(status_code=404, detail="找不到此歷史出圖紀錄")
    _safe_remove_render_dir(bridge, rel)
    return {"status": "deleted", "history_id": history_id}


@router.post("/render-history/batch-delete")
def batch_delete_v3_render_history(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    bridge = _require_bridge()
    svc = get_v3_service()
    ids = list(body.get("history_ids") or [])
    deleted_cnt, dirs = svc.store.batch_delete_render_history(ids, current_user.id)
    for d in dirs:
        _safe_remove_render_dir(bridge, d)
    return {"status": "deleted", "deleted_count": deleted_cnt}


_ref_dxf_index_lock = threading.RLock()
_ref_dxf_index: Optional[Dict[str, Path]] = None


def _resolve_reference_dxf_path(dxf_path_str: str, drawing_ref: str) -> Optional[Path]:
    """Resolve a historical reference DXF across both Windows dev paths and Linux Docker mounts."""
    global _ref_dxf_index
    if dxf_path_str:
        direct = Path(dxf_path_str)
        if direct.is_file():
            return direct

    # Extract pure basename regardless of whether DB stored Windows backslashes (`D:\...\2AC085010H.dxf`)
    candidate_names: list[str] = []
    if dxf_path_str:
        win_name = PureWindowsPath(dxf_path_str).name
        if win_name:
            candidate_names.append(win_name.lower())
    clean_ref = Path(str(drawing_ref or "").strip()).name
    if clean_ref:
        ref_l = clean_ref.lower()
        candidate_names.append(ref_l if ref_l.endswith(".dxf") else f"{ref_l}.dxf")

    search_roots: list[Path] = []
    multi_dirs = os.environ.get("CAD_REFERENCE_DXF_DIRS", "").strip()
    if multi_dirs:
        for entry in multi_dirs.split(os.pathsep):
            entry = entry.strip()
            if entry:
                p = Path(entry)
                if p.is_dir() and p not in search_roots:
                    search_roots.append(p)
    for env_key in ("CAD_TOLERANCE_DXF_DIR", "CAD_NEW_EXAMPLE_DIR", "CAD_REFERENCE_DIR"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            p = Path(raw)
            if p.is_dir() and p not in search_roots:
                search_roots.append(p)
    try:
        svc = get_v3_service()
        hstore = svc.tolerance._get_v3_hist_store()
        if hstore is not None:
            hist_dir = hstore.db_path.parent
            cfg_file = hist_dir / "kb_ingest_config.json"
            if cfg_file.is_file():
                import json as _json
                cfg_data = _json.loads(cfg_file.read_text(encoding="utf-8"))
                arc = str(cfg_data.get("dxf_archive_folder") or "").strip()
                if arc:
                    arc_p = Path(arc)
                    if arc_p.is_dir() and arc_p not in search_roots:
                        search_roots.append(arc_p)
            default_hist_ref = hist_dir / "dxf_reference"
            if default_hist_ref.is_dir() and default_hist_ref not in search_roots:
                search_roots.append(default_hist_ref)
    except Exception:
        pass
    default_docker_ref = Path("/data/company-reference")
    if default_docker_ref.is_dir() and default_docker_ref not in search_roots:
        search_roots.append(default_docker_ref)
    if not search_roots:
        return None

    with _ref_dxf_index_lock:
        if _ref_dxf_index is None:
            idx: Dict[str, Path] = {}
            for root in search_roots:
                try:
                    for fp in root.rglob("*.dxf"):
                        if fp.is_file():
                            idx.setdefault(fp.name.lower(), fp)
                            idx.setdefault(fp.stem.lower() + ".dxf", fp)
                except OSError:
                    continue
            _ref_dxf_index = idx
        for cname in candidate_names:
            hit = _ref_dxf_index.get(cname)
            if hit is not None and hit.is_file():
                return hit
    return None


@router.get("/reference-drawing/{drawing_ref}")
def preview_reference_drawing_v3(
    drawing_ref: str,
    source: str = Query("auto"),
    render_id: Optional[str] = Query(None),
    current_user: CurrentUser = Depends(require_user),
):
    """Serve either the engineer's personal archived V3 render PNG or a crisp full-size company DXF SVG."""
    bridge = _require_bridge()
    src = (source or "auto").strip().lower()

    # 1. Personal / customer archived V3 PNG (strictly scoped to current_user.id!)
    if src in ("auto", "personal") and render_id:
        safe_rid = Path(str(render_id)).name
        user_root = bridge.output_root
        for hit in user_root.glob(f"*/_users/{current_user.id}/_v3_renders/{safe_rid}/v3_multiview.png"):
            if hit.is_file():
                return FileResponse(str(hit), media_type="image/png")

    svc = get_v3_service()
    hstore = svc.tolerance._get_v3_hist_store()
    if hstore is None:
        raise HTTPException(status_code=404, detail="Historical tolerance DB unavailable")

    d_meta, _ = hstore.get_drawing_cases(drawing_ref, only_eligible=False, include_general_tol=True, include_reference=True)
    if not d_meta:
        raise HTTPException(status_code=404, detail=f"Reference drawing not found: {drawing_ref}")

    dxf_path_str = str(d_meta.get("dxf_path") or "")
    dxf_path = _resolve_reference_dxf_path(dxf_path_str, drawing_ref)
    if not dxf_path or not dxf_path.is_file():
        raise HTTPException(
            status_code=404,
            detail=f"Reference DXF file missing on disk: {drawing_ref} (請確認 company_data DXF 目錄已掛載)",
        )

    cache_dir = bridge.output_root / "_v3_aag_runs" / "_ref_svg_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    key_hash = hashlib.md5(str(dxf_path.resolve()).encode("utf-8", errors="ignore")).hexdigest()[:12]
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", dxf_path.stem)[:48]
    # v3_cjk cache uses explicit 1600x1130 px SVG Page + in-memory CJK font normalization
    cached_svg = cache_dir / f"{safe_stem}_{key_hash}_v3_cjk.svg"

    if not cached_svg.is_file() or cached_svg.stat().st_size < 200:
        from drawing_v3_aag.engine.cjk_dxf_font_fix import render_dxf_to_cjk_svg

        svg_str, _cjk_telemetry = render_dxf_to_cjk_svg(
            dxf_path,
            width_px=1600,
            height_px=1130,
            margin_px=18,
            bg_color="#121820",
        )
        cached_svg.write_text(svg_str, encoding="utf-8")

    return FileResponse(str(cached_svg), media_type="image/svg+xml")


@router.get("/jobs/active")
async def list_active_v3_jobs(current_user: CurrentUser = Depends(require_user)):
    all_jobs = get_v3_active_jobs_snapshot()
    if getattr(current_user, "is_admin", False):
        return {"jobs": all_jobs, "total_active": len(all_jobs)}
    mine = [j for j in all_jobs if j.get("owner_user_id") == current_user.id]
    return {"jobs": mine, "total_active": len(all_jobs)}
