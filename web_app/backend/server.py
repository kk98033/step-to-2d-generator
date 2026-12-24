import os
import re
import sys
import uuid
import json
import gzip
import platform
import shutil
import secrets
import threading
import hashlib
import subprocess
from math import isfinite
from typing import Dict, Any, List, Optional, Literal
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from importlib import metadata as importlib_metadata
from fastapi import FastAPI, UploadFile, File, Form, Body, HTTPException, Header, Query, Request, Depends
from fastapi.responses import Response, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator

# Add parent dir to path so we can import original modules
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from auto_2d_drawing.config import MODELS_DIR, OUTPUT_DIR
from auto_2d_drawing.batch_generate import batch_generate
from web_app.backend.account_api import (
    AuthenticationMiddleware,
    assert_model_access,
    register_user_session_revoked_hook,
    require_admin,
    require_user,
    router as account_router,
    store as identity_store,
)
from web_app.backend.candidate_cache import CandidateCache
from web_app.backend.case_library_api import router as case_library_router, library as case_library
from web_app.backend.drawing_history import list_drawing_history
from web_app.backend.engineer_personalization import personalize_recommendations
from web_app.backend.identity_store import CurrentUser
from web_app.backend.admin_log_service import load_operation_replay_source
from web_app.backend.presence_service import presence_service
from web_app.backend.request_audit import audit_context
from web_app.backend.stress_test_service import StressTestService
from pathlib import Path
from web_app.backend.runtime_control_service import RuntimeControlService
from web_app.backend.stress_capacity_policy import CAD_CONCURRENCY_CEILING
from web_app.backend.v3_aag_api import (
    V3RuntimeBridge,
    cancel_user_v3_jobs,
    configure_v3_runtime_bridge,
    get_v3_active_jobs_snapshot,
    is_full_assembly_part_id,
    router as v3_aag_router,
    submit_v3_replay_job,
)
from web_app.backend.v3_kb_admin_api import (
    router as v3_kb_admin_router,
    submission_router as kb_submission_router,
)
from web_app.backend.v4_lab_api import router as v4_lab_router
from web_app.backend.bom_proxy import router as bom_router

app = FastAPI(
    title="FORCECON STEP-to-2D API",
    version="0.4.0-dev",
    description=(
        "STEP/STP 轉工程圖、3D 特徵查找、智慧標註與開發中的 CAD-RAG 公差推薦 API。"
        "整合方請以 /docs、/openapi.json 與 docs/api_reference.md 為契約入口。"
    ),
)

cors_origins = [
    value.strip()
    for value in os.environ.get(
        "CAD_CORS_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173,http://localhost:8000,http://127.0.0.1:8000",
    ).split(",")
    if value.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(AuthenticationMiddleware)
app.include_router(account_router)
app.include_router(case_library_router)
app.include_router(v3_aag_router)
app.include_router(v3_kb_admin_router)
app.include_router(kb_submission_router)
app.include_router(v4_lab_router)
app.include_router(bom_router)

@app.middleware("http")
async def add_no_cache_header(request, call_next):
    response = await call_next(request)
    refresh_param = str(request.query_params.get("refresh") or "").strip().lower()
    is_refresh = refresh_param in {"1", "true", "yes"}
    cacheable_mesh = (
        request.url.path.startswith("/api/v3/mesh/")
        and not is_refresh
    )
    cacheable_visual = (
        (
            request.url.path.startswith("/api/tolerance/drawing-svg/")
            and not request.query_params
        )
        or request.url.path.startswith("/api/tolerance/audit/model-preview/")
        or request.url.path.startswith("/api/v3/reference-drawing/")
    )
    if cacheable_visual:
        response.headers["Cache-Control"] = "private, max-age=86400"
    elif cacheable_mesh and response.status_code == 200:
        response.headers["Cache-Control"] = "private, max-age=300"
    else:
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

# Serve output files statically
os.makedirs(OUTPUT_DIR, exist_ok=True)
app.mount("/api/files", StaticFiles(directory=OUTPUT_DIR), name="files")

jobs: Dict[str, Dict[str, Any]] = {}
jobs_lock = threading.RLock()
ACTIVE_JOB_STATUSES = {"queued", "processing", "finalizing"}
_initial_concurrency_limits = identity_store.cad_concurrency_limits()
# Threads are created lazily; actual admission remains governed by saved limits.
ANALYSIS_MAX_WORKERS = CAD_CONCURRENCY_CEILING
ANNOTATION_MAX_CONCURRENCY = CAD_CONCURRENCY_CEILING
executor = ThreadPoolExecutor(max_workers=ANALYSIS_MAX_WORKERS, thread_name_prefix="cad-analysis")
annotation_executor = ThreadPoolExecutor(
    max_workers=ANNOTATION_MAX_CONCURRENCY,
    thread_name_prefix="cad-annotation-dispatch",
)


def _environment_flag(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


EXPERIMENTAL_SHADOW_ANALYSIS_ENABLED = _environment_flag(
    "EXPERIMENTAL_SHADOW_ANALYSIS_ENABLED",
    False,
)
EXPERIMENTAL_SHADOW_MAX_WORKERS = min(
    2,
    max(1, int(os.environ.get("EXPERIMENTAL_SHADOW_MAX_WORKERS", "1"))),
)
EXPERIMENTAL_SHADOW_TIMEOUT_SECONDS = max(
    30,
    int(os.environ.get("EXPERIMENTAL_SHADOW_TIMEOUT_SECONDS", "900")),
)
shadow_analysis_executor = ThreadPoolExecutor(
    max_workers=EXPERIMENTAL_SHADOW_MAX_WORKERS,
    thread_name_prefix="cad-experimental-shadow",
)


class DynamicCapacityLimiter:
    """Admission limiter whose configured capacity can change without a restart."""

    def __init__(self):
        self._condition = threading.Condition(threading.RLock())
        self._active = 0

    def acquire(self, limit_provider, *, blocking: bool) -> bool:
        with self._condition:
            while self._active >= max(1, int(limit_provider())):
                if not blocking:
                    return False
                self._condition.wait(timeout=0.5)
            self._active += 1
            return True

    def release(self) -> None:
        with self._condition:
            if self._active <= 0:
                raise RuntimeError("Capacity limiter released without an active lease")
            self._active -= 1
            self._condition.notify_all()

    @property
    def active(self) -> int:
        with self._condition:
            return self._active


def _analysis_capacity() -> int:
    return identity_store.cad_concurrency_limits()["analysis_max_concurrency"]


def _annotation_capacity() -> int:
    return identity_store.cad_concurrency_limits()["annotation_max_concurrency"]


analysis_slots = DynamicCapacityLimiter()
annotation_slots = DynamicCapacityLimiter()
shadow_analysis_slots = DynamicCapacityLimiter()
annotation_state_lock = threading.RLock()
annotation_jobs: Dict[str, Dict[str, Any]] = {}
ANNOTATION_ACTIVE_STATUSES = {"queued", "processing", "finalizing"}
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CAD_ANNOTATION_WORKER = os.path.join(REPO_ROOT, "tools", "cad_annotation_worker.py")
MODEL_OUTPUT_SWAP_WORKER = os.path.join(REPO_ROOT, "tools", "model_output_swap_worker.py")
MODEL_REANALYSIS_WORKER = os.path.join(REPO_ROOT, "tools", "model_reanalysis_worker.py")
CAD_ANNOTATION_TIMEOUT_SECONDS = max(30, int(os.environ.get("CAD_ANNOTATION_TIMEOUT_SECONDS", "900")))
MODEL_REANALYSIS_TIMEOUT_SECONDS = max(
    60, int(os.environ.get("MODEL_REANALYSIS_TIMEOUT_SECONDS", "3600"))
)
_runtime_fingerprint_cache: Optional[Dict[str, Any]] = None
stress_test_service = StressTestService(REPO_ROOT, OUTPUT_DIR, MODELS_DIR)
identity_store.set_stress_capacity_provider(stress_test_service.latest_verified_capacity_limits)
runtime_control_service = RuntimeControlService(OUTPUT_DIR)
try:
    STRESS_TEST_PROBE_LIMIT = max(1, min(32, int(os.environ.get("CAD_STRESS_TEST_PROBE_LIMIT", "32"))))
except ValueError:
    STRESS_TEST_PROBE_LIMIT = 32


def _reject_heavy_work_during_exclusive_stress_test() -> None:
    if runtime_control_service.maintenance_mode:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "CAD_MAINTENANCE_MODE",
                "message": "系統目前處於維護模式，暫停接受新的分析與標註工作",
            },
        )
    if stress_test_service.exclusive_mode:
        raise HTTPException(
            status_code=423,
            detail={
                "code": "STRESS_TEST_EXCLUSIVE_MODE",
                "message": "管理員正在執行獨占式 CAD 壓力測試，暫停接受新的重型工作",
                "run_id": stress_test_service.active_run_id,
            },
        )


def _resolve_part_step_for_v3(model_id: str, part_id: str) -> Path:
    output_dir = _safe_output_dir(model_id)
    _safe_part_id(part_id)
    model_stem = model_id[:-6] if model_id.endswith("_batch") else model_id

    if is_full_assembly_part_id(part_id):
        full_candidates: List[str] = [
            os.path.join(MODELS_DIR, f"{model_id}.stp"),
            os.path.join(MODELS_DIR, f"{model_id}.step"),
            os.path.join(MODELS_DIR, f"{model_stem}.stp"),
            os.path.join(MODELS_DIR, f"{model_stem}.step"),
        ]
        # Check registered user-uploaded source STEP (MODELS_DIR/_users/<owner>/<job>/<filename>)
        try:
            registration = identity_store.model_registration(model_id)
        except Exception:
            registration = None
        if registration:
            owner_id = str(registration.get("owner_user_id") or "")
            source_filename = os.path.basename(str(registration.get("source_filename") or ""))
            owner_root = os.path.join(MODELS_DIR, "_users", owner_id)
            if owner_id and source_filename and os.path.isdir(owner_root):
                full_candidates.append(os.path.join(owner_root, source_filename))
                job_hint = model_stem.rsplit("_", 1)[-1].lower() if "_" in model_stem else ""
                for child in os.listdir(owner_root):
                    child_path = os.path.join(owner_root, child)
                    if os.path.isdir(child_path) and job_hint and child.lower().startswith(job_hint):
                        full_candidates.append(os.path.join(child_path, source_filename))
                for root, _dirs, files in os.walk(owner_root):
                    if source_filename in files:
                        full_candidates.append(os.path.join(root, source_filename))

        # Check retained full-assembly copy exported during assembly decomposition
        full_candidates.extend([
            os.path.join(output_dir, "_parts", "_full_assembly.stp"),
            os.path.join(output_dir, "_parts", "_full_assembly.step"),
            os.path.join(output_dir, "_full_assembly.stp"),
            os.path.join(output_dir, "_full_assembly.step"),
        ])

        # Fallback scan of MODELS_DIR (root and _users subdirs) for stem / hash-prefix matches
        base_prefix = model_stem.rsplit("_", 1)[0] if "_" in model_stem else model_stem
        stem_targets = {s.lower() for s in (model_id, model_stem, base_prefix) if s}
        job_hint = model_stem.rsplit("_", 1)[-1].lower() if "_" in model_stem else ""
        if os.path.isdir(MODELS_DIR):
            for entry in os.listdir(MODELS_DIR):
                p = os.path.join(MODELS_DIR, entry)
                if os.path.isfile(p):
                    st, ext = os.path.splitext(entry)
                    if ext.lower() in {".stp", ".step"} and st.lower() in stem_targets:
                        full_candidates.append(p)
            users_root = os.path.join(MODELS_DIR, "_users")
            if os.path.isdir(users_root):
                prioritized: List[str] = []
                secondary: List[str] = []
                for root, _dirs, files in os.walk(users_root):
                    dir_name = os.path.basename(root).lower()
                    for fn in files:
                        st, ext = os.path.splitext(fn)
                        if ext.lower() in {".stp", ".step"} and st.lower() in stem_targets:
                            fp = os.path.join(root, fn)
                            if job_hint and dir_name.startswith(job_hint):
                                prioritized.append(fp)
                            else:
                                secondary.append(fp)
                full_candidates.extend(prioritized)
                full_candidates.extend(secondary)

        hit = next((p for p in full_candidates if os.path.isfile(p)), None)
        if not hit:
            raise HTTPException(status_code=404, detail=f"Full-assembly STEP file for {model_id} not found")
        return Path(hit)

    stp_candidates = [
        os.path.join(output_dir, "_parts", f"{part_id}.stp"),
        os.path.join(output_dir, "_parts", f"{part_id}.step"),
        os.path.join(output_dir, f"{part_id}.stp"),
        os.path.join(output_dir, f"{part_id}.step"),
        os.path.join(MODELS_DIR, f"{model_id}.stp"),
        os.path.join(MODELS_DIR, f"{model_id}.step"),
        os.path.join(MODELS_DIR, f"{model_stem}.stp"),
        os.path.join(MODELS_DIR, f"{model_stem}.step"),
    ]
    hit = next((p for p in stp_candidates if os.path.exists(p)), None)
    if not hit:
        raise HTTPException(status_code=404, detail=f"STEP file for {model_id}/{part_id} not found")
    return Path(hit)


configure_v3_runtime_bridge(
    V3RuntimeBridge(
        output_root=Path(OUTPUT_DIR),
        models_root=Path(MODELS_DIR),
        analysis_slots=analysis_slots,
        annotation_slots=annotation_slots,
        analysis_capacity_fn=_analysis_capacity,
        annotation_capacity_fn=_annotation_capacity,
        reject_heavy_fn=_reject_heavy_work_during_exclusive_stress_test,
        assert_model_access_fn=lambda user, mid: assert_model_access(user, mid),
        resolve_step_fn=_resolve_part_step_for_v3,
        audit_event_fn=identity_store.record_audit_event,
    )
)
register_user_session_revoked_hook(lambda uid, reason: cancel_user_v3_jobs(uid, reason))


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _runtime_fingerprint() -> Dict[str, Any]:
    global _runtime_fingerprint_cache
    if _runtime_fingerprint_cache is not None:
        return dict(_runtime_fingerprint_cache)
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        ).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        commit = None
    packages: Dict[str, Optional[str]] = {}
    for package in ("ezdxf", "pythonocc-core", "fastapi"):
        try:
            packages[package] = importlib_metadata.version(package)
        except importlib_metadata.PackageNotFoundError:
            packages[package] = None
    _runtime_fingerprint_cache = {
        "git_commit": commit,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "packages": packages,
        "worker_schema_version": 2,
    }
    return dict(_runtime_fingerprint_cache)


def _annotation_worker_payload(job_id: str, job: Dict[str, Any]) -> Dict[str, Any]:
    candidate_engine = job.get("candidate_engine") or "legacy_smart"
    return {
        "action": "experimental_render" if candidate_engine == "experimental_v026" else "render",
        "step_path": job["step_path"],
        "part_id": job["part_id"],
        "output_dir": job["custom_out_dir"],
        "output_stem": f"{job['part_id']}_custom",
        "feature_records": job["feature_records"],
        "title_info": job["title_info"],
        "include_half_section": bool(job.get("include_half_section")),
        "candidate_engine": candidate_engine,
        "primary_view": job.get("primary_view"),
        "operation_id": job_id,
        "diagnostic_dir": job["worker_dir"],
    }


def _write_annotation_replay_snapshot(job_id: str, job: Dict[str, Any]) -> None:
    step_path = job.get("step_path")
    if not step_path or not os.path.isfile(step_path):
        return
    stat = os.stat(step_path)
    model = {
        "sha256": _file_sha256(step_path),
        "size_bytes": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
    }
    snapshot_path = os.path.join(job["worker_dir"], "replay_snapshot.json.gz")
    os.makedirs(job["worker_dir"], exist_ok=True)
    payload = {
        "schema_version": 2,
        "operation_id": job_id,
        "source_operation_id": job.get("source_operation_id"),
        "captured_at": _utc_iso(),
        "model": model,
        "runtime": _runtime_fingerprint(),
        "worker_request": _annotation_worker_payload(job_id, job),
    }
    temporary = f"{snapshot_path}.{uuid.uuid4().hex}.tmp"
    with gzip.open(temporary, "wt", encoding="utf-8") as output_file:
        json.dump(payload, output_file, ensure_ascii=False, separators=(",", ":"), default=str)
    os.replace(temporary, snapshot_path)
    job["replay_snapshot_path"] = snapshot_path
    job["model_fingerprint"] = model
    job["runtime_fingerprint"] = payload["runtime"]


def _atomic_json_write(path: str, payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = f"{path}.{uuid.uuid4().hex}.tmp"
    with open(temporary, "w", encoding="utf-8") as output_file:
        json.dump(payload, output_file, ensure_ascii=False, indent=2, default=str)
    os.replace(temporary, path)


def _compact_annotation_record_for_audit(record: Dict[str, Any]) -> Dict[str, Any]:
    return {
        key: record.get(key)
        for key in (
            "rule_id", "id", "name", "category", "feature_type", "type", "semantic", "enabled",
            "preferred_view", "views", "target_views", "side", "sides",
            "tolerance", "tolerance_config", "tolerance_source", "prefix", "baseline", "offset",
            "nominal_value", "unit", "feature_family", "measurement_role",
            "experimental_feature_id", "verification_status", "verification_confidence",
        )
        if record.get(key) is not None
    }


def _annotation_audit_payload(job_id: str, job: Dict[str, Any]) -> Dict[str, Any]:
    user = job.get("user")
    engineer = {
        "id": job.get("owner_user_id"),
        "username": getattr(user, "username", None),
        "display_name": getattr(user, "display_name", None),
        "email": getattr(user, "email", None),
        "role": getattr(user, "role", None),
    }
    worker_dir = job.get("worker_dir")
    diagnostic_files = {
        "operation_audit": job.get("audit_path"),
        "worker_request": os.path.join(worker_dir, "worker_request.json") if worker_dir else None,
        "worker_result": os.path.join(worker_dir, "worker_result.json") if worker_dir else None,
        "worker_log": os.path.join(worker_dir, "worker.log") if worker_dir else None,
        "replay_snapshot": job.get("replay_snapshot_path"),
        "renderer_failure_audit": os.path.join(
            worker_dir or "",
            "experimental_renderer_failure_audit.json",
        ) if worker_dir else None,
        "drawing_report": os.path.join(
            job.get("custom_out_dir") or "",
            "minimal_multiview_report.json",
        ) if job.get("custom_out_dir") else None,
    }
    feature_records = job.get("feature_records") or []
    compact_records = [
        _compact_annotation_record_for_audit(record)
        for record in feature_records[:500]
        if isinstance(record, dict)
    ]
    return {
        "schema_version": 2,
        "record_type": "CAD_ANNOTATION_OPERATION_AUDIT",
        "operation_id": job_id,
        "status": job.get("status"),
        "message": job.get("message"),
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "updated_at": job.get("updated_at"),
        "completed_at": job.get("completed_at"),
        "events": job.get("events") or [],
        "engineer": engineer,
        "request_metadata": job.get("request_metadata") or {},
        "request": {
            "model_id": job.get("model_id"),
            "part_id": job.get("part_id"),
            "candidate_engine": job.get("candidate_engine") or "legacy_smart",
            "include_half_section": bool(job.get("include_half_section")),
            "part_category": job.get("part_category"),
            "product_family": job.get("product_family"),
            "title_info": job.get("title_info") or {},
            "storage_tag_ids": job.get("storage_tag_ids") or [],
            "feature_record_count": len(feature_records),
            "feature_records": compact_records,
            "feature_records_truncated": len(feature_records) > len(compact_records),
            "request_hash": job.get("request_hash"),
            "cache_hit": bool(job.get("cache_hit")),
        },
        "execution": {
            "worker_pid": job.get("worker_pid"),
            "worker_elapsed_seconds": job.get("worker_elapsed_seconds"),
            "primary_view": job.get("primary_view"),
            "output_files": job.get("output_files") or {},
            "diagnostic_files": diagnostic_files,
        },
        "reproduction": {
            "source_operation_id": job.get("source_operation_id"),
            "diagnostic_replay": bool(job.get("diagnostic_replay")),
            "operation_output_isolated": bool(job.get("operation_output_isolated")),
            "model": job.get("model_fingerprint") or {},
            "runtime": job.get("runtime_fingerprint") or {},
            "snapshot_available": bool(job.get("replay_snapshot_path")),
        },
        "result": job.get("result"),
        "failure": (
            {
                "public_error": job.get("error"),
                "full_error": job.get("error_detail") or job.get("error"),
                "error_type": job.get("error_type"),
                "traceback": job.get("error_traceback"),
            }
            if job.get("status") == "error"
            else None
        ),
    }


def _persist_annotation_audit(job_id: str, job: Dict[str, Any]) -> None:
    audit_path = job.get("audit_path")
    if audit_path:
        _atomic_json_write(audit_path, _annotation_audit_payload(job_id, job))


def _new_annotation_audit_location(
    user_workspace: str,
    model_id: str,
    user_id: str,
    operation_id: str,
) -> tuple[str, str]:
    now = datetime.now(timezone.utc)
    day = now.strftime("%Y-%m-%d")
    filename = f"{now.strftime('%Y%m%dT%H%M%S_%fZ')}_{operation_id}.json"
    path = os.path.join(user_workspace, "_annotation_audit", day, filename)
    url = _api_file_url(model_id, "_users", user_id, "_annotation_audit", day, filename)
    return path, url


def _require_experimental_engine_admin(current_user: CurrentUser) -> None:
    if not getattr(current_user, "is_admin", False):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "ARCHIVE_ENGINE_ADMIN_ONLY",
                "message": "已封存舊版繪圖引擎 [Archive] 僅限管理員使用，請使用最新版 V3 AAG 引擎",
            },
        )


def _require_archive_engine_admin(current_user: CurrentUser, engine: str) -> None:
    if not getattr(current_user, "is_admin", False):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "ARCHIVE_ENGINE_ADMIN_ONLY",
                "engine": engine,
                "message": f"舊版引擎 {engine} [Archive] 僅限管理員存取，一般用戶請使用最新版 V3 AAG 引擎",
            },
        )


def _set_annotation_job_state(job_id: str, **updates: Any) -> None:
    with annotation_state_lock:
        if job_id in annotation_jobs:
            annotation_jobs[job_id].update(updates)
            annotation_jobs[job_id]["updated_at"] = _utc_iso()
            annotation_jobs[job_id].setdefault("events", []).append({
                "at": annotation_jobs[job_id]["updated_at"],
                "status": annotation_jobs[job_id].get("status"),
                "message": annotation_jobs[job_id].get("message"),
            })
            _persist_annotation_audit(job_id, annotation_jobs[job_id])


def _annotation_queue_position(job_id: str) -> int:
    with annotation_state_lock:
        job = annotation_jobs.get(job_id)
        if not job or job.get("status") != "queued":
            return 0
        queued = sorted(
            (
                (item_id, item)
                for item_id, item in annotation_jobs.items()
                if item.get("status") == "queued"
            ),
            key=lambda item: item[1].get("created_at", ""),
        )
        return next(
            (index for index, (item_id, _) in enumerate(queued, start=1) if item_id == job_id),
            0,
        )


def _active_annotation_job_for_user(user_id: str) -> Optional[tuple[str, Dict[str, Any]]]:
    with annotation_state_lock:
        active = [
            (job_id, job)
            for job_id, job in annotation_jobs.items()
            if job.get("owner_user_id") == user_id
            and job.get("status") in ANNOTATION_ACTIVE_STATUSES
        ]
        return min(active, key=lambda item: item[1].get("created_at", "")) if active else None


def _register_annotation_job(job_id: str, job: Dict[str, Any]) -> None:
    """Atomically enforce one queued/running annotation per account."""
    with annotation_state_lock:
        active = _active_annotation_job_for_user(job["owner_user_id"])
        if active:
            raise HTTPException(status_code=409, detail={
                "code": "ANNOTATION_ALREADY_RUNNING",
                "message": "此帳號已有標註工作進行中",
                "job": _annotation_job_status_payload(*active),
            })
        annotation_jobs[job_id] = job


def _annotation_job_status_payload(job_id: str, job: Dict[str, Any]) -> Dict[str, Any]:
    payload = {
        "job_id": job_id,
        "status": job["status"],
        "message": job.get("message", ""),
        "progress": {
            "current": job.get("current", 0),
            "total": job.get("total", 3),
        },
        "queue_position": _annotation_queue_position(job_id),
        "worker_limit": _annotation_capacity(),
        "active_workers": annotation_slots.active,
        "model_id": job.get("model_id"),
        "part_id": job.get("part_id"),
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "updated_at": job.get("updated_at"),
        "completed_at": job.get("completed_at"),
    }
    if job.get("status") == "completed":
        payload["result"] = job.get("result")
    if job.get("status") == "error":
        payload["error"] = job.get("error") or job.get("message")
    if job.get("audit_url"):
        payload["audit_url"] = job["audit_url"]
    return payload


def _run_cad_annotation_worker(
    payload: Dict[str, Any],
    work_dir: str,
    *,
    timeout_seconds: int = CAD_ANNOTATION_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Invoke the CAD stack outside the API process and return its JSON result."""
    os.makedirs(work_dir, exist_ok=True)
    request_path = os.path.join(work_dir, "worker_request.json")
    result_path = os.path.join(work_dir, "worker_result.json")
    log_path = os.path.join(work_dir, "worker.log")
    request_temp = f"{request_path}.{uuid.uuid4().hex}.tmp"
    with open(request_temp, "w", encoding="utf-8") as request_file:
        json.dump(payload, request_file, ensure_ascii=False, indent=2, default=str)
    os.replace(request_temp, request_path)

    with open(log_path, "w", encoding="utf-8") as log_file:
        completed = subprocess.run(
            [
                sys.executable,
                CAD_ANNOTATION_WORKER,
                "--job",
                request_path,
                "--result",
                result_path,
            ],
            cwd=REPO_ROOT,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            check=False,
            timeout=timeout_seconds,
        )
    if not os.path.exists(result_path):
        raise RuntimeError(
            f"CAD worker exited with code {completed.returncode} without a result; log: {log_path}"
        )
    with open(result_path, "r", encoding="utf-8") as result_file:
        result = json.load(result_file)
    if completed.returncode != 0 or result.get("status") != "ok":
        detail = result.get("error") or f"CAD worker exited with code {completed.returncode}"
        raise RuntimeError(f"{detail}; log: {log_path}")
    return result


def _active_job_for_user(user_id: str) -> Optional[tuple[str, Dict[str, Any]]]:
    with jobs_lock:
        active = [
            (job_id, job) for job_id, job in jobs.items()
            if job.get("owner_user_id") == user_id and job.get("status") in ACTIVE_JOB_STATUSES
        ]
        return min(active, key=lambda item: item[1].get("created_at", "")) if active else None


def _queue_position(job_id: str) -> int:
    with jobs_lock:
        job = jobs.get(job_id)
        if not job or job.get("status") != "queued":
            return 0
        queued = sorted(
            [(item_id, item) for item_id, item in jobs.items() if item.get("status") == "queued"],
            key=lambda item: item[1].get("created_at", ""),
        )
        return next((index for index, (item_id, _) in enumerate(queued, start=1) if item_id == job_id), 0)


def _set_job_state(job_id: str, **updates: Any) -> None:
    reanalysis_snapshot = None
    with jobs_lock:
        if job_id in jobs:
            jobs[job_id].update(updates)
            jobs[job_id]["updated_at"] = _utc_iso()
            if jobs[job_id].get("job_type") == "model_reanalysis":
                reanalysis_snapshot = dict(jobs[job_id])
    if reanalysis_snapshot is not None:
        _persist_reanalysis_status(job_id, reanalysis_snapshot)


def _job_status_payload(job_id: str, job: Dict[str, Any]) -> Dict[str, Any]:
    raw_progress = job.get("progress")
    if isinstance(raw_progress, (int, float)) and not isinstance(raw_progress, bool):
        progress_value: Any = float(raw_progress)
        progress_pct: Optional[int] = max(0, min(100, int(round(progress_value * 100))))
    else:
        progress_value = {"current": job.get("current", 0), "total": job.get("total", 0)}
        progress_pct = None

    active_count = analysis_slots.active
    capacity = _analysis_capacity()
    payload: Dict[str, Any] = {
        "job_id": job_id,
        "status": job["status"],
        "message": job["message"],
        "progress": progress_value,
        "current": job.get("current", 0),
        "total": job.get("total", 0),
        "logs": job.get("logs", []),
        "filename": job.get("filename"),
        "queue_position": _queue_position(job_id),
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "updated_at": job.get("updated_at"),
        "worker_limit": capacity,
        "active_workers": active_count,
        "active_analysis": active_count,
        "analysis_capacity": capacity,
    }
    if progress_pct is not None:
        payload["progress_pct"] = progress_pct
    if job.get("is_diff_recompute"):
        payload["is_diff_recompute"] = True
        payload["diff_id"] = job.get("diff_id")
        payload["precision_mode"] = job.get("precision_mode")
        payload["decimal_places"] = job.get("decimal_places")
        payload["align_centroids"] = job.get("align_centroids")
    if job.get("recompute_result") is not None:
        payload["recompute_result"] = job["recompute_result"]
    if job.get("queue_wait_ms") is not None:
        payload["queue_wait_ms"] = job["queue_wait_ms"]
    if job.get("error"):
        payload["error"] = job["error"]
    if "experimental_shadow_analysis" in job:
        payload["experimental_shadow_analysis"] = dict(job["experimental_shadow_analysis"])
    return payload


def _write_experimental_shadow_status(output_dir: str, payload: Dict[str, Any]) -> None:
    shadow_dir = os.path.join(output_dir, "_experimental_shadow")
    os.makedirs(shadow_dir, exist_ok=True)
    status_path = os.path.join(shadow_dir, "shadow_status.json")
    temporary = f"{status_path}.{uuid.uuid4().hex}.tmp"
    with open(temporary, "w", encoding="utf-8") as status_file:
        json.dump(payload, status_file, ensure_ascii=False, indent=2, default=str)
    os.replace(temporary, status_path)


def _set_experimental_shadow_state(
    job_id: str,
    output_dir: str,
    **updates: Any,
) -> Dict[str, Any]:
    with jobs_lock:
        job = jobs.get(job_id)
        if job is None:
            state = dict(updates)
        else:
            state = dict(job.get("experimental_shadow_analysis") or {})
            state.update(updates)
            state["updated_at"] = _utc_iso()
            job["experimental_shadow_analysis"] = state
    _write_experimental_shadow_status(output_dir, state)
    return state


def _run_experimental_shadow_job(
    job_id: str,
    step_path: str,
    output_dir: str,
    output_dir_name: str,
) -> None:
    acquired = False
    try:
        shadow_analysis_slots.acquire(
            lambda: EXPERIMENTAL_SHADOW_MAX_WORKERS,
            blocking=True,
        )
        acquired = True
        _set_experimental_shadow_state(
            job_id,
            output_dir,
            status="processing",
            started_at=_utc_iso(),
            message="Experimental Main shadow analysis is running in an isolated worker",
        )
        report_dir = os.path.join(output_dir, "_experimental_shadow")
        worker_result = _run_cad_annotation_worker(
            {
                "action": "experimental_shadow_analysis",
                "step_path": step_path,
                "output_dir": report_dir,
            },
            os.path.join(report_dir, "_worker"),
            timeout_seconds=EXPERIMENTAL_SHADOW_TIMEOUT_SECONDS,
        )
        _set_experimental_shadow_state(
            job_id,
            output_dir,
            status="completed",
            message="Experimental Main shadow analysis completed",
            completed_at=_utc_iso(),
            method=worker_result.get("method"),
            schema_version=worker_result.get("schema_version"),
            active_detectors=worker_result.get("active_detectors") or [],
            unified_intent_count=worker_result.get("unified_intent_count", 0),
            full_drawing_render_ready=worker_result.get("full_drawing_render_ready", False),
            report_url=_api_file_url(
                output_dir_name,
                "_experimental_shadow",
                "drawing_engine_report.json",
            ),
        )
    except BaseException as exc:
        _set_experimental_shadow_state(
            job_id,
            output_dir,
            status="error",
            message="Experimental Main shadow analysis failed without affecting the production drawing",
            error=str(exc),
            completed_at=_utc_iso(),
        )
    finally:
        if acquired:
            shadow_analysis_slots.release()


def _schedule_experimental_shadow_analysis(
    job_id: str,
    step_path: str,
    output_dir: str,
    output_dir_name: str,
) -> bool:
    if not EXPERIMENTAL_SHADOW_ANALYSIS_ENABLED:
        _set_experimental_shadow_state(
            job_id,
            output_dir,
            status="disabled",
            message="Set EXPERIMENTAL_SHADOW_ANALYSIS_ENABLED=1 to enable read-only analysis",
        )
        return False
    _set_experimental_shadow_state(
        job_id,
        output_dir,
        status="queued",
        message="Experimental Main shadow analysis queued",
        engine="DRAWING_CURRENT_FINAL",
    )
    shadow_analysis_executor.submit(
        _run_experimental_shadow_job,
        job_id,
        step_path,
        output_dir,
        output_dir_name,
    )
    return True


def _api_file_url(output_dir_name: str, *parts: str) -> str:
    return "/api/files/" + "/".join([output_dir_name, *parts])


def _add_if_exists(entry: dict, key: str, output_dir_name: str, output_dir: str, *parts: str):
    path = os.path.join(output_dir, *parts)
    if os.path.exists(path):
        entry[key] = _api_file_url(output_dir_name, *parts)


def _build_output_entry(output_dir_name: str, output_dir: str, base: str, stl_name: str) -> dict:
    entry = {}
    _add_if_exists(entry, "png", output_dir_name, output_dir, f"{base}.png")
    _add_if_exists(entry, "pdf", output_dir_name, output_dir, f"{base}.pdf")
    _add_if_exists(entry, "svg", output_dir_name, output_dir, f"{base}.svg")
    _add_if_exists(entry, "dxf", output_dir_name, output_dir, f"{base}.dxf")
    _add_if_exists(entry, "stl", output_dir_name, output_dir, "_parts", stl_name)
    _add_if_exists(entry, "front_pdf", output_dir_name, output_dir, f"{base}_front.pdf")
    _add_if_exists(entry, "back_pdf", output_dir_name, output_dir, f"{base}_back.pdf")
    _add_if_exists(entry, "top_pdf", output_dir_name, output_dir, f"{base}_top.pdf")
    _add_if_exists(entry, "right_pdf", output_dir_name, output_dir, f"{base}_right.pdf")
    _add_if_exists(entry, "left_pdf", output_dir_name, output_dir, f"{base}_left.pdf")
    _add_if_exists(entry, "front_svg", output_dir_name, output_dir, f"{base}_front.svg")
    _add_if_exists(entry, "back_svg", output_dir_name, output_dir, f"{base}_back.svg")
    _add_if_exists(entry, "top_svg", output_dir_name, output_dir, f"{base}_top.svg")
    _add_if_exists(entry, "right_svg", output_dir_name, output_dir, f"{base}_right.svg")
    _add_if_exists(entry, "left_svg", output_dir_name, output_dir, f"{base}_left.svg")
    _add_if_exists(entry, "features_pdf", output_dir_name, output_dir, f"{base}_features_view.pdf")
    _add_if_exists(entry, "features_svg", output_dir_name, output_dir, f"{base}_features_view.svg")
    _add_if_exists(entry, "features_json", output_dir_name, output_dir, f"{base}_feature_records.json")
    return entry


def build_parts_map(output_dir: str, output_dir_name: str) -> dict:
    """Build frontend file links for generated assembly and part drawings."""
    parts_map = {}
    parts_dir = os.path.join(output_dir, "_parts")
    part_prefixes = []
    if os.path.exists(parts_dir):
        part_prefixes = [
            os.path.splitext(filename)[0]
            for filename in os.listdir(parts_dir)
            if filename.lower().endswith(".stp") and filename != "_full_assembly.stp"
        ]

    for filename in os.listdir(output_dir):
        lower_name = filename.lower()
        if not lower_name.endswith((".png", ".pdf", ".svg", ".dxf")):
            continue

        base = os.path.splitext(filename)[0]
        if base.endswith(("_front", "_back", "_top", "_right", "_left", "_features_view")):
            continue

        if base.endswith("_assembly"):
            parts_map["_full_assembly"] = _build_output_entry(
                output_dir_name, output_dir, base, "_full_assembly.stl"
            )
            continue

        for part_prefix in part_prefixes:
            if base.endswith(f"_{part_prefix}"):
                parts_map[part_prefix] = _build_output_entry(
                    output_dir_name, output_dir, base, f"{part_prefix}.stl"
                )
                break

    # Older analysis runs may contain valid STEP/STL parts without generating
    # one root-level drawing file per part.  Keep those parts selectable in the
    # current UI instead of requiring a historical drawing basename.
    for part_prefix in part_prefixes:
        if part_prefix not in parts_map:
            parts_map[part_prefix] = _build_output_entry(
                output_dir_name,
                output_dir,
                part_prefix,
                f"{part_prefix}.stl",
            )

    if "_full_assembly" not in parts_map and os.path.exists(
        os.path.join(parts_dir, "_full_assembly.stl")
    ):
        parts_map["_full_assembly"] = _build_output_entry(
            output_dir_name,
            output_dir,
            "_full_assembly",
            "_full_assembly.stl",
        )

    return parts_map


def _safe_output_dir(model_id: str) -> str:
    if not model_id or model_id != os.path.basename(model_id):
        raise HTTPException(status_code=400, detail="Invalid model_id")

    output_dir = os.path.abspath(os.path.join(OUTPUT_DIR, model_id))
    output_root = os.path.abspath(OUTPUT_DIR)
    if os.path.commonpath([output_root, output_dir]) != output_root:
        raise HTTPException(status_code=400, detail="Invalid model_id")
    if not os.path.isdir(output_dir):
        raise HTTPException(status_code=404, detail="Model output not found")
    return output_dir


def _safe_part_id(part_id: str) -> str:
    if not part_id or part_id != os.path.basename(part_id):
        raise HTTPException(status_code=400, detail="Invalid part_id")
    return part_id


def _view_urls(entry: dict) -> dict:
    views = {}
    for view_name in ("front", "back", "top", "right", "left"):
        view_entry = {}
        for ext in ("pdf", "svg"):
            key = f"{view_name}_{ext}"
            if key in entry:
                view_entry[ext] = entry[key]
        if view_entry:
            views[view_name] = view_entry
    return views


def _user_workspace(output_dir: str, user_id: str) -> str:
    """Return an isolated filesystem root for one engineer inside a model."""
    safe_user_id = str(uuid.UUID(user_id))
    path = os.path.abspath(os.path.join(output_dir, "_users", safe_user_id))
    if os.path.commonpath([os.path.abspath(output_dir), path]) != os.path.abspath(output_dir):
        raise HTTPException(status_code=400, detail="Invalid user workspace")
    return path


def _annotation_path(output_dir: str, part_id: str, user_id: Optional[str] = None) -> str:
    root = _user_workspace(output_dir, user_id) if user_id else output_dir
    return os.path.join(root, "_annotations", f"{part_id}_annotations.json")


from auto_2d_drawing.step_reader import load_step
from auto_2d_drawing.feature_extractor import FeatureExtractor
from auto_2d_drawing.feature_layer import build_feature_records
from auto_2d_drawing.canonical_features import (
    extract_canonical_features,
    normalize_canonical_feature_records,
)
from auto_2d_drawing.smart_annotation_engine import TemplateManager, SmartAnnotationEngine
from auto_2d_drawing.view_projector import ViewProjector
from auto_2d_drawing.tolerance.tolerance_decision_service import ToleranceDecisionService
from auto_2d_drawing.tolerance.iso_tolerance_table import lookup_iso_fit_deviation
from auto_2d_drawing.tolerance.case_base import FeatureCaseBase, ToleranceCase
from auto_2d_drawing.tolerance.engineer_case_ingestion import (
    EngineerCaseValidationError,
    EngineerConfirmedCaseService,
)
from auto_2d_drawing.tolerance.audit_visual_assets import ensure_model_preview

template_manager = TemplateManager()
case_base = FeatureCaseBase()
tolerance_service = ToleranceDecisionService(case_base=case_base)
engineer_case_service = EngineerConfirmedCaseService(case_base=case_base)


class ExternalTolerancePrediction(BaseModel):
    """One independently produced neural-model prediction for a drawing rule."""

    rule_id: str = Field(min_length=1)
    feature_id: Optional[str] = None
    predicted_mode: Literal[
        "FIT", "CUSTOM_SYMMETRIC", "CUSTOM_LIMITS", "GROOVE", "NONE"
    ] = "NONE"
    tolerance_config: Dict[str, Any] = Field(default_factory=dict)
    formatted_display: Optional[str] = None
    confidence: float = Field(ge=0.0, le=1.0)
    explanation: List[str] = Field(default_factory=list)
    input_features: Dict[str, Any] = Field(default_factory=dict)
    uncertainty: Dict[str, Any] = Field(default_factory=dict)
    warnings: List[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_tolerance_config(self):
        config = self.tolerance_config
        config_mode = config.get("mode") if config else None
        if self.predicted_mode == "NONE":
            if config_mode not in (None, "NONE"):
                raise ValueError("predicted_mode NONE requires tolerance_config.mode NONE")
            return self
        if not config:
            raise ValueError("tolerance_config is required when predicted_mode is not NONE")
        if config_mode != self.predicted_mode:
            raise ValueError("tolerance_config.mode must match predicted_mode")
        if self.predicted_mode == "FIT" and not str(config.get("fit_class") or "").strip():
            raise ValueError("FIT requires tolerance_config.fit_class")
        if self.predicted_mode == "CUSTOM_SYMMETRIC":
            dev = config.get("dev")
            if type(dev) not in (int, float) or not isfinite(float(dev)) or dev < 0:
                raise ValueError("CUSTOM_SYMMETRIC requires a non-negative numeric dev")
        if self.predicted_mode in {"CUSTOM_LIMITS", "GROOVE"}:
            upper = config.get("upper_dev")
            lower = config.get("lower_dev")
            if (
                type(upper) not in (int, float)
                or type(lower) not in (int, float)
                or not isfinite(float(upper))
                or not isfinite(float(lower))
            ):
                raise ValueError(f"{self.predicted_mode} requires numeric upper_dev and lower_dev")
            if lower > upper:
                raise ValueError("lower_dev cannot exceed upper_dev")
        return self


class ExternalTolerancePredictionSet(BaseModel):
    """Versioned prediction batch submitted by an external neural model."""

    schema_version: Literal["1.0"] = "1.0"
    provider: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    model_version: str = Field(min_length=1)
    model_artifact_id: Optional[str] = None
    request_id: Optional[str] = None
    training_data_scope: Optional[str] = None
    predictions: List[ExternalTolerancePrediction] = Field(min_length=1)
    metadata: Dict[str, Any] = Field(default_factory=dict)


class ExternalPredictionWriteResponse(BaseModel):
    status: Literal["ok"]
    model_id: str
    part_id: str
    source_type: Literal["EXTERNAL_NEURAL_MODEL"]
    provider: str
    model_name: str
    model_version: str
    prediction_count: int
    received_at_utc: datetime


class ExternalPredictionReadResponse(ExternalTolerancePredictionSet):
    status: Literal["ok"]
    source_type: Literal["EXTERNAL_NEURAL_MODEL"]
    model_id: str
    part_id: str
    received_at_utc: datetime
    predictions_by_rule: Dict[str, ExternalTolerancePrediction]


class ExternalPredictionDeleteResponse(BaseModel):
    status: Literal["ok"]
    model_id: str
    part_id: str


def _external_prediction_path(output_dir: str, part_id: str) -> str:
    directory = os.path.join(output_dir, "_external_tolerance_predictions")
    return os.path.join(directory, f"{part_id}.json")


def _load_external_prediction_set(output_dir: str, part_id: str) -> Optional[Dict[str, Any]]:
    path = _external_prediction_path(output_dir, part_id)
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    predictions = payload.get("predictions") or []
    payload["predictions_by_rule"] = {
        item["rule_id"]: item for item in predictions if item.get("rule_id")
    }
    return payload


def _authorize_external_prediction_api(x_api_key: Optional[str]) -> None:
    configured_key = os.environ.get("CAD_EXTERNAL_PREDICTION_API_KEY", "")
    provided_key = x_api_key if isinstance(x_api_key, str) else ""
    if configured_key and not secrets.compare_digest(provided_key, configured_key):
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")

from auto_2d_drawing.tolerance.dxf_tolerance_extractor import DxfToleranceExtractor
from auto_2d_drawing.tolerance.feature_inference_2d import FeatureInference2DEngine
import ezdxf
from ezdxf.addons.drawing import RenderContext, Frontend
from ezdxf.addons.drawing.svg import SVGBackend
from ezdxf.addons.drawing.layout import Page

dxf_extractor = DxfToleranceExtractor()

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TOLERANCE_DXF_DIR = os.path.abspath(os.environ.get(
    "CAD_TOLERANCE_DXF_DIR",
    r"D:\School\力致\力致_ref\temp_dxf_cache_ref",
))

DWG_INDEX_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "auto_2d_drawing", "tolerance", "data", "dwg_file_index.json"
)
SVG_CACHE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "auto_2d_drawing", "tolerance", "data", "svg_cache"
)
PDF_CACHE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "auto_2d_drawing", "tolerance", "data", "pdf_cache"
)
AUDIT_MODEL_CACHE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "auto_2d_drawing", "tolerance", "data", "audit_model_cache"
)
_debug_manifest_override = os.environ.get("CAD_TOLERANCE_DEBUG_MANIFEST")
TOLERANCE_DEBUG_MANIFEST_PATH = (
    os.path.abspath(_debug_manifest_override) if _debug_manifest_override else None
)
TOLERANCE_DEBUG_COMPONENT_ASSET_DIR = os.path.join(
    PROJECT_ROOT,
    "experimental_lab", "tolerance_extraction_audit", "experiments",
    "2026-10-07", "projection_pairing_v2",
)
os.makedirs(SVG_CACHE_DIR, exist_ok=True)
os.makedirs(PDF_CACHE_DIR, exist_ok=True)
os.makedirs(AUDIT_MODEL_CACHE_DIR, exist_ok=True)
TOLERANCE_VISUAL_CACHE_VERSION = "v3_cjk"
_tolerance_debug_cache: Dict[str, Any] = {
    "source_path": None,
    "mtime": None,
    "manifest": {},
    "cases": [],
}


def _resolve_latest_tolerance_debug_source() -> tuple[Optional[str], Dict[str, Any]]:
    """Resolve DEBUG to the newest deployed V1 rebuild, not a dated fixture."""
    if TOLERANCE_DEBUG_MANIFEST_PATH:
        return TOLERANCE_DEBUG_MANIFEST_PATH, {}

    experiments_root = os.path.join(
        PROJECT_ROOT, "experimental_lab", "tolerance_extraction_audit", "experiments"
    )
    deployments = []
    if os.path.isdir(experiments_root):
        for root, _dirs, files in os.walk(experiments_root):
            if "deployment_summary.json" not in files:
                continue
            summary_path = os.path.join(root, "deployment_summary.json")
            try:
                with open(summary_path, "r", encoding="utf-8") as handle:
                    summary = json.load(handle)
            except (OSError, ValueError):
                continue
            if str(summary.get("status") or "").upper() != "DEPLOYED":
                continue
            staging_path = os.path.join(root, "03_staging", "feature_case_base.json")
            if os.path.isfile(staging_path):
                deployments.append((os.path.getmtime(summary_path), staging_path, summary))
    if deployments:
        _mtime, source_path, summary = max(deployments, key=lambda item: item[0])
        return source_path, summary

    active_db = FeatureCaseBase.DEFAULT_DB_PATH
    return (active_db, {}) if os.path.isfile(active_db) else (None, {})


def _load_tolerance_debug_snapshot() -> tuple[Dict[str, Any], List[ToleranceCase]]:
    """Load the isolated latest experiment snapshot without mutating the case base."""
    source_path, deployment = _resolve_latest_tolerance_debug_source()
    if not source_path or not os.path.isfile(source_path):
        return {}, []
    mtime = os.path.getmtime(source_path)
    if (
        _tolerance_debug_cache["source_path"] != source_path
        or _tolerance_debug_cache["mtime"] != mtime
    ):
        with open(source_path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        cases = []
        if isinstance(payload, list):
            cases = [ToleranceCase(**item) for item in payload]
            manifest = {
                "algorithm": "TOLERANCE_EXTRACTOR_V1_FULL_DATABASE",
                "generated_at": deployment.get("finished_at_utc")
                or datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(),
                "source": os.path.relpath(source_path, PROJECT_ROOT),
                "deployment": deployment,
            }
        else:
            manifest = payload
            result_groups = manifest.get("runs") or manifest.get("boards") or []
            for result in result_groups:
                for item in result.get("cases") or []:
                    cases.append(ToleranceCase(**item))
        _tolerance_debug_cache.update({
            "source_path": source_path,
            "mtime": mtime,
            "manifest": manifest,
            "cases": cases,
        })
    return _tolerance_debug_cache["manifest"], _tolerance_debug_cache["cases"]

dwg_index = {}
if os.path.exists(DWG_INDEX_PATH):
    try:
        with open(DWG_INDEX_PATH, "r", encoding="utf-8") as f:
            dwg_index = json.load(f)
    except Exception as e:
        print(f"Failed to load dwg_file_index: {e}")

def lookup_drawing_paths(name: str):
    clean = os.path.splitext(name)[0].upper()
    indexed = None
    if clean in dwg_index:
        indexed = dict(dwg_index[clean])
    else:
        for k, v in dwg_index.items():
            if clean == k or clean in k or k in clean:
                indexed = dict(v)
                break

    resolved = indexed or {}
    mounted_dxf = os.path.join(TOLERANCE_DXF_DIR, f"{os.path.splitext(name)[0]}.dxf")
    if os.path.exists(mounted_dxf):
        resolved["dxf"] = mounted_dxf
    return resolved or None

def _add_tolerance_highlight(
    doc,
    msp,
    entity_handle: Optional[str],
    supporting_handles: Optional[List[str]] = None,
):
    if not entity_handle:
        return
    entity = doc.entitydb.get(entity_handle)
    if entity is None:
        return
    point = getattr(entity.dxf, "text_midpoint", None) or getattr(entity.dxf, "insert", None)
    if point is None:
        point = getattr(entity.dxf, "defpoint", None)
    if point is None:
        return
    try:
        from ezdxf import bbox as ezdxf_bbox
        ext = ezdxf_bbox.extents(msp)
        size = ext.size
        marker_size = max(float(size.x), float(size.y), 1.0) * 0.018
    except Exception:
        marker_size = 5.0
    msp.add_circle((point.x, point.y), marker_size, dxfattribs={"color": 1, "lineweight": 70})
    marker = msp.add_mtext(
        f"TOL [{entity_handle}]",
        dxfattribs={"char_height": marker_size * 0.55, "color": 1},
    )
    marker.set_location((point.x + marker_size, point.y + marker_size))

    for handle in supporting_handles or []:
        supporting = doc.entitydb.get(str(handle))
        if supporting is None:
            continue
        try:
            supporting.dxf.color = 30
            supporting.dxf.lineweight = 70
        except Exception:
            pass


def _add_uncertainty_overlay(
    msp,
    diagnostic: Optional[Dict[str, Any]],
    *,
    show_step_projection: bool = True,
    show_feature_footprints: bool = True,
    show_target_edges: bool = True,
    show_anchor: bool = True,
    show_links: bool = True,
) -> List[List[float]]:
    """Draw registered STEP HLR geometry, feature footprints, and the DXF anchor."""
    if not diagnostic:
        return []
    candidates = list(diagnostic.get("candidates") or [])
    visual_candidates = [
        item for item in candidates
        if ((item.get("geometry_verification") or {}).get("feature_localization") or {}).get("expected_dxf_point")
    ][:5]
    observed = diagnostic.get("observed_dxf_anchor")
    if not observed and visual_candidates:
        observed = (
            (visual_candidates[0].get("geometry_verification") or {})
            .get("feature_localization", {})
            .get("observed_dxf_anchor")
        )
    if not visual_candidates and not observed:
        return []
    try:
        from ezdxf import bbox as ezdxf_bbox
        extents = ezdxf_bbox.extents(msp)
        marker_size = max(float(extents.size.x), float(extents.size.y), 1.0) * 0.012
    except Exception:
        marker_size = 4.0

    registered = diagnostic.get("registered_step_projection") or {}
    for line in (registered.get("lines") or []) if show_step_projection else []:
        p1, p2 = line.get("p1"), line.get("p2")
        if not p1 or not p2:
            continue
        color = 0x3B82F6 if line.get("visibility") == "visible" else 0x1E40AF
        msp.add_line(
            tuple(p1[:2]),
            tuple(p2[:2]),
            dxfattribs={"true_color": 0x050505, "lineweight": 140},
        )
        msp.add_line(
            tuple(p1[:2]),
            tuple(p2[:2]),
            dxfattribs={"true_color": color, "lineweight": 80},
        )
    for circle in (registered.get("circles") or []) if show_step_projection else []:
        center, radius = circle.get("center"), float(circle.get("radius", 0.0) or 0.0)
        if not center or radius <= 0.0:
            continue
        color = 0x3B82F6 if circle.get("visibility") == "visible" else 0x1E40AF
        msp.add_circle(
            tuple(center[:2]),
            radius,
            dxfattribs={"true_color": 0x050505, "lineweight": 140},
        )
        msp.add_circle(
            tuple(center[:2]),
            radius,
            dxfattribs={"true_color": color, "lineweight": 80},
        )

    focus_points: List[List[float]] = []
    target_edges = (
        list((diagnostic.get("association") or {}).get("dimension_target_edges") or [])
        if show_target_edges
        else []
    )
    for edge_index, edge in enumerate(target_edges):
        points = list(edge.get("points") or [])
        center = edge.get("center")
        radius = float(edge.get("radius", 0.0) or 0.0)
        edge_color = 0xF97316
        if center and radius > 0.0:
            msp.add_circle(
                tuple(center[:2]),
                radius,
                dxfattribs={"true_color": 0x050505, "lineweight": 200},
            )
            msp.add_circle(
                tuple(center[:2]),
                radius,
                dxfattribs={"true_color": edge_color, "lineweight": 120},
            )
            focus_points.extend([
                [float(center[0]) - radius, float(center[1])],
                [float(center[0]) + radius, float(center[1])],
            ])
        elif len(points) >= 2:
            msp.add_lwpolyline(
                [tuple(point[:2]) for point in points],
                dxfattribs={"true_color": 0x050505, "lineweight": 200},
            )
            msp.add_lwpolyline(
                [tuple(point[:2]) for point in points],
                dxfattribs={"true_color": edge_color, "lineweight": 120},
            )
            focus_points.extend([list(points[0][:2]), list(points[-1][:2])])
        for reference in edge.get("definition_points") or []:
            point = reference.get("point")
            if not isinstance(point, (list, tuple)) or len(point) < 2:
                continue
            reference_xy = (float(point[0]), float(point[1]))
            focus_points.append([*reference_xy])
            msp.add_circle(
                reference_xy,
                marker_size * 0.38,
                dxfattribs={"true_color": edge_color, "lineweight": 70},
            )
        label_origin = None
        if center:
            label_origin = (float(center[0]) + radius, float(center[1]))
        elif points:
            label_origin = tuple(float(value) for value in points[0][:2])
        if label_origin:
            label = msp.add_mtext(
                f"TARGET EDGE E{edge_index + 1}",
                dxfattribs={"char_height": marker_size * 0.42, "true_color": edge_color},
            )
            label.set_location((label_origin[0] + marker_size * 0.5, label_origin[1]))
    if show_anchor and isinstance(observed, (list, tuple)) and len(observed) >= 2:
        observed_xy = (float(observed[0]), float(observed[1]))
        focus_points.append([*observed_xy])
        msp.add_circle(
            observed_xy,
            marker_size,
            dxfattribs={"true_color": 0x050505, "lineweight": 200},
        )
        msp.add_circle(observed_xy, marker_size, dxfattribs={"color": 4, "lineweight": 110})
        label = msp.add_mtext(
            "OBSERVED TOLERANCE ANCHOR",
            dxfattribs={"char_height": marker_size * 0.42, "color": 4},
        )
        label.set_location((observed_xy[0] + marker_size, observed_xy[1] - marker_size * 1.4))
    else:
        observed_xy = None

    colors = (0xFACC15, 0xA855F7, 0x22C55E, 0xF97316, 0xEF4444)
    for index, candidate in enumerate(visual_candidates if show_feature_footprints else []):
        geometry = candidate.get("geometry_verification") or {}
        localization = geometry.get("feature_localization") or {}
        expected = localization.get("expected_dxf_point")
        if not isinstance(expected, (list, tuple)) or len(expected) < 2:
            continue
        expected_xy = (float(expected[0]), float(expected[1]))
        focus_points.append([*expected_xy])
        color = colors[index % len(colors)]
        footprint = candidate.get("projected_feature_footprint") or {}
        footprint_points = list(footprint.get("points") or [])
        group_size = 40 if footprint.get("geometry_kind") in {"cylinder", "torus", "cone"} else 32
        if len(footprint_points) >= group_size:
            for offset in range(0, len(footprint_points), group_size):
                group = footprint_points[offset:offset + group_size]
                if len(group) >= 2:
                    msp.add_lwpolyline(
                        [tuple(point[:2]) for point in group],
                        close=True,
                        dxfattribs={"true_color": 0x050505, "lineweight": 180},
                    )
                    msp.add_lwpolyline(
                        [tuple(point[:2]) for point in group],
                        close=True,
                        dxfattribs={"true_color": color, "lineweight": 100},
                    )
        else:
            msp.add_circle(
                expected_xy,
                marker_size * 0.72,
                dxfattribs={"true_color": 0x050505, "lineweight": 180},
            )
            msp.add_circle(
                expected_xy,
                marker_size * 0.72,
                dxfattribs={"true_color": color, "lineweight": 100},
            )
        if show_links and observed_xy is not None:
            msp.add_line(
                observed_xy,
                expected_xy,
                dxfattribs={"true_color": 0x050505, "lineweight": 140},
            )
            msp.add_line(
                observed_xy,
                expected_xy,
                dxfattribs={"true_color": color, "lineweight": 70},
            )
        candidate_label = (
            f"C{index + 1} {candidate.get('feature_id', '?')}."
            f"{candidate.get('nominal_field', '?')} "
            f"score={float(geometry.get('score', 0.0) or 0.0):.2f}"
        )
        label = msp.add_mtext(
            candidate_label,
            dxfattribs={"char_height": marker_size * 0.42, "true_color": color},
        )
        label.set_location((expected_xy[0] + marker_size, expected_xy[1] + marker_size * (0.8 + index * 0.5)))
    return focus_points


def _focus_box_for_highlight(doc, msp, handles: List[str], points: List[List[float]]):
    """Build a useful zoom window around the selected tolerance and geometry."""
    try:
        from ezdxf import bbox as ezdxf_bbox
        from ezdxf.math import BoundingBox2d

        coordinates = [
            (float(point[0]), float(point[1]))
            for point in points
            if isinstance(point, (list, tuple)) and len(point) >= 2
        ]
        if any(abs(x) > 1e-9 or abs(y) > 1e-9 for x, y in coordinates):
            # Many native diameter/radius dimensions store unused definition
            # points as (0, 0).  Including those placeholders would zoom out to
            # the drawing origin instead of the actual tolerance.
            coordinates = [(x, y) for x, y in coordinates if abs(x) > 1e-9 or abs(y) > 1e-9]
        entities = [doc.entitydb.get(str(handle)) for handle in handles]
        entities = [
            entity for entity in entities
            if entity is not None and entity.dxftype() not in {"DIMENSION", "LEADER", "MLEADER"}
        ]
        if entities:
            target_extents = ezdxf_bbox.extents(entities)
            if target_extents.has_data:
                coordinates.extend([
                    (float(target_extents.extmin.x), float(target_extents.extmin.y)),
                    (float(target_extents.extmax.x), float(target_extents.extmax.y)),
                ])
        if not coordinates:
            return None
        drawing_extents = ezdxf_bbox.extents(msp)
        drawing_span = max(float(drawing_extents.size.x), float(drawing_extents.size.y), 1.0)
        xs = [point[0] for point in coordinates]
        ys = [point[1] for point in coordinates]
        target_span = max(max(xs) - min(xs), max(ys) - min(ys), drawing_span * 0.035)
        padding = max(target_span * 0.8, drawing_span * 0.025)
        return BoundingBox2d([
            (min(xs) - padding, min(ys) - padding),
            (max(xs) + padding, max(ys) + padding),
        ])
    except Exception:
        return None


def _modelspace_render_box(msp, padding_ratio: float = 0.015):
    """Use DXF geometry extents to reject exploded renderer-only text bounds."""
    try:
        from ezdxf import bbox as ezdxf_bbox
        from ezdxf.math import BoundingBox2d

        extents = ezdxf_bbox.extents(msp)
        if not extents.has_data:
            return None
        xmin, ymin = float(extents.extmin.x), float(extents.extmin.y)
        xmax, ymax = float(extents.extmax.x), float(extents.extmax.y)
        span = max(xmax - xmin, ymax - ymin, 1.0)
        padding = span * max(0.0, float(padding_ratio))
        return BoundingBox2d([(xmin - padding, ymin - padding), (xmax + padding, ymax + padding)])
    except Exception:
        return None


def render_dxf_to_svg_cached(
    dxf_path: str,
    model_name: str,
    highlight_handle: Optional[str] = None,
    supporting_handles: Optional[List[str]] = None,
    focus_points: Optional[List[List[float]]] = None,
    focus: bool = False,
    diagnostic: Optional[Dict[str, Any]] = None,
    show_step_projection: bool = True,
    show_feature_footprints: bool = True,
    show_target_edges: bool = True,
    show_anchor: bool = True,
    show_links: bool = True,
) -> Optional[str]:
    if not dxf_path or not os.path.exists(dxf_path):
        return None
    cache_file = os.path.join(
        SVG_CACHE_DIR,
        f"{model_name}_{TOLERANCE_VISUAL_CACHE_VERSION}.svg",
    )
    if not highlight_handle and os.path.exists(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                return f.read()
        except Exception:
            pass
    try:
        from drawing_v3_aag.engine.cjk_dxf_font_fix import (
            normalize_dxf_doc_for_cjk_render,
        )

        doc = ezdxf.readfile(dxf_path)
        normalize_dxf_doc_for_cjk_render(doc)
        msp = doc.modelspace()
        if show_anchor:
            _add_tolerance_highlight(doc, msp, highlight_handle, supporting_handles)
        diagnostic_points = _add_uncertainty_overlay(
            msp,
            diagnostic,
            show_step_projection=show_step_projection,
            show_feature_footprints=show_feature_footprints,
            show_target_edges=show_target_edges,
            show_anchor=show_anchor,
            show_links=show_links,
        )
        ctx = RenderContext(doc)
        backend = SVGBackend()
        frontend = Frontend(ctx, backend)
        frontend.draw_layout(msp)
        page = Page.from_dxf_layout(msp)
        render_box = _modelspace_render_box(msp)
        if focus and highlight_handle:
            focused_box = _focus_box_for_highlight(
                doc,
                msp,
                [highlight_handle, *(supporting_handles or [])],
                [*(focus_points or []), *diagnostic_points],
            )
            if focused_box is not None:
                render_box = focused_box
        svg_str = backend.get_string(page, render_box=render_box)
        if not highlight_handle:
            with open(cache_file, "w", encoding="utf-8") as f:
                f.write(svg_str)
        return svg_str
    except Exception as e:
        print(f"Error rendering DXF {dxf_path} to SVG: {e}")
        return None


def render_dxf_to_pdf_cached(dxf_path: str, model_name: str) -> Optional[str]:
    if not dxf_path or not os.path.exists(dxf_path):
        return None
    cache_file = os.path.join(
        PDF_CACHE_DIR,
        f"{model_name}_{TOLERANCE_VISUAL_CACHE_VERSION}.pdf",
    )
    if os.path.exists(cache_file):
        return cache_file
    try:
        # Matplotlib's DXF renderer can hang indefinitely on some large company
        # drawings.  Reuse the already-tested SVG renderer and convert the
        # vector output with svglib/reportlab instead.
        svg_file = os.path.join(
            SVG_CACHE_DIR,
            f"{model_name}_{TOLERANCE_VISUAL_CACHE_VERSION}.svg",
        )
        if not os.path.exists(svg_file):
            if not render_dxf_to_svg_cached(dxf_path, model_name):
                return None
        from svglib.svglib import svg2rlg
        from reportlab.graphics import renderPDF
        drawing = svg2rlg(svg_file)
        if drawing is None:
            return None
        renderPDF.drawToFile(drawing, cache_file)
        return cache_file if os.path.exists(cache_file) else None
    except Exception as e:
        print(f"Error rendering PDF {dxf_path}: {e}")
        return None


@app.get("/api/tolerance/stats")
def get_tolerance_stats():
    """取得歷史特徵案例庫統計資料"""
    try:
        from collections import Counter
        total_cases = len(case_base.cases)
        roles = Counter()
        series_cnt = Counter()
        drawings = set()
        verification = Counter()
        feature_linkage = Counter()

        for c in case_base.cases:
            roles[c.inferred_role] += 1
            verification[c.effective_verification_status()] += 1
            metadata = c.source_metadata or {}
            feature_linkage[
                "FEATURE_LINKED" if metadata.get("feature_identity_verified") else "UNRESOLVED_FEATURE"
            ] += 1
            src = c.evidence_source or "UNKNOWN"
            drawings.add(src)
            family = (
                (c.source_metadata or {}).get("product_family")
                or FeatureCaseBase.infer_product_family(
                    (c.source_metadata or {}).get("drawing_file") or c.evidence_source
                )
            )
            if family:
                series_cnt[family] += 1

        return {
            "status": "ok",
            "total_cases": total_cases,
            "total_drawings": len(drawings),
            "roles": dict(roles.most_common()),
            "verification": dict(verification.most_common()),
            "feature_linkage": dict(feature_linkage),
            "retrieval_eligible_cases": sum(1 for c in case_base.cases if c.is_retrieval_eligible()),
            "verified_extraction_cases": sum(1 for c in case_base.cases if c.is_verified_extraction()),
            "top_series": dict(series_cnt.most_common(20))
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/tolerance/cases")
def list_tolerance_cases(
    category: Optional[str] = None,
    quality: Optional[str] = None,
    product_family: Optional[str] = None,
    search: Optional[str] = None,
    page: int = 1,
    page_size: int = 36,
    group_by_drawing: bool = False,
    group_by_family: bool = False,
):
    """
    取得歷史特徵案例庫詳細案例清單，支援分頁、分類篩選與關鍵字搜尋
    """
    try:
        case_list = []
        for c in case_base.cases:
            metadata = c.source_metadata or {}
            case_family = str(
                metadata.get("product_family")
                or FeatureCaseBase.infer_product_family(
                    metadata.get("drawing_file") or c.evidence_source
                )
                or "UNCLASSIFIED"
            ).upper()
            if product_family and case_family != str(product_family).strip().upper():
                continue
            if category and category.upper() != "ALL":
                cat_u = category.upper()
                r_u = c.inferred_role.upper()
                f_u = c.feature_type.upper()
                p_u = c.part_type.upper()

                if cat_u == "BEARING_FIT":
                    if not any(k in r_u for k in ("BEARING", "CYLINDER", "PIN", "JOURNAL")):
                        continue
                elif cat_u == "GROOVE_CHAMFER":
                    if not any(k in r_u for k in ("GROOVE", "PILOT", "FILLET", "ROUND", "CHAMFER")):
                        continue
                elif cat_u == "OVERALL_LENGTH":
                    if not any(k in r_u for k in ("OVERALL", "SHOULDER", "LENGTH")):
                        continue
                elif cat_u == "PRESS_FIT":
                    if not any(k in r_u for k in ("PRESS", "HUB", "BORE")):
                        continue
                elif cat_u == "GENERAL_LINEAR":
                    if "GENERAL" not in r_u and "LINEAR" not in r_u:
                        continue
                else:
                    if cat_u not in (p_u, r_u, f_u):
                        continue

            quality_u = str(quality or "ALL").strip().upper()
            verified_extraction = c.is_verified_extraction()
            if quality_u in {"VERIFIED", "CORRECT", "VERIFIED_EXTRACTION"}:
                if not verified_extraction:
                    continue
            elif quality_u in {"UNVERIFIED", "NEEDS_REVIEW"}:
                if verified_extraction:
                    continue

            d = c.to_dict()
            d["verification_status"] = c.effective_verification_status()
            d["retrieval_eligible"] = c.is_retrieval_eligible()
            d["feature_identity_verified"] = bool((c.source_metadata or {}).get("feature_identity_verified"))
            d["verified_extraction"] = verified_extraction
            d["candidate_feature_types"] = list((c.source_metadata or {}).get("candidate_feature_types") or [])
            d["feature_inference_2d"] = dict((c.source_metadata or {}).get("feature_inference_2d") or {})
            d["product_family"] = case_family

            t_cfg = c.tolerance_config or {}
            mode = t_cfg.get("mode", "FIT")
            fit_cls = t_cfg.get("fit_class")
            u_dev = t_cfg.get("upper_dev", 0.0)
            l_dev = t_cfg.get("lower_dev", 0.0)
            dev = t_cfg.get("dev", 0.05)
            nom_dims = c.nominal_dimensions or {}
            dia = nom_dims.get("diameter", nom_dims.get("groove_diameter", 0.0))
            length = nom_dims.get("length", nom_dims.get("groove_width", 0.0))

            if mode == "FIT" and fit_cls:
                if u_dev == 0.0 and l_dev == 0.0:
                    u_dev, l_dev = lookup_iso_fit_deviation(dia if dia > 0 else 3.0, fit_cls, is_hole=t_cfg.get("is_hole", False))
                fmt_tol = f"{fit_cls} ({u_dev:+.3f} / {l_dev:+.3f} mm)"
            elif mode == "GROOVE":
                fmt_tol = f"(+{u_dev:.3f} / {l_dev:.3f} mm)"
            elif mode == "CUSTOM_SYMMETRIC":
                fmt_tol = f"±{dev:.2f} mm"
            elif mode == "CUSTOM_LIMITS":
                fmt_tol = f"(+{u_dev:.3f} / {l_dev:.3f} mm)"
            else:
                fmt_tol = "未注公差 (ISO 2768-m)"

            d["formatted_tolerance"] = fmt_tol

            src = c.evidence_source or "UNKNOWN"
            model_name = src
            if model_name.endswith(".dxf") or model_name.endswith(".stp") or model_name.endswith(".step"):
                model_name = os.path.splitext(model_name)[0]
            d["model_name"] = model_name

            dim_summary_parts = []
            if dia > 0:
                dim_summary_parts.append(f"Φ{dia:.2f} mm")
            if length > 0:
                dim_summary_parts.append(f"長度 {length:.2f} mm")
            for k_dim, v_dim in nom_dims.items():
                if k_dim not in ("diameter", "groove_diameter", "length", "groove_width", "radius"):
                    dim_summary_parts.append(f"{k_dim}: {v_dim}")
            d["dim_summary"] = " × ".join(dim_summary_parts) if dim_summary_parts else "一般幾何"

            prev_url = None
            if os.path.exists(OUTPUT_DIR):
                m_clean = model_name.lower().replace("-", "").replace("_", "")
                for out_name in os.listdir(OUTPUT_DIR):
                    o_clean = out_name.lower().replace("-", "").replace("_", "")
                    if (m_clean in o_clean or o_clean in m_clean) and len(m_clean) > 3:
                        out_folder = os.path.join(OUTPUT_DIR, out_name)
                        if os.path.isdir(out_folder):
                            # Try png first
                            for p_f in os.listdir(out_folder):
                                if p_f.lower().endswith(".png") and not p_f.startswith("."):
                                    prev_url = f"/api/files/{out_name}/{p_f}"
                                    break
                            # Then try svg
                            if not prev_url:
                                for p_f in os.listdir(out_folder):
                                    if p_f.lower().endswith(".svg") and not p_f.startswith("."):
                                        prev_url = f"/api/files/{out_name}/{p_f}"
                                        break
                            if prev_url:
                                break

            paths_info = lookup_drawing_paths(model_name)
            has_dwg = bool(paths_info and paths_info.get("dwg"))
            has_dxf = bool(paths_info and paths_info.get("dxf"))
            d["has_dwg"] = has_dwg
            d["has_dxf"] = has_dxf
            if not prev_url and has_dxf:
                prev_url = f"/api/tolerance/drawing-svg/{model_name}"
            d["preview_image_url"] = prev_url
            d["svg_url"] = f"/api/tolerance/drawing-svg/{model_name}" if has_dxf else prev_url
            d["pdf_url"] = f"/api/tolerance/drawing-pdf/{model_name}" if has_dxf else None
            d["details_url"] = f"/api/tolerance/drawing-details/{model_name}"

            if search:
                s_lower = search.lower().strip()
                text_blob = f"{c.case_id} {model_name} {case_family} {c.part_type} {c.feature_type} {c.inferred_role} {fmt_tol} {d['dim_summary']} {c.description} {c.evidence_source}".lower()
                if s_lower not in text_blob:
                    continue

            case_list.append(d)

        evidence_count = len(case_list)
        if group_by_family:
            grouped = {}
            for item in case_list:
                key = item.get("product_family") or "UNCLASSIFIED"
                if key not in grouped:
                    representative = dict(item)
                    representative["folder_name"] = key
                    representative["family_case_count"] = 0
                    representative["family_verified_count"] = 0
                    representative["family_eligible_count"] = 0
                    representative["family_drawing_names"] = []
                    grouped[key] = representative
                aggregate = grouped[key]
                aggregate["family_case_count"] += 1
                aggregate["family_verified_count"] += int(bool(item.get("verified_extraction")))
                aggregate["family_eligible_count"] += int(bool(item.get("retrieval_eligible")))
                drawing_names = aggregate["family_drawing_names"]
                drawing_name = item.get("model_name")
                if drawing_name and drawing_name not in drawing_names:
                    drawing_names.append(drawing_name)
            for aggregate in grouped.values():
                aggregate["family_drawing_count"] = len(aggregate["family_drawing_names"])
            case_list = sorted(grouped.values(), key=lambda item: item["folder_name"])
        elif group_by_drawing:
            grouped = {}
            for item in case_list:
                key = item["model_name"].lower()
                if key not in grouped:
                    representative = dict(item)
                    representative["drawing_case_count"] = 0
                    representative["drawing_verified_count"] = 0
                    representative["drawing_eligible_count"] = 0
                    representative["drawing_verified_extraction_count"] = 0
                    representative["drawing_feature_types"] = []
                    grouped[key] = representative
                aggregate = grouped[key]
                aggregate["drawing_case_count"] += 1
                aggregate["drawing_verified_count"] += int(bool(item.get("feature_identity_verified")))
                aggregate["drawing_eligible_count"] += int(bool(item.get("retrieval_eligible")))
                aggregate["drawing_verified_extraction_count"] += int(bool(item.get("verified_extraction")))
                feature_types = aggregate["drawing_feature_types"]
                for feature_type in ([item.get("feature_type")] if item.get("feature_identity_verified") else item.get("candidate_feature_types", [])):
                    if feature_type and feature_type not in feature_types:
                        feature_types.append(feature_type)
            case_list = list(grouped.values())

        total_filtered = len(case_list)
        import math
        if page_size > 0:
            total_pages = math.ceil(total_filtered / page_size) if total_filtered > 0 else 1
            curr_page = max(1, min(page, total_pages))
            start_idx = (curr_page - 1) * page_size
            end_idx = start_idx + page_size
            paged_cases = case_list[start_idx:end_idx]
        else:
            total_pages = 1
            curr_page = 1
            paged_cases = case_list

        return {
            "status": "ok",
            "total_count": total_filtered,
            "evidence_count": evidence_count,
            "all_cases_count": len(case_base.cases),
            "group_by_drawing": group_by_drawing,
            "group_by_family": group_by_family,
            "product_family": product_family,
            "page": curr_page,
            "page_size": page_size,
            "total_pages": total_pages,
            "cases": paged_cases
        }
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/tolerance/debug/cases")
def list_tolerance_debug_cases(search: Optional[str] = None):
    """Return only the newest isolated Canonical experiment results."""
    manifest, debug_cases = _load_tolerance_debug_snapshot()
    runs = list(manifest.get("runs") or [])
    if runs:
        rows = []
        for run in runs:
            component_name = str(run.get("component_name") or "")
            drawing_name = str(run.get("drawing") or "")
            drawing_model_name = os.path.splitext(os.path.basename(drawing_name))[0]
            if not component_name or not drawing_model_name:
                continue
            if search:
                search_blob = " ".join([
                    component_name,
                    drawing_name,
                    str(run.get("status") or ""),
                    *[str(value or "") for value in run.get("feature_ids") or []],
                ]).lower()
                if search.strip().lower() not in search_blob:
                    continue
            plausible_count = int(run.get("plausible_dimension_count") or 0)
            verified_count = int(run.get("verified_case_count") or 0)
            rows.append({
                "model_name": component_name,
                "drawing_model_name": drawing_model_name,
                "product_family": "AL0W",
                "drawing_case_count": plausible_count,
                "drawing_verified_extraction_count": verified_count,
                "verified_extraction": verified_count > 0,
                "preview_image_url": (
                    f"/api/tolerance/debug/component-asset/{component_name}/model.png"
                ),
                "svg_url": f"/api/tolerance/drawing-svg/{drawing_model_name}",
                "pdf_url": f"/api/tolerance/drawing-pdf/{drawing_model_name}",
                "details_url": (
                    f"/api/tolerance/debug/component-details/{component_name}"
                ),
                "debug_snapshot": True,
                "debug_status": run.get("status"),
                "debug_algorithm": manifest.get("algorithm"),
                "debug_generated_at": manifest.get("generated_at"),
            })
        return {
            "status": "ok",
            "debug_snapshot": True,
            "algorithm": manifest.get("algorithm"),
            "generated_at": manifest.get("generated_at"),
            "total_count": len(rows),
            "evidence_count": sum(
                int(run.get("plausible_dimension_count") or 0) for run in runs
            ),
            "verified_count": len(debug_cases),
            "page": 1,
            "page_size": len(rows),
            "total_pages": 1,
            "cases": rows,
        }

    cases_by_drawing: Dict[str, List[ToleranceCase]] = {}
    for case in debug_cases:
        metadata = case.source_metadata or {}
        drawing = str(metadata.get("drawing_file") or case.evidence_source or "")
        model_name = os.path.splitext(os.path.basename(drawing))[0]
        if not model_name:
            continue
        if search:
            search_blob = " ".join([
                model_name,
                case.case_id,
                str(metadata.get("matched_feature_id") or ""),
                case.feature_type,
                case.inferred_role,
            ]).lower()
            if search.strip().lower() not in search_blob:
                continue
        cases_by_drawing.setdefault(model_name, []).append(case)

    rows = []
    for model_name, cases in sorted(cases_by_drawing.items()):
        rows.append({
            "model_name": model_name,
            "product_family": FeatureCaseBase.infer_product_family(model_name) or "DEBUG",
            "drawing_case_count": len(cases),
            "drawing_verified_extraction_count": sum(
                1 for case in cases
                if case.effective_verification_status() in {"AUTO_VERIFIED", "ENGINEER_VERIFIED"}
            ),
            "verified_extraction": all(
                case.effective_verification_status() in {"AUTO_VERIFIED", "ENGINEER_VERIFIED"}
                for case in cases
            ),
            "preview_image_url": f"/api/tolerance/drawing-svg/{model_name}",
            "svg_url": f"/api/tolerance/drawing-svg/{model_name}",
            "pdf_url": f"/api/tolerance/drawing-pdf/{model_name}",
            "details_url": f"/api/tolerance/drawing-details/{model_name}?debug=true",
            "debug_snapshot": True,
            "debug_algorithm": manifest.get("algorithm"),
            "debug_generated_at": manifest.get("generated_at"),
        })
    return {
        "status": "ok",
        "debug_snapshot": True,
        "algorithm": manifest.get("algorithm"),
        "generated_at": manifest.get("generated_at"),
        "total_count": len(rows),
        "evidence_count": len(debug_cases),
        "verified_count": sum(
            1 for case in debug_cases
            if case.effective_verification_status() in {"AUTO_VERIFIED", "ENGINEER_VERIFIED"}
        ),
        "page": 1,
        "page_size": len(rows),
        "total_pages": 1,
        "cases": rows,
    }


def _find_tolerance_debug_run(component_name: str) -> Optional[Dict[str, Any]]:
    manifest, _cases = _load_tolerance_debug_snapshot()
    return next(
        (
            run for run in manifest.get("runs") or []
            if str(run.get("component_name") or "") == component_name
        ),
        None,
    )


def _find_tolerance_debug_diagnostic(
    component_name: str,
    entity_handle: str,
) -> Optional[Dict[str, Any]]:
    run = _find_tolerance_debug_run(component_name)
    if run is None:
        return None
    diagnostic = next(
        (
            item for item in run.get("dimension_diagnostics") or []
            if str(item.get("entity_handle") or "") == str(entity_handle or "")
        ),
        None,
    )
    if diagnostic is None:
        return None
    result = dict(diagnostic)
    overlay_id = str(result.get("registered_step_projection_id") or "")
    if overlay_id:
        result["registered_step_projection"] = (
            (run.get("projection_overlays") or {}).get(overlay_id)
        )
    return result


@app.get("/api/tolerance/debug/component-details/{component_name}")
def get_tolerance_debug_component_details(component_name: str):
    run = _find_tolerance_debug_run(component_name)
    if run is None:
        raise HTTPException(status_code=404, detail="DEBUG component result not found")
    drawing_model_name = os.path.splitext(str(run.get("drawing") or ""))[0]
    result = get_drawing_details(drawing_model_name, debug=True)
    debug_handles = {
        str(handle) for handle in run.get("dimension_handles") or [] if str(handle)
    }
    if debug_handles:
        result["tolerances"] = [
            item for item in result.get("tolerances") or []
            if str(item.get("entity_handle") or "") in debug_handles
        ]
        result["total_dimensions_count"] = int(
            run.get("plausible_dimension_count") or len(debug_handles)
        )
        result["total_tolerances_count"] = len(result["tolerances"])
    model_preview_url = (
        f"/api/tolerance/debug/component-asset/{component_name}/model.png"
    )
    model_download_url = (
        f"/api/tolerance/debug/component-asset/{component_name}/model.stl"
    )
    for item in result.get("tolerances") or []:
        diagnostic = _find_tolerance_debug_diagnostic(
            component_name,
            str(item.get("entity_handle") or ""),
        )
        candidates = list((diagnostic or {}).get("candidates") or [])
        best_candidate_geometry = next(
            (
                candidate.get("geometry_verification")
                for candidate in candidates
                if candidate.get("geometry_verification")
            ),
            None,
        )
        item.update({
            "model_available": True,
            "source_model_name": component_name,
            "model_preview_url": model_preview_url,
            "model_download_url": model_download_url,
            "model_asset_type": "STL",
            "uncertainty_diagnostic": diagnostic,
            "diagnostic_candidates": candidates,
            "debug_component_name": component_name,
        })
        if not item.get("geometry_verification") and best_candidate_geometry:
            item["geometry_verification"] = best_candidate_geometry
    result.update({
        "model_name": component_name,
        "drawing_model_name": drawing_model_name,
        "debug_status": run.get("status"),
        "debug_plausible_dimension_count": int(
            run.get("plausible_dimension_count") or 0
        ),
        "debug_verified_case_count": int(run.get("verified_case_count") or 0),
        "debug_verification_stats": run.get("verification_stats") or {},
    })
    return result


@app.get("/api/tolerance/debug/component-asset/{component_name}/{asset_name}")
def get_tolerance_debug_component_asset(component_name: str, asset_name: str):
    if _find_tolerance_debug_run(component_name) is None:
        raise HTTPException(status_code=404, detail="DEBUG component result not found")
    allowed_assets = {
        "model.png": ("01_original_step_component.png", "image/png"),
        "model.stl": ("01_original_step_component.stl", "model/stl"),
        "review.png": ("00_review_board.png", "image/png"),
    }
    asset = allowed_assets.get(asset_name)
    if asset is None:
        raise HTTPException(status_code=404, detail="DEBUG component asset not found")
    component_dir = os.path.abspath(
        os.path.join(TOLERANCE_DEBUG_COMPONENT_ASSET_DIR, component_name)
    )
    asset_root = os.path.abspath(TOLERANCE_DEBUG_COMPONENT_ASSET_DIR)
    if os.path.commonpath([asset_root, component_dir]) != asset_root:
        raise HTTPException(status_code=400, detail="Invalid DEBUG component name")
    asset_path = os.path.join(component_dir, asset[0])
    if not os.path.isfile(asset_path):
        raise HTTPException(status_code=404, detail="DEBUG component asset unavailable")
    return FileResponse(asset_path, media_type=asset[1], filename=None)


def _find_tolerance_case(case_id: str) -> Optional[ToleranceCase]:
    case = next((case for case in case_base.cases if case.case_id == case_id), None)
    if case is not None:
        return case
    _manifest, debug_cases = _load_tolerance_debug_snapshot()
    return next((case for case in debug_cases if case.case_id == case_id), None)


def _audit_model_links(case: ToleranceCase) -> Dict[str, Any]:
    metadata = case.source_metadata or {}
    step_path = str(metadata.get("step_path") or "")
    available = bool(step_path and os.path.isfile(step_path))
    return {
        "model_available": available,
        "source_model_name": os.path.basename(step_path) if available else None,
        "model_preview_url": (
            f"/api/tolerance/audit/model-preview/{case.case_id}.png" if available else None
        ),
        "model_download_url": (
            f"/api/tolerance/audit/source-step/{case.case_id}" if available else None
        ),
    }


@app.get("/api/tolerance/drawing-svg/{model_name}")
def get_drawing_svg(
    model_name: str,
    highlight: Optional[str] = None,
    case_id: Optional[str] = None,
    focus: bool = False,
    debug_component: Optional[str] = None,
    show_step_projection: bool = True,
    show_feature_footprints: bool = True,
    show_target_edges: bool = True,
    show_anchor: bool = True,
    show_links: bool = True,
):
    """
    動態生成或讀取 DXF 轉出的高解析向量 SVG 圖面
    """
    clean_name = os.path.splitext(model_name)[0]
    paths = lookup_drawing_paths(clean_name)
    dxf_path = paths.get("dxf") if paths else None

    if not dxf_path or not os.path.exists(dxf_path):
        candidate = os.path.join(r"D:\School\力致\力致_ref\temp_dxf_cache_ref", f"{clean_name}.dxf")
        if os.path.exists(candidate):
            dxf_path = candidate

    if not dxf_path or not os.path.exists(dxf_path):
        raise HTTPException(status_code=404, detail=f"DXF file for {model_name} not found")

    supporting_handles: List[str] = []
    focus_points: List[List[float]] = []
    diagnostic = None
    if case_id:
        case = _find_tolerance_case(case_id)
        if case is not None:
            metadata = case.source_metadata or {}
            highlight = str(metadata.get("entity_handle") or highlight or "") or None
            verification = metadata.get("geometry_verification") or {}
            association = verification.get("association") or {}
            supporting_handles = [
                str(handle)
                for handle in (
                    association.get("attached_geometry_handles")
                    or metadata.get("supporting_entity_handles")
                    or []
                )
            ]
            focus_points = [
                list(value[:2])
                for value in (metadata.get("points") or {}).values()
                if isinstance(value, (list, tuple)) and len(value) >= 2
            ]
    if debug_component and highlight:
        diagnostic = _find_tolerance_debug_diagnostic(debug_component, highlight)
        for candidate in (diagnostic or {}).get("candidates") or []:
            geometry = candidate.get("geometry_verification") or {}
            association = geometry.get("association") or {}
            supporting_handles.extend(
                str(handle) for handle in association.get("attached_geometry_handles") or []
            )
    svg_str = render_dxf_to_svg_cached(
        dxf_path,
        clean_name,
        highlight_handle=highlight,
        supporting_handles=supporting_handles,
        focus_points=focus_points,
        focus=focus,
        diagnostic=diagnostic,
        show_step_projection=show_step_projection,
        show_feature_footprints=show_feature_footprints,
        show_target_edges=show_target_edges,
        show_anchor=show_anchor,
        show_links=show_links,
    )
    if not svg_str:
        raise HTTPException(status_code=500, detail="Failed to render DXF to SVG")

    return Response(content=svg_str, media_type="image/svg+xml")


@app.get("/api/tolerance/audit/model-preview/{case_id}.png")
def get_tolerance_audit_model_preview(case_id: str):
    case = _find_tolerance_case(case_id)
    if case is None:
        raise HTTPException(status_code=404, detail="Tolerance case not found")
    metadata = case.source_metadata or {}
    step_path = str(metadata.get("step_path") or "")
    if not step_path or not os.path.isfile(step_path):
        raise HTTPException(status_code=404, detail="Original STEP model is unavailable")
    try:
        preview_path = ensure_model_preview(
            case.case_id,
            step_path,
            metadata,
            AUDIT_MODEL_CACHE_DIR,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Model preview generation failed: {exc}")
    return FileResponse(preview_path, media_type="image/png")


@app.get("/api/tolerance/audit/source-step/{case_id}")
def download_tolerance_audit_source_step(case_id: str):
    case = _find_tolerance_case(case_id)
    if case is None:
        raise HTTPException(status_code=404, detail="Tolerance case not found")
    step_path = str((case.source_metadata or {}).get("step_path") or "")
    if not step_path or not os.path.isfile(step_path):
        raise HTTPException(status_code=404, detail="Original STEP model is unavailable")
    return FileResponse(
        step_path,
        media_type="application/step",
        filename=os.path.basename(step_path),
    )


@app.get("/api/tolerance/drawing-pdf/{model_name}")
def get_drawing_pdf(model_name: str):
    """將來源 DXF 轉成可縮放的 PDF，供 Inspector 點擊縮圖後檢視。"""
    clean_name = os.path.splitext(model_name)[0]
    paths = lookup_drawing_paths(clean_name) or {}
    dxf_path = paths.get("dxf")
    if not dxf_path or not os.path.exists(dxf_path):
        candidate = os.path.join(r"D:\School\力致\力致_ref\temp_dxf_cache_ref", f"{clean_name}.dxf")
        if os.path.exists(candidate):
            dxf_path = candidate
    if not dxf_path or not os.path.exists(dxf_path):
        raise HTTPException(status_code=404, detail=f"DXF file for {model_name} not found")
    pdf_path = render_dxf_to_pdf_cached(dxf_path, clean_name)
    if not pdf_path:
        raise HTTPException(status_code=500, detail="Failed to render DXF to PDF")
    # Do not pass ``filename=`` here: Starlette treats it as an attachment and
    # browsers download the file instead of rendering it inside the iframe.
    return FileResponse(
        pdf_path,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{clean_name}.pdf"'},
    )


@app.get("/api/tolerance/drawing-details/{model_name}")
def get_drawing_details(model_name: str, debug: bool = False):
    """
    取得該 DWG/DXF 圖紙的完整資訊，包含所有讀取到的尺寸標註與公差細節
    """
    clean_name = os.path.splitext(model_name)[0]
    normalized_name = clean_name.lower().replace("-", "").replace("_", "")
    case_evidence_by_handle = {}
    _manifest, debug_cases = _load_tolerance_debug_snapshot() if debug else ({}, [])
    source_cases = debug_cases if debug else case_base.cases
    for case in source_cases:
        metadata = case.source_metadata or {}
        drawing_name = os.path.splitext(
            str(metadata.get("drawing_file") or case.evidence_source or "")
        )[0]
        if drawing_name.lower().replace("-", "").replace("_", "") != normalized_name:
            continue
        handle = str(metadata.get("entity_handle") or "")
        if not handle:
            continue
        evidence = {
            "case_id": case.case_id,
            "verification_status": case.effective_verification_status(),
            "retrieval_eligible": case.is_retrieval_eligible(),
            "feature_identity_verified": bool(metadata.get("feature_identity_verified")),
            "verified_extraction": case.is_verified_extraction(),
            "matched_feature_id": metadata.get("canonical_feature_id") or metadata.get("matched_feature_id"),
            "matched_feature_type": case.feature_type,
            "matched_nominal_field": metadata.get("matched_nominal_field"),
            "pair_method": metadata.get("pair_method"),
            "component_name": metadata.get("component_name"),
            "component_fingerprint": metadata.get("component_fingerprint"),
            "matched_dxf_view_ids": metadata.get("matched_dxf_view_ids", []),
            "matched_step_view": metadata.get("matched_step_view"),
            "global_geometry_score": metadata.get("global_geometry_score"),
            "global_geometry_pair_evidence": metadata.get("global_geometry_pair_evidence"),
            "geometry_verification": metadata.get("geometry_verification"),
            "verification_candidate": metadata.get("verification_candidate"),
            "topology_mapping": metadata.get("topology_mapping"),
            "supporting_entity_handles": metadata.get("supporting_entity_handles", []),
            **_audit_model_links(case),
        }
        existing = case_evidence_by_handle.get(handle)
        evidence_rank = (
            int(evidence["verified_extraction"]),
            int(evidence["feature_identity_verified"]),
            int(evidence["retrieval_eligible"]),
        )
        existing_rank = (
            int(bool(existing and existing.get("verified_extraction"))),
            int(bool(existing and existing.get("feature_identity_verified"))),
            int(bool(existing and existing.get("retrieval_eligible"))),
        )
        if existing is None or evidence_rank > existing_rank:
            case_evidence_by_handle[handle] = evidence
    paths = lookup_drawing_paths(clean_name) or {}
    dwg_p = paths.get("dwg")
    dxf_p = paths.get("dxf")

    if not dxf_p or not os.path.exists(dxf_p):
        candidate = os.path.join(r"D:\School\力致\力致_ref\temp_dxf_cache_ref", f"{clean_name}.dxf")
        if os.path.exists(candidate):
            dxf_p = candidate

    extracted_dims = []
    tolerances_only = []
    if dxf_p and os.path.exists(dxf_p):
        try:
            doc = ezdxf.readfile(dxf_p)
            modelspace = doc.modelspace()
            dims = dxf_extractor.extract_from_modelspace(
                modelspace,
                os.path.basename(dxf_p),
                include_rejected=True,
            )
            inference_engine = FeatureInference2DEngine(modelspace)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"DXF parse failed: {exc}")
        for d in dims:
            inference = inference_engine.infer(d) if d.is_feature_dimension else {}
            t_cfg = d.tolerance_config or {}
            mode = t_cfg.get("mode", "FIT")
            fit_cls = t_cfg.get("fit_class", "")
            u_dev = t_cfg.get("upper_dev", 0.0)
            l_dev = t_cfg.get("lower_dev", 0.0)
            dev = t_cfg.get("dev", 0.05)
            nom = d.nominal_value

            if mode == "FIT" and fit_cls:
                fmt = f"{fit_cls} ({u_dev:+.3f} / {l_dev:+.3f} mm)"
            elif mode == "GROOVE":
                fmt = f"(+{u_dev:.3f} / {l_dev:.3f} mm)"
            elif mode == "CUSTOM_SYMMETRIC":
                fmt = f"±{dev:.2f} mm"
            elif mode == "CUSTOM_LIMITS":
                fmt = f"(+{u_dev:.3f} / {l_dev:.3f} mm)"
            else:
                fmt = "一般未注 (ISO 2768-m)"

            item = {
                "dim_type": d.dim_type,
                "nominal_value": nom,
                "raw_text": d.raw_text,
                "prefix": d.prefix or "",
                "tolerance_mode": mode,
                "formatted_tolerance": fmt,
                "layer": d.layer,
                "points": d.points
                ,"entity_handle": d.entity_handle
                ,"source_entity_type": d.source_entity_type
                ,"dimension_category": d.dimension_category
                ,"validation_status": d.validation_status
                ,"extraction_confidence": d.extraction_confidence
                ,"is_feature_dimension": d.is_feature_dimension
                ,"validation_reasons": d.validation_reasons
                ,"feature_inference_2d": inference
            }
            item.update(case_evidence_by_handle.get(str(d.entity_handle or ""), {}))
            extracted_dims.append(item)
            if mode != "NONE" and d.is_feature_dimension and d.validation_status in ("AUTO_VALIDATED", "REVIEW_REQUIRED"):
                tolerances_only.append(item)

    return {
        "status": "ok",
        "model_name": clean_name,
        "debug_snapshot": debug,
        "debug_algorithm": _manifest.get("algorithm") if debug else None,
        "debug_generated_at": _manifest.get("generated_at") if debug else None,
        "dwg_path": dwg_p,
        "dxf_path": dxf_p,
        "has_dwg": bool(dwg_p and os.path.exists(dwg_p)),
        "has_dxf": bool(dxf_p and os.path.exists(dxf_p)),
        "svg_url": f"/api/tolerance/drawing-svg/{clean_name}" if dxf_p else None,
        "pdf_url": f"/api/tolerance/drawing-pdf/{clean_name}" if dxf_p else None,
        "total_dimensions_count": len(extracted_dims),
        "total_tolerances_count": len(tolerances_only),
        "tolerances": tolerances_only,
        "drawing_defaults": [d for d in extracted_dims if d["validation_status"] == "DRAWING_DEFAULT"],
        "rejected_items": [d for d in extracted_dims if d["validation_status"] == "REJECTED"],
        "all_dimensions": extracted_dims
    }


@app.post("/api/tolerance/open-local")
def open_local_drawing(body: Dict[str, Any] = Body(...)):
    """
    在 Windows 本機以預設 CAD 軟體 (AutoCAD / DWG TrueView 等) 開啟 DWG 或 DXF
    """
    model_name = body.get("model_name", "")
    fmt = body.get("format", "dwg").lower()
    clean_name = os.path.splitext(model_name)[0]
    paths = lookup_drawing_paths(clean_name) or {}

    target_path = None
    if fmt == "dwg" and paths.get("dwg") and os.path.exists(paths["dwg"]):
        target_path = paths["dwg"]
    elif paths.get("dxf") and os.path.exists(paths["dxf"]):
        target_path = paths["dxf"]
    elif paths.get("dwg") and os.path.exists(paths["dwg"]):
        target_path = paths["dwg"]

    if not target_path or not os.path.exists(target_path):
        candidate_dxf = os.path.join(r"D:\School\力致\力致_ref\temp_dxf_cache_ref", f"{clean_name}.dxf")
        if os.path.exists(candidate_dxf):
            target_path = candidate_dxf

    if not target_path or not os.path.exists(target_path):
        raise HTTPException(status_code=404, detail=f"找不到 {model_name} 的本地圖面檔案 ({fmt})")

    try:
        os.startfile(target_path)
        return {
            "status": "ok",
            "message": f"已在 Windows 本機啟動預設程式開啟圖檔: {os.path.basename(target_path)}",
            "opened_file": target_path
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"本機開啟失敗: {str(e)}")


@app.get("/api/tolerance/download/{model_name}")
def download_drawing_file(model_name: str, format: str = "dwg"):
    """
    下載原始 DWG 或 DXF 檔案
    """
    clean_name = os.path.splitext(model_name)[0]
    paths = lookup_drawing_paths(clean_name) or {}
    fmt = format.lower()

    target_path = None
    if fmt == "dwg" and paths.get("dwg") and os.path.exists(paths["dwg"]):
        target_path = paths["dwg"]
    elif paths.get("dxf") and os.path.exists(paths["dxf"]):
        target_path = paths["dxf"]
    elif paths.get("dwg") and os.path.exists(paths["dwg"]):
        target_path = paths["dwg"]
    else:
        candidate_dxf = os.path.join(r"D:\School\力致\力致_ref\temp_dxf_cache_ref", f"{clean_name}.dxf")
        if os.path.exists(candidate_dxf):
            target_path = candidate_dxf

    if not target_path or not os.path.exists(target_path):
        raise HTTPException(status_code=404, detail=f"找不到 {model_name} 的圖檔 ({fmt})")

    filename = os.path.basename(target_path)
    return FileResponse(target_path, filename=filename)


@app.post(
    "/api/tolerance/external-predictions/{model_id}/{part_id}",
    response_model=ExternalPredictionWriteResponse,
)
def save_external_tolerance_predictions(
    model_id: str,
    part_id: str,
    prediction_set: ExternalTolerancePredictionSet,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
):
    """Store a versioned neural-model prediction batch beside model outputs.

    Predictions remain an independent source. They are never inserted into the
    verified historical case base and do not silently override CAD-RAG output.
    """
    _authorize_external_prediction_api(x_api_key)
    output_dir = _safe_output_dir(model_id)
    part_id = _safe_part_id(part_id)
    rule_ids = [item.rule_id for item in prediction_set.predictions]
    if len(rule_ids) != len(set(rule_ids)):
        raise HTTPException(status_code=400, detail="Duplicate rule_id in predictions")
    current_rules = _candidate_annotation_rules_impl(
        model_id, part_id, "legacy_smart"
    ).get("rules") or []
    valid_rule_ids = {
        str(rule.get("rule_id") or rule.get("id"))
        for rule in current_rules
        if rule.get("rule_id") or rule.get("id")
    }
    unknown_rule_ids = sorted(set(rule_ids) - valid_rule_ids)
    if unknown_rule_ids:
        raise HTTPException(
            status_code=422,
            detail={
                "message": "Predictions contain rule_id values not present in current candidate rules",
                "unknown_rule_ids": unknown_rule_ids,
            },
        )

    payload = prediction_set.model_dump()
    payload.update({
        "source_type": "EXTERNAL_NEURAL_MODEL",
        "model_id": model_id,
        "part_id": part_id,
        "received_at_utc": datetime.now(timezone.utc).isoformat(),
    })
    path = _external_prediction_path(output_dir, part_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp_path = f"{path}.{uuid.uuid4().hex}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)
    return {
        "status": "ok",
        "model_id": model_id,
        "part_id": part_id,
        "source_type": payload["source_type"],
        "provider": payload["provider"],
        "model_name": payload["model_name"],
        "model_version": payload["model_version"],
        "prediction_count": len(payload["predictions"]),
        "received_at_utc": payload["received_at_utc"],
    }


@app.get(
    "/api/tolerance/external-predictions/{model_id}/{part_id}",
    response_model=ExternalPredictionReadResponse,
)
def get_external_tolerance_predictions(
    model_id: str,
    part_id: str,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
):
    """Return the latest external neural-model prediction batch for a part."""
    _authorize_external_prediction_api(x_api_key)
    output_dir = _safe_output_dir(model_id)
    part_id = _safe_part_id(part_id)
    payload = _load_external_prediction_set(output_dir, part_id)
    if payload is None:
        raise HTTPException(status_code=404, detail="External tolerance predictions not found")
    return {"status": "ok", **payload}


@app.delete(
    "/api/tolerance/external-predictions/{model_id}/{part_id}",
    response_model=ExternalPredictionDeleteResponse,
)
def delete_external_tolerance_predictions(
    model_id: str,
    part_id: str,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
):
    """Remove the active external prediction batch without touching CAD-RAG cases."""
    _authorize_external_prediction_api(x_api_key)
    output_dir = _safe_output_dir(model_id)
    part_id = _safe_part_id(part_id)
    path = _external_prediction_path(output_dir, part_id)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="External tolerance predictions not found")
    os.remove(path)
    return {"status": "ok", "model_id": model_id, "part_id": part_id}


def _attach_tolerance_source_drawings(rec_result: Dict[str, Any], current_user=None) -> Dict[str, Any]:
    """Expose original drawing viewers only for evidence with an existing DXF."""
    for recommendation in (rec_result.get("recommendations") or {}).values():
        for evidence in recommendation.get("evidence_cases") or []:
            case_id = str(evidence.get('case_id') or '')
            if case_id.startswith(('NATIVE_', 'SHARED_')) and current_user is not None:
                from web_app.backend.case_library_api import source_path
                try:
                    source_path(current_user, case_id, 'pdf')
                    evidence['has_source_drawing'] = True
                    evidence['drawing_urls'] = {kind: f'/api/case-library/sources/{case_id}/{kind}' for kind in ('pdf', 'svg')}
                    evidence['drawing_urls']['details'] = f'/api/case-library/sources/{case_id}/pdf'
                except KeyError:
                    evidence['has_source_drawing'], evidence['drawing_urls'] = False, None
                continue
            source_model = os.path.splitext(os.path.basename(str(
                evidence.get("source_model") or evidence.get("drawing") or ""
            )))[0]
            paths = lookup_drawing_paths(source_model) if source_model else None
            has_dxf = bool(paths and paths.get("dxf") and os.path.isfile(paths["dxf"]))
            evidence["source_model"] = source_model
            evidence["has_source_drawing"] = has_dxf
            evidence["drawing_urls"] = ({
                "pdf": f"/api/tolerance/drawing-pdf/{source_model}",
                "svg": f"/api/tolerance/drawing-svg/{source_model}",
                "details": f"/api/tolerance/drawing-details/{source_model}",
            } if has_dxf else None)
    return rec_result


@app.post("/api/tolerance/experimental/recommend")
def recommend_experimental_tolerances(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_admin),
):
    _require_experimental_engine_admin(current_user)
    _reject_heavy_work_during_exclusive_stress_test()
    model_id, part_id = str(body.get("model_id") or ""), str(body.get("part_id") or "")
    if not model_id or not part_id:
        raise HTTPException(status_code=400, detail="model_id and part_id are required")
    assert_model_access(current_user, model_id)
    _safe_part_id(part_id)
    experiment = os.path.join(REPO_ROOT, "experimental_lab", "tolerance_extraction_audit", "TOLERANCE_V1_EXPERIMENT")
    try:
        with open(os.path.join(experiment, "validation_report.json"), encoding="utf-8") as source:
            validation = json.load(source)
        if (validation.get("status") != "PASS_FOR_ADMIN_TEST_ONLY"
                or validation.get("engine_sha256") != _file_sha256(os.path.join(experiment, "engine.py"))):
            raise ValueError("Experiment validation is missing or stale")
        for relative_path, expected_hash in (validation.get("validated_sources") or {}).items():
            if _file_sha256(os.path.join(REPO_ROOT, relative_path)) != expected_hash:
                raise ValueError("Validated tolerance dependency changed")
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=503, detail="Run the native tolerance experiment validation first") from error
    output_dir = _safe_output_dir(model_id)
    paths = [os.path.join(output_dir, folder, part_id + extension)
             for folder in ("_parts", "") for extension in (".stp", ".step")]
    step_path = next((path for path in paths if os.path.isfile(path)), None)
    if step_path is None:
        raise HTTPException(status_code=404, detail="STEP part not found")
    tags = list(dict.fromkeys(str(value) for value in body.get("recommendation_tag_ids") or [] if value))
    match_mode = str(body.get("recommendation_tag_match") or "ANY").upper()
    if match_mode not in {"ANY", "ALL"}:
        raise HTTPException(status_code=400, detail="Invalid recommendation tag match mode")
    try:
        tags = identity_store.validate_recommendation_tag_ids(tags)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    from web_app.backend.case_categories import company_category_case_ids
    allowed = company_category_case_ids(identity_store, case_base.cases, tags, match_mode)
    case_source = str(body.get('case_source') or 'COMPANY').upper()
    if case_source not in {'COMPANY', 'PERSONAL', 'BOTH'}:
        raise HTTPException(400, detail='案例來源必須是 COMPANY、PERSONAL 或 BOTH')
    try:
        extras = case_library.published(tags, match_mode) if case_source in {'COMPANY', 'BOTH'} else []
        if case_source in {'PERSONAL', 'BOTH'}:
            extras += [row['case'] for row in case_library.cases(current_user.id,
                body.get('collection_ids') or [], [], match_mode, limit=2001,
                customer_id=body.get('private_customer_id') or None)]
    except (KeyError, ValueError) as error:
        raise HTTPException(404, detail=str(error)) from error
    if len(extras) > 2000:
        raise HTTPException(400, detail='選取範圍超過 2000 筆案例，請選擇更明確的案例集或分類後推薦')
    if allowed is not None or case_source == 'PERSONAL':
        allowed = (allowed or set()) | {case['case_id'] for case in extras}
    # Bound concurrent experimental CAD work using the existing experimental pool.
    shadow_analysis_slots.acquire(lambda: EXPERIMENTAL_SHADOW_MAX_WORKERS, blocking=True)
    try:
        result = _run_cad_annotation_worker({
            "action": "experimental_tolerance", "step_path": step_path,
            "part_type": body.get("part_category") or "GENERAL",
            "product_family": body.get("product_family") or FeatureCaseBase.infer_product_family(part_id),
            "allowed_case_ids": sorted(allowed) if allowed is not None else None,
            "case_source": case_source, "extra_cases": extras,
            "requested_ids": [str(rule.get("rule_id") or rule.get("id") or "")
                              for rule in body.get("candidate_rules") or []],
        }, os.path.join(output_dir, "_worker_jobs", "native_tolerance_" + uuid.uuid4().hex))
        result['recommendation_scope'] = {'case_source': case_source, 'collection_ids': body.get('collection_ids') or [], 'tag_ids': tags,
            'private_customer_id': body.get('private_customer_id') if case_source != 'COMPANY' else None}
        return _attach_tolerance_source_drawings(result, current_user)
    except Exception as error:
        raise HTTPException(status_code=422, detail="Experimental tolerance analysis failed: " + str(error)) from error
    finally:
        shadow_analysis_slots.release()


@app.post("/api/tolerance/recommend")
def recommend_tolerances(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    """
    智慧公差推薦 API：依據 3D 特徵關係圖 (FRG) 與歷史特徵案例庫 (CAD-RAG)，
    為候選標註規則進行三層分流公差決策 (Tier 1~3)
    """
    model_id = body.get("model_id")
    part_id = body.get("part_id")
    candidate_rules = body.get("candidate_rules")
    part_category = body.get("part_category")
    product_family = (
        body.get("product_family")
        or FeatureCaseBase.infer_product_family(part_id)
        or FeatureCaseBase.infer_product_family(model_id)
    )
    recommendation_tag_ids = list(dict.fromkeys(
        str(value) for value in (body.get("recommendation_tag_ids") or []) if value
    ))
    recommendation_tag_match = str(body.get("recommendation_tag_match") or "ANY").upper()
    if recommendation_tag_match not in {"ANY", "ALL"}:
        raise HTTPException(status_code=400, detail="recommendation_tag_match must be ANY or ALL")
    try:
        recommendation_tag_ids = identity_store.validate_recommendation_tag_ids(
            recommendation_tag_ids
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not model_id or not part_id:
        raise HTTPException(status_code=400, detail="model_id and part_id are required")

    assert_model_access(current_user, model_id)
    output_dir = _safe_output_dir(model_id)
    _safe_part_id(part_id)

    stp_candidates = [
        os.path.join(output_dir, "_parts", f"{part_id}.stp"),
        os.path.join(output_dir, "_parts", f"{part_id}.step"),
        os.path.join(output_dir, f"{part_id}.stp"),
        os.path.join(output_dir, f"{part_id}.step"),
        os.path.join(MODELS_DIR, f"{model_id}.stp"),
        os.path.join(MODELS_DIR, f"{model_id.replace('_batch', '')}.stp"),
    ]
    stp_path = None
    for p in stp_candidates:
        if os.path.exists(p):
            stp_path = p
            break

    if not stp_path:
        raise HTTPException(status_code=404, detail=f"STEP file for {part_id} not found")

    try:
        shape = load_step(stp_path)
        projector = ViewProjector()
        view_data = projector.project_all_views(shape, view_names=['front', 'top', 'right', 'left'])
        
        if not candidate_rules:
            engine = SmartAnnotationEngine()
            candidate_rules = engine.get_candidate_rules(shape, view_data)

        bridge_part_types = {
            str((rule.get("feature_bridge") or {}).get("part_type") or "")
            for rule in candidate_rules
            if (rule.get("feature_bridge") or {}).get("part_type")
        }
        if not part_category and len(bridge_part_types) == 1:
            # Keep canonical IDs stable by rebuilding the FRG with the same
            # classification used by the Experimental-to-3D bridge.
            part_category = next(iter(bridge_part_types))

        # 執行公差決策推薦
        rec_result = tolerance_service.recommend_for_rules(
            shape=shape,
            candidate_rules=candidate_rules,
            view_data=view_data,
            part_type=part_category,
            product_family=product_family,
            allowed_case_ids=identity_store.company_case_ids_for_tags(
                recommendation_tag_ids, recommendation_tag_match
            ),
        )
        rec_result = personalize_recommendations(
            store=identity_store,
            user=current_user,
            candidate_rules=candidate_rules,
            recommendation_result=rec_result,
            part_type=part_category or rec_result.get("part_type"),
            product_family=product_family,
            tag_ids=recommendation_tag_ids,
            tag_match_mode=recommendation_tag_match,
        )

        _attach_tolerance_source_drawings(rec_result)

        return {
            "status": "ok",
            "model_id": model_id,
            "part_id": part_id,
            "part_type": rec_result.get("part_type"),
            "product_family": rec_result.get("product_family"),
            "total_rules": rec_result.get("total_rules"),
            "high_confidence_count": rec_result.get("high_confidence_count"),
            "recommendations": rec_result.get("recommendations"),
            "feature_graph": rec_result.get("feature_graph"),
            "engineer_personalization": rec_result.get("engineer_personalization"),
            "recommendation_scope": {
                "tag_ids": recommendation_tag_ids,
                "match_mode": recommendation_tag_match,
            },
            "external_prediction_set": _load_external_prediction_set(output_dir, part_id),
        }
    except Exception as e:
        print(f"Tolerance recommendation error: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/tolerance/confirm-feature-case")
def confirm_feature_tolerance_case(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    """Persist a newly annotated tolerance against a revalidated STEP feature."""
    model_id = str(body.get("model_id") or "")
    part_id = str(body.get("part_id") or "")
    if not model_id or not part_id:
        raise HTTPException(status_code=400, detail="model_id and part_id are required")
    if body.get("confirmed") is not True:
        raise HTTPException(status_code=400, detail="confirmed=true is required")

    assert_model_access(current_user, model_id)
    output_dir = _safe_output_dir(model_id)
    _safe_part_id(part_id)
    stp_candidates = [
        os.path.join(output_dir, "_parts", f"{part_id}.stp"),
        os.path.join(output_dir, "_parts", f"{part_id}.step"),
        os.path.join(output_dir, f"{part_id}.stp"),
        os.path.join(output_dir, f"{part_id}.step"),
        os.path.join(MODELS_DIR, f"{model_id}.stp"),
        os.path.join(MODELS_DIR, f"{model_id.replace('_batch', '')}.stp"),
    ]
    stp_path = next((path for path in stp_candidates if os.path.exists(path)), None)
    if not stp_path:
        raise HTTPException(status_code=404, detail=f"STEP file for {part_id} not found")

    try:
        case = engineer_case_service.confirm(
            shape=load_step(stp_path),
            model_id=model_id,
            part_id=part_id,
            feature_id=str(body.get("feature_id") or body.get("canonical_feature_id") or ""),
            dimension_category=str(body.get("dimension_category") or body.get("dim_type") or ""),
            tolerance_config=dict(body.get("tolerance_config") or {}),
            engineer_id=str(getattr(current_user, "id", "") or "unknown"),
            nominal_field=body.get("nominal_field") or body.get("canonical_nominal_field"),
            nominal_value=body.get("nominal_value"),
            part_type=body.get("part_type") or body.get("part_category"),
            product_family=body.get("product_family"),
            rule_id=body.get("rule_id"),
            drawing_file=body.get("drawing_file"),
            description=body.get("description"),
        )
        return {
            "status": "ok",
            "case_id": case.case_id,
            "case": case.to_dict(),
            "total_cases": len(case_base.cases),
        }
    except EngineerCaseValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/tolerance/save-case")
def save_tolerance_case(
    body: Dict[str, Any] = Body(...),
    admin: CurrentUser = Depends(require_admin),
):
    """將審定公差或使用者確認後的標註儲存為歷史案例"""
    try:
        case_id = body.get("case_id", f"case_custom_{uuid.uuid4().hex[:6]}")
        new_case = ToleranceCase(
            case_id=case_id,
            part_type=body.get("part_type", body.get("part_category", "SHAFT")),
            feature_type=body.get("feature_type", "shaft_segment"),
            inferred_role=body.get("inferred_role", "FUNCTIONAL_JOURNAL"),
            nominal_dimensions=body.get("nominal_dimensions", {}),
            neighbor_types=body.get("neighbor_types", []),
            boundary_position=body.get("boundary_position", "INTERIOR"),
            tolerance_config=body.get("tolerance_config", {}),
            confidence=1.0,
            evidence_source="ENGINEER_CONFIRMED",
            description=body.get("description", "工程師前端審定確認之公差案例"),
            verification_status="ENGINEER_VERIFIED",
            source_metadata=body.get("source_metadata", {}),
        )
        case_base.add_case(new_case)
        return {"status": "ok", "case_id": case_id, "total_cases": len(case_base.cases)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/annotation/templates")
def get_annotation_templates(current_user: CurrentUser = Depends(require_user)):
    """取得所有可用標註樣板清單"""
    templates = template_manager.list_templates() + identity_store.list_templates(current_user.id)
    return {"status": "ok", "templates": templates}


@app.post("/api/annotation/templates")
def save_annotation_template(
    data: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    """儲存或建立新標註樣板"""
    try:
        saved = identity_store.save_template(current_user.id, data)
        return {"status": "ok", "template": saved}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/annotation/templates/{template_id}")
def delete_annotation_template(
    template_id: str,
    current_user: CurrentUser = Depends(require_user),
):
    """刪除自訂標註樣板"""
    try:
        success = identity_store.delete_template(current_user, template_id)
        if not success:
            raise HTTPException(status_code=404, detail="Template not found")
        return {"status": "ok", "message": "Template deleted"}
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/annotation/apply-template")
def apply_annotation_template(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    """
    將指定樣板的規則動態套用至特徵清單
    Body: {"template_id": "...", "feature_records": [...]} 或 {"template": {...}, "feature_records": [...]}
    """
    template_id = body.get("template_id")
    template = body.get("template")
    feature_records = body.get("feature_records", [])

    if not template and template_id:
        template = next(
            (item for item in identity_store.list_templates(current_user.id) if item.get("id") == template_id),
            None,
        ) or template_manager.get_template(template_id)

    if not template:
        raise HTTPException(status_code=404, detail="Template not found")

    updated_records = template_manager.match_and_apply(template, feature_records)
    return {"status": "ok", "records": updated_records, "applied_template": template.get("name")}


def _run_annotation_job(job_id: str) -> None:
    acquired = False
    try:
        annotation_slots.acquire(_annotation_capacity, blocking=True)
        acquired = True
        with annotation_state_lock:
            job = annotation_jobs[job_id]
        _set_annotation_job_state(
            job_id,
            status="processing",
            current=1,
            message="正在由隔離 CAD Worker 產生工程圖",
            started_at=_utc_iso(),
        )
        candidate_engine = job.get("candidate_engine") or "legacy_smart"
        worker_result = _run_cad_annotation_worker(
            _annotation_worker_payload(job_id, job),
            job["worker_dir"],
        )
        _set_annotation_job_state(
            job_id,
            status="finalizing",
            current=2,
            message="工程圖完成，正在儲存標註紀錄",
            worker_pid=worker_result.get("pid"),
            worker_elapsed_seconds=worker_result.get("elapsed_seconds"),
        )
        render_warnings = worker_result.get("render_warnings") or {}
        rejected_selection_ids = {
            str(item.get("feature_id") or "")
            for values in render_warnings.values()
            for item in (values if isinstance(values, list) else [])
            if isinstance(item, dict) and item.get("feature_id")
        }
        accepted_feature_records = [
            record for record in job["feature_records"]
            if str(record.get("experimental_selection_id") or "") not in rejected_selection_ids
        ]
        learning = {}
        if not job.get("diagnostic_replay"):
            learning = identity_store.record_artifact_and_cases(
                user=job["user"],
                model_id=job["model_id"],
                part_id=job["part_id"],
                feature_records=accepted_feature_records,
                output_files=job["output_files"],
                title=(job["title_info"] or {}).get("drawing_title")
                or f"{job['part_id']} annotation",
                part_type=job.get("part_category"),
                product_family=job.get("product_family")
                or FeatureCaseBase.infer_product_family(job["part_id"]),
                tag_ids=job["storage_tag_ids"],
                learn_cases=False,
                source_metadata={"candidate_engine": job["candidate_engine"],
                    "step_sha256": (job.get("model_fingerprint") or {}).get("sha256") or _file_sha256(job["step_path"]), "operation_id": job_id},
            )
        timestamp = uuid.uuid4().hex[:8]
        manifest_temp_path = f"{job['manifest_path']}.{uuid.uuid4().hex}.tmp"
        with open(manifest_temp_path, "w", encoding="utf-8") as manifest_file:
            json.dump(
                {
                    "request_hash": job["request_hash"],
                    "timestamp": timestamp,
                    "rendered_at": _utc_iso(),
                    "operation_id": job_id,
                    "output_dir": job["custom_out_dir"],
                },
                manifest_file,
                ensure_ascii=False,
                indent=2,
            )
        os.replace(manifest_temp_path, job["manifest_path"])
        result = {
            "status": "ok",
            **job["output_files"],
            **learning,
            "timestamp": timestamp,
            "cached": False,
            "candidate_engine": candidate_engine,
            "operation_id": job_id,
            "audit_url": job.get("audit_url"),
            "diagnostic_replay": bool(job.get("diagnostic_replay")),
            "source_operation_id": job.get("source_operation_id"),
            "render_status": worker_result.get("render_status") or "completed",
            "render_warnings": render_warnings,
        }
        if candidate_engine == "experimental_v026":
            relative_root = tuple(job["relative_output_parts"])
            result.update({
                "primary_view": worker_result.get("primary_view"),
                "multiview_layout": (
                    (worker_result.get("combined_multiview_drawing") or {}).get("layout")
                    or {}
                ),
                "report_url": _api_file_url(
                    job["model_id"], *relative_root, "minimal_multiview_report.json"
                ),
                "multiview_files": {
                    str(item.get("view")): {
                        f"{extension}_url": _api_file_url(
                            job["model_id"],
                            *relative_root,
                            str(item.get("view")),
                            f"{item.get('view')}.{extension}",
                        )
                        for extension in ("dxf", "pdf", "png")
                    }
                    for item in worker_result.get("multiview_drawings") or []
                },
                "half_section_file": (
                    {
                        f"{extension}_url": _api_file_url(
                            job["model_id"],
                            *relative_root,
                            "half_section",
                            f"half_section.{extension}",
                        )
                        for extension in ("dxf", "pdf", "png")
                    }
                    if worker_result.get("half_section_drawing")
                    else None
                ),
            })
        result["annotation_settings"] = [_compact_annotation_record_for_audit(record) for record in job["feature_records"]]
        _set_annotation_job_state(
            job_id,
            status="completed",
            current=3,
            message=(
                "標註工程圖已完成，部分未通過驗證的特徵已略過"
                if worker_result.get("render_status") == "partial_success"
                else "標註工程圖已完成"
            ),
            result=result,
            completed_at=_utc_iso(),
        )
    except subprocess.TimeoutExpired as exc:
        _set_annotation_job_state(
            job_id,
            status="error",
            message="CAD Worker 執行逾時",
            error="標註工程圖產生逾時，完整診斷已保存",
            error_detail=str(exc),
            error_type=type(exc).__name__,
            completed_at=_utc_iso(),
        )
    except BaseException as exc:
        worker_error = {}
        try:
            worker_result_path = os.path.join(job["worker_dir"], "worker_result.json")
            if os.path.exists(worker_result_path):
                with open(worker_result_path, "r", encoding="utf-8") as worker_result_file:
                    worker_error = json.load(worker_result_file)
        except (OSError, json.JSONDecodeError):
            worker_error = {}
        full_error = str(worker_error.get("error") or exc)
        if "Experimental renderer audit failed" in full_error:
            public_error = "新版繪圖引擎稽核未通過，完整診斷已保存"
        elif "Experimental selection validation failed" in full_error:
            public_error = "所選特徵未通過新版繪圖引擎驗證，完整診斷已保存"
        else:
            public_error = "標註工程圖產生失敗，完整診斷已保存"
        _set_annotation_job_state(
            job_id,
            status="error",
            message="標註工程圖產生失敗",
            error=public_error,
            error_detail=full_error,
            error_type=worker_error.get("error_type") or type(exc).__name__,
            error_traceback=worker_error.get("traceback"),
            completed_at=_utc_iso(),
        )
    finally:
        if acquired:
            annotation_slots.release()


@app.post("/api/annotation/render")
def submit_custom_annotation_drawing(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    return _submit_custom_annotation_drawing(body, current_user)


def _submit_custom_annotation_drawing(
    body: Dict[str, Any],
    current_user: CurrentUser,
    *,
    source_operation_id: Optional[str] = None,
    force_render: bool = False,
):
    _reject_heavy_work_during_exclusive_stress_test()
    model_id = body.get("model_id")
    part_id = body.get("part_id")
    feature_records = body.get("feature_records") or []
    title_info = body.get("title_info") or {}
    candidate_engine = body.get("candidate_engine") or "legacy_smart"
    if not model_id or not part_id:
        raise HTTPException(status_code=400, detail="model_id and part_id are required")
    if candidate_engine not in {"legacy_smart", "experimental_v026"}:
        raise HTTPException(
            status_code=400,
            detail="candidate_engine must be legacy_smart or experimental_v026 (use /api/v3/render for V3 AAG)",
        )
    # Both V1 (legacy_smart) and V2 (experimental_v026) are now archived and admin-only!
    _require_archive_engine_admin(current_user, candidate_engine)
    mismatched_rules = [
        str(record.get("rule_id") or record.get("id") or "")
        for record in feature_records
        if record.get("enabled")
        and candidate_engine == "experimental_v026"
        and record.get("source_engine") != "experimental_v026"
    ]
    if mismatched_rules:
        raise HTTPException(status_code=400, detail={
            "code": "CANDIDATE_ENGINE_MISMATCH",
            "rule_ids": mismatched_rules,
        })

    storage_tag_ids = body.get("storage_tag_ids") or []
    try:
        storage_tag_ids = identity_store.validate_recommendation_tag_ids(storage_tag_ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    assert_model_access(current_user, model_id)
    output_dir = _safe_output_dir(model_id)
    _safe_part_id(part_id)
    stp_candidates = [
        os.path.join(output_dir, "_parts", f"{part_id}.stp"),
        os.path.join(output_dir, "_parts", f"{part_id}.step"),
        os.path.join(output_dir, f"{part_id}.stp"),
        os.path.join(output_dir, f"{part_id}.step"),
        os.path.join(MODELS_DIR, f"{model_id}.stp"),
        os.path.join(MODELS_DIR, f"{model_id.replace('_batch', '')}.stp"),
    ]
    stp_path = next((path for path in stp_candidates if os.path.exists(path)), None)
    if not stp_path:
        raise HTTPException(status_code=404, detail=f"STEP file for {part_id} not found")

    active = _active_annotation_job_for_user(current_user.id)
    if active:
        active_id, active_job = active
        raise HTTPException(
            status_code=409,
            detail={
                "code": "ANNOTATION_ALREADY_RUNNING",
                "message": "此帳號已有標註工作進行中",
                "job": _annotation_job_status_payload(active_id, active_job),
            },
        )

    user_workspace = _user_workspace(output_dir, current_user.id)
    annotation_folder = (
        "_experimental_annotations"
        if candidate_engine == "experimental_v026"
        else "_custom_annotations"
    )
    job_id = str(uuid.uuid4())
    annotation_root = os.path.join(user_workspace, annotation_folder, part_id)
    custom_out_dir = os.path.join(annotation_root, "_operations", job_id)
    os.makedirs(custom_out_dir, exist_ok=True)
    manifest_path = os.path.join(annotation_root, ".render_cache.json")
    request_hash = hashlib.sha256(
        json.dumps(
            {
                "model_id": model_id,
                "part_id": part_id,
                "feature_records": feature_records,
                "title_info": title_info,
                "storage_tag_ids": storage_tag_ids,
                "part_category": body.get("part_category"),
                "product_family": body.get("product_family"),
                "candidate_engine": candidate_engine,
                "include_half_section": bool(body.get("include_half_section")),
                "drawing_layout_schema": 3 if candidate_engine == "experimental_v026" else 1,
                "source_step_sha256": _file_sha256(stp_path),
            },
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    relative_parts = (
        "_users", current_user.id, annotation_folder, part_id, "_operations", job_id,
    )
    enabled_records = [record for record in feature_records if record.get("enabled")]
    primary_view = str(
        next(
            (
                record.get("preferred_view")
                or (record.get("target_views") or [None])[0]
                for record in enabled_records
            ),
            "front",
        )
        or "front"
    ).lower()
    if primary_view not in {"front", "top", "right", "left", "back"}:
        primary_view = "front"
    if candidate_engine == "experimental_v026":
        primary_view = "multiview"
        output_files = {
            f"{extension}_url": _api_file_url(
                model_id, *relative_parts, primary_view, f"{primary_view}.{extension}"
            )
            for extension in ("dxf", "pdf", "png")
        }
        output_paths = [
            os.path.join(custom_out_dir, primary_view, f"{primary_view}.{extension}")
            for extension in ("dxf", "pdf", "png")
        ]
    else:
        output_files = {
            "dxf_url": _api_file_url(model_id, *relative_parts, f"{part_id}_custom.dxf"),
            "pdf_url": _api_file_url(model_id, *relative_parts, f"{part_id}_custom.pdf"),
            "svg_url": _api_file_url(model_id, *relative_parts, f"{part_id}_custom.svg"),
            "png_url": _api_file_url(model_id, *relative_parts, f"{part_id}_custom.png"),
        }
        output_paths = [
            os.path.join(custom_out_dir, f"{part_id}_custom.{extension}")
            for extension in ("dxf", "pdf", "svg", "png")
        ]
    worker_dir = os.path.join(user_workspace, "_annotation_jobs", job_id)
    audit_path, audit_url = _new_annotation_audit_location(
        user_workspace,
        model_id,
        current_user.id,
        job_id,
    )
    if not force_render and os.path.exists(manifest_path):
        try:
            with open(manifest_path, "r", encoding="utf-8") as manifest_file:
                cached_manifest = json.load(manifest_file)
            source_output_dir = os.path.realpath(str(cached_manifest.get("output_dir") or ""))
            source_is_safe = (
                source_output_dir
                and os.path.commonpath([os.path.realpath(annotation_root), source_output_dir])
                == os.path.realpath(annotation_root)
            )
            if candidate_engine == "experimental_v026":
                source_output_paths = [
                    os.path.join(source_output_dir, primary_view, f"{primary_view}.{extension}")
                    for extension in ("dxf", "pdf", "png")
                ]
            else:
                source_output_paths = [
                    os.path.join(source_output_dir, f"{part_id}_custom.{extension}")
                    for extension in ("dxf", "pdf", "svg", "png")
                ]
            if (
                cached_manifest.get("request_hash") == request_hash
                and source_is_safe
                and all(os.path.isfile(path) for path in source_output_paths)
            ):
                shutil.copytree(source_output_dir, custom_out_dir, dirs_exist_ok=True)
                cached_at = _utc_iso()
                cached_job = {
                    "status": "completed",
                    "message": "使用相同設定的既有標註工程圖",
                    "owner_user_id": current_user.id,
                    "user": current_user,
                    "model_id": model_id,
                    "part_id": part_id,
                    "feature_records": feature_records,
                    "title_info": title_info,
                    "storage_tag_ids": storage_tag_ids,
                    "part_category": body.get("part_category"),
                    "product_family": body.get("product_family"),
                    "candidate_engine": candidate_engine,
                    "include_half_section": bool(body.get("include_half_section")),
                    "primary_view": primary_view,
                    "step_path": stp_path,
                    "custom_out_dir": custom_out_dir,
                    "relative_output_parts": relative_parts,
                    "worker_dir": worker_dir,
                    "request_hash": request_hash,
                    "output_files": output_files,
                    "cache_hit": True,
                    "cache_source_operation_id": cached_manifest.get("operation_id"),
                    "source_operation_id": source_operation_id,
                    "diagnostic_replay": bool(source_operation_id),
                    "operation_output_isolated": True,
                    "events": [{
                        "at": cached_at,
                        "status": "completed",
                        "message": "使用相同設定的既有標註工程圖",
                    }],
                    "audit_path": audit_path,
                    "request_metadata": dict(audit_context.get() or {}),
                    "audit_url": audit_url,
                    "created_at": cached_at,
                    "updated_at": cached_at,
                    "completed_at": cached_at,
                }
                cached_result = {
                    "status": "ok",
                    **output_files,
                    "timestamp": cached_manifest.get("timestamp") or uuid.uuid4().hex[:8],
                    "cached": True,
                    "candidate_engine": candidate_engine,
                    "primary_view": primary_view if candidate_engine == "experimental_v026" else None,
                    "operation_id": job_id,
                    "audit_url": audit_url,
                    "source_operation_id": source_operation_id,
                }
                if candidate_engine == "experimental_v026":
                    cached_report_path = os.path.join(custom_out_dir, "minimal_multiview_report.json")
                    cached_report = {}
                    if os.path.isfile(cached_report_path):
                        with open(cached_report_path, "r", encoding="utf-8") as report_file:
                            cached_report = json.load(report_file)
                    cached_result.update({
                        "report_url": _api_file_url(
                            model_id, *relative_parts, "minimal_multiview_report.json"
                        ),
                        "multiview_layout": (
                            (cached_report.get("combined_multiview_drawing") or {}).get("layout")
                            or {}
                        ),
                        "multiview_files": {
                            view_name: {
                                f"{extension}_url": _api_file_url(
                                    model_id, *relative_parts, view_name, f"{view_name}.{extension}"
                                )
                                for extension in ("dxf", "pdf", "png")
                            }
                            for view_name in ("front", "top", "right")
                        },
                    })
                cached_result["annotation_settings"] = [_compact_annotation_record_for_audit(record) for record in feature_records]
                cached_result.update(identity_store.record_artifact_and_cases(
                    user=current_user, model_id=model_id, part_id=part_id, feature_records=feature_records,
                    output_files={key: value for key, value in cached_result.items() if key.endswith('_url')},
                    title=(title_info or {}).get('part_name'), tag_ids=storage_tag_ids, learn_cases=False,
                    source_metadata={'candidate_engine': candidate_engine, 'step_sha256': _file_sha256(stp_path), 'operation_id': job_id},
                ))
                cached_job["result"] = cached_result
                _write_annotation_replay_snapshot(job_id, cached_job)
                _persist_annotation_audit(job_id, cached_job)
                return {
                    **cached_result,
                }
        except (OSError, ValueError, json.JSONDecodeError):
            pass
    now = _utc_iso()
    queued_job = {
            "status": "queued",
            "message": "標註工作已加入佇列",
            "current": 0,
            "total": 3,
            "owner_user_id": current_user.id,
            "user": current_user,
            "model_id": model_id,
            "part_id": part_id,
            "step_path": stp_path,
            "feature_records": feature_records,
            "title_info": title_info,
            "storage_tag_ids": storage_tag_ids,
            "part_category": body.get("part_category"),
            "product_family": body.get("product_family"),
            "candidate_engine": candidate_engine,
            "include_half_section": bool(body.get("include_half_section")),
            "primary_view": primary_view,
            "custom_out_dir": custom_out_dir,
            "relative_output_parts": relative_parts,
            "worker_dir": worker_dir,
            "audit_path": audit_path,
            "request_metadata": dict(audit_context.get() or {}),
            "audit_url": audit_url,
            "manifest_path": manifest_path,
            "request_hash": request_hash,
            "output_files": output_files,
            "source_operation_id": source_operation_id,
            "diagnostic_replay": bool(source_operation_id),
            "operation_output_isolated": True,
            "created_at": now,
            "updated_at": now,
            "started_at": None,
            "events": [{
                "at": now,
                "status": "queued",
                "message": "標註工程圖工作已排入佇列",
            }],
        }
    _write_annotation_replay_snapshot(job_id, queued_job)
    _register_annotation_job(job_id, queued_job)
    try:
        _persist_annotation_audit(job_id, queued_job)
        annotation_executor.submit(_run_annotation_job, job_id)
    except Exception:
        _set_annotation_job_state(job_id, status="error", message="標註工作排程失敗")
        raise
    return _annotation_job_status_payload(job_id, annotation_jobs[job_id])


@app.get("/api/annotation/jobs/active")
def get_active_annotation_job(current_user: CurrentUser = Depends(require_user)):
    active = _active_annotation_job_for_user(current_user.id)
    return {
        "status": "ok",
        "job": _annotation_job_status_payload(active[0], active[1]) if active else None,
    }


@app.get("/api/annotation/history/{model_id}/{part_id}")
def get_drawing_history(
    model_id: str,
    part_id: str,
    engine: Literal["legacy_smart", "experimental_v026"] = "legacy_smart",
    current_user: CurrentUser = Depends(require_user),
):
    assert_model_access(current_user, model_id)
    _safe_part_id(part_id)
    if engine == "experimental_v026":
        _require_experimental_engine_admin(current_user)
    return {"drawings": list_drawing_history(
        _safe_output_dir(model_id), current_user.id, part_id, engine,
    )}


@app.get("/api/annotation/jobs/{job_id}")
def get_annotation_job(job_id: str, current_user: CurrentUser = Depends(require_user)):
    with annotation_state_lock:
        job = annotation_jobs.get(job_id)
    if not job or (not current_user.is_admin and job.get("owner_user_id") != current_user.id):
        raise HTTPException(status_code=404, detail="Annotation job not found")
    return _annotation_job_status_payload(job_id, job)


class AdminStressTestRequest(BaseModel):
    fixture_id: str
    engine: Literal["v3_aag", "legacy_smart", "experimental_v026"] = "v3_aag"
    test_mode: Literal["annotation_capacity", "auto_dual_capacity"] = "auto_dual_capacity"
    max_concurrency: int = Field(default=8, ge=1, le=32)
    rounds: int = Field(default=2, ge=1, le=5)
    job_timeout_seconds: int = Field(default=600, ge=30, le=3600)
    exclusive: bool = True


class AdminAutoSafeCapacityRequest(BaseModel):
    fixture_id: Optional[str] = None
    engine: Literal["v3_aag", "legacy_smart", "experimental_v026"] = "v3_aag"
    exclusive: bool = True
    rounds: int = Field(default=2, ge=1, le=3)


class AdminMaintenanceRequest(BaseModel):
    enabled: bool
    reason: str = Field(default="", max_length=500)


class AdminRestartRequest(BaseModel):
    force: bool = False


class AdminApplyCapacityRequest(BaseModel):
    mode: Literal['recommendation', 'verified_peak'] = 'recommendation'


def _active_heavy_job_summary() -> Dict[str, int]:
    with jobs_lock:
        analysis_count = sum(job.get("status") in ACTIVE_JOB_STATUSES for job in jobs.values())
    with annotation_state_lock:
        annotation_count = sum(
            job.get("status") in ANNOTATION_ACTIVE_STATUSES for job in annotation_jobs.values()
        )
    v3_jobs = get_v3_active_jobs_snapshot()
    analysis_count += sum(j.get("kind") == "analysis" for j in v3_jobs)
    annotation_count += sum(j.get("kind") == "annotation" for j in v3_jobs)
    return {"analysis": int(analysis_count), "annotation": int(annotation_count)}


_frontend_build_id_cache: Dict[str, Any] = {"key": None, "build_id": "dev"}


def _get_frontend_build_id() -> str:
    """Return a short SHA-256 fingerprint of dist/index.html (memoized by path/mtime_ns/size)."""
    frontend_dir = globals().get("FRONTEND_DIR") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "frontend",
        "dist",
    )
    index_path = os.path.join(frontend_dir, "index.html")
    try:
        st = os.stat(index_path)
        cache_key = (index_path, st.st_mtime_ns, st.st_size)
    except OSError:
        _frontend_build_id_cache["key"] = None
        _frontend_build_id_cache["build_id"] = "dev"
        return "dev"
    if _frontend_build_id_cache.get("key") == cache_key:
        return str(_frontend_build_id_cache["build_id"])
    try:
        with open(index_path, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()[:12]
    except OSError:
        return "dev"
    _frontend_build_id_cache["key"] = cache_key
    _frontend_build_id_cache["build_id"] = digest
    return digest


_metrics_sampler_lock = threading.Lock()
_metrics_sampler_started = False


def _metrics_sample_interval_seconds() -> int:
    raw = str(os.environ.get("CAD_METRICS_SAMPLE_INTERVAL_SEC", "60") or "60").strip()
    try:
        return max(10, int(raw))
    except ValueError:
        return 60


def _collect_live_metrics_snapshot() -> Dict[str, Any]:
    """Collect a non-blocking live snapshot of active users, CAD jobs, and host resources."""
    summary = presence_service.snapshot().get("summary") or {}
    with jobs_lock:
        analysis = [dict(job) for job in jobs.values() if job.get("status") in ACTIVE_JOB_STATUSES]
    with annotation_state_lock:
        annotations = [dict(job) for job in annotation_jobs.values() if job.get("status") in ANNOTATION_ACTIVE_STATUSES]
    v3_active = get_v3_active_jobs_snapshot()
    active = analysis + annotations + v3_active
    executing = {job["owner_user_id"] for job in active if job.get("owner_user_id") and job.get("status") != "queued"}
    queued = {job["owner_user_id"] for job in active if job.get("owner_user_id") and job.get("status") == "queued"}
    running_jobs_count = sum(1 for job in active if job.get("status") != "queued")
    queued_jobs_count = sum(1 for job in active if job.get("status") == "queued")

    cpu_percent: Optional[float] = None
    memory_percent: Optional[float] = None
    disk_free_gb: Optional[float] = None
    maintenance_mode = False
    try:
        runtime_snap = runtime_control_service.snapshot()
        maintenance_mode = bool(runtime_snap.get("maintenance_mode"))
        resources = runtime_snap.get("resources") if isinstance(runtime_snap.get("resources"), dict) else {}
        if resources.get("cpu_percent") is not None:
            cpu_percent = round(float(resources["cpu_percent"]), 2)
        if resources.get("memory_percent") is not None:
            memory_percent = round(float(resources["memory_percent"]), 2)
        disk_free_bytes = resources.get("disk_free_bytes")
        if disk_free_bytes is None:
            disk_free_bytes = runtime_snap.get("disk_free_bytes")
        if disk_free_bytes is not None:
            disk_free_gb = round(float(disk_free_bytes) / (1024 ** 3), 2)
    except Exception:
        maintenance_mode = bool(getattr(runtime_control_service, "maintenance_mode", False))

    return {
        "sampled_at": _utc_iso(),
        "online_users": int(summary.get("online", 0) or 0),
        "idle_users": int(summary.get("idle", 0) or 0),
        "active_cad_users": len(executing),
        "queued_cad_users": len(queued),
        "running_jobs": int(running_jobs_count),
        "queued_jobs": int(queued_jobs_count),
        "cpu_percent": cpu_percent,
        "memory_percent": memory_percent,
        "disk_free_gb": disk_free_gb,
        "maintenance_mode": maintenance_mode,
    }


def _ensure_system_metrics_sampler_started() -> None:
    global _metrics_sampler_started
    if str(os.environ.get("CAD_DISABLE_METRICS_SAMPLER", "")).strip().lower() in {"1", "true", "yes"}:
        return
    with _metrics_sampler_lock:
        if _metrics_sampler_started:
            return
        _metrics_sampler_started = True

    def _loop() -> None:
        import time as _time

        # Prime host CPU tick delta before initial 3s sample
        try:
            runtime_control_service.snapshot()
        except Exception:
            pass
        _time.sleep(3.0)
        sample_count = 0
        while True:
            try:
                snap = _collect_live_metrics_snapshot()
                identity_store.record_system_metrics_snapshot(
                    online_users=snap["online_users"],
                    idle_users=snap["idle_users"],
                    active_cad_users=snap["active_cad_users"],
                    queued_cad_users=snap["queued_cad_users"],
                    running_jobs=snap["running_jobs"],
                    queued_jobs=snap["queued_jobs"],
                    cpu_percent=snap["cpu_percent"],
                    memory_percent=snap["memory_percent"],
                    disk_free_gb=snap["disk_free_gb"],
                    maintenance_mode=snap["maintenance_mode"],
                )
                sample_count += 1
                if sample_count == 1 or sample_count % 60 == 0:
                    identity_store.run_log_retention_cleanup()
            except Exception:
                pass
            _time.sleep(_metrics_sample_interval_seconds())

    t = threading.Thread(target=_loop, name="system-metrics-sampler", daemon=True)
    t.start()


@app.on_event("startup")
async def _raise_anyio_thread_limiter():
    """Prevent 80+ concurrent engineers from starving FastAPI's default 40-thread pool."""
    try:
        import anyio
        limiter = anyio.to_thread.current_default_thread_limiter()
        target = max(int(os.environ.get("CAD_ANYIO_THREAD_TOKENS", "128")), 64)
        if limiter.total_tokens < target:
            limiter.total_tokens = target
    except Exception:
        pass
    try:
        _ensure_system_metrics_sampler_started()
    except Exception:
        pass


@app.get("/api/system/status")
async def system_status(current_user: CurrentUser = Depends(require_user)):
    """Authenticated aggregate counters only; no names, IPs, jobs or models."""
    summary = presence_service.snapshot()["summary"]
    with jobs_lock:
        analysis = [dict(job) for job in jobs.values() if job.get("status") in ACTIVE_JOB_STATUSES]
    with annotation_state_lock:
        annotations = [dict(job) for job in annotation_jobs.values() if job.get("status") in ANNOTATION_ACTIVE_STATUSES]
    v3_active = get_v3_active_jobs_snapshot()
    active = analysis + annotations + v3_active
    executing = {job["owner_user_id"] for job in active if job.get("owner_user_id") and job.get("status") != "queued"}
    queued = {job["owner_user_id"] for job in active if job.get("owner_user_id") and job.get("status") == "queued"}
    running_jobs_count = sum(1 for job in active if job.get("status") != "queued")
    queued_jobs_count = sum(1 for job in active if job.get("status") == "queued")
    return {
        "status": "ok",
        "maintenance_mode": runtime_control_service.maintenance_mode,
        "online": summary["online"],
        "idle": summary["idle"],
        "executing_users": len(executing),
        "queued_users": len(queued),
        "v3_active_jobs_count": len(v3_active),
        "running_jobs_count": running_jobs_count,
        "queued_jobs_count": queued_jobs_count,
        "frontend_build_id": _get_frontend_build_id(),
    }


def _interrupt_active_jobs_for_forced_restart() -> None:
    completed_at = _utc_iso()
    with jobs_lock:
        analysis_ids = [
            job_id for job_id, job in jobs.items()
            if job.get("status") in ACTIVE_JOB_STATUSES
        ]
    for job_id in analysis_ids:
        _set_job_state(
            job_id,
            status="error",
            message="工作已由管理員強制重新啟動後端而中斷；原模型與暫存輸出均未刪除。",
            completed_at=completed_at,
        )

    with annotation_state_lock:
        annotation_ids = [
            job_id for job_id, job in annotation_jobs.items()
            if job.get("status") in ANNOTATION_ACTIVE_STATUSES
        ]
    for job_id in annotation_ids:
        _set_annotation_job_state(
            job_id,
            status="error",
            error="工作已由管理員強制重新啟動後端而中斷。",
            message="工作已由管理員強制重新啟動後端而中斷。",
            completed_at=completed_at,
        )


@app.get("/api/admin/monitoring/history")
def admin_monitoring_history(
    range: str = Query("24h"),
    admin: CurrentUser = Depends(require_admin),
):
    range_key = str(range or "24h").strip().lower()
    if range_key not in {"24h", "7d", "30d"}:
        raise HTTPException(
            status_code=400,
            detail="Invalid range parameter; expected one of: 24h, 7d, 30d",
        )
    history = identity_store.get_system_monitoring_history(range_key=range_key)
    return {
        "status": "ok",
        **history,
        "live": _collect_live_metrics_snapshot(),
        "sampler_interval_seconds": _metrics_sample_interval_seconds(),
    }


@app.get("/api/admin/runtime")
def admin_runtime_status(admin: CurrentUser = Depends(require_admin)):
    active = _active_heavy_job_summary()
    v3_jobs = get_v3_active_jobs_snapshot()
    with jobs_lock:
        analysis_queued = sum(job.get("status") == "queued" for job in jobs.values())
    with annotation_state_lock:
        annotation_queued = sum(job.get("status") == "queued" for job in annotation_jobs.values())
    analysis_queued += sum(j.get("kind") == "analysis" and j.get("status") == "queued" for j in v3_jobs)
    annotation_queued += sum(j.get("kind") == "annotation" and j.get("status") == "queued" for j in v3_jobs)
    return {
        "status": "ok",
        "runtime": runtime_control_service.snapshot(),
        "concurrency": identity_store.cad_concurrency_limits(),
        "active_heavy_jobs": active,
        "v3_active_jobs": v3_jobs,
        "queued_jobs": {"analysis": analysis_queued, "annotation": annotation_queued},
        "active_slots": {
            "analysis": analysis_slots.active,
            "annotation": annotation_slots.active,
            "experimental_shadow": shadow_analysis_slots.active,
        },
        "stress_test": {
            "active_run_id": stress_test_service.active_run_id,
            "exclusive_mode": stress_test_service.exclusive_mode,
        },
    }


@app.get("/api/admin/workforce")
def admin_workforce_dashboard(admin: CurrentUser = Depends(require_admin)):
    presence = presence_service.snapshot()
    with jobs_lock:
        analysis_items = [
            (job_id, dict(job)) for job_id, job in jobs.items()
            if job.get("status") in ACTIVE_JOB_STATUSES
        ]
    with annotation_state_lock:
        annotation_items = [
            (job_id, dict(job)) for job_id, job in annotation_jobs.items()
            if job.get("status") in ANNOTATION_ACTIVE_STATUSES
        ]

    v3_active = get_v3_active_jobs_snapshot()
    for v3_job in v3_active:
        v3_jid = str(v3_job.get("job_id") or "")
        if not v3_jid:
            continue
        if v3_job.get("kind") == "annotation":
            annotation_items.append((v3_jid, dict(v3_job)))
        else:
            analysis_items.append((v3_jid, dict(v3_job)))

    analysis_queue = {
        job_id: index for index, (job_id, _) in enumerate(
            sorted(
                ((job_id, job) for job_id, job in analysis_items if job.get("status") == "queued"),
                key=lambda item: item[1].get("created_at", ""),
            ),
            start=1,
        )
    }
    annotation_queue = {
        job_id: index for index, (job_id, _) in enumerate(
            sorted(
                ((job_id, job) for job_id, job in annotation_items if job.get("status") == "queued"),
                key=lambda item: item[1].get("created_at", ""),
            ),
            start=1,
        )
    }

    capacity: dict[str, Any] = {}
    latest_runs = stress_test_service.list_runs(limit=1)
    if latest_runs:
        capacity = dict((latest_runs[0].get("report") or {}).get("capacity_planning") or {})
    pool_capacity = {
        str(item.get("workload")): item for item in (capacity.get("pools") or [])
    }

    job_rows = []
    for workload, items, positions in (
        ("analysis", analysis_items, analysis_queue),
        ("annotation", annotation_items, annotation_queue),
    ):
        pool = pool_capacity.get(workload) or {}
        slots = int(
            pool.get("recommended_active_slots")
            or (_analysis_capacity() if workload == "analysis" else _annotation_capacity())
        )
        average_seconds = float(pool.get("measured_average_job_seconds") or 0.0)
        for job_id, job in items:
            position = int(positions.get(job_id) or 0)
            estimated_wait = (
                ((position + max(1, slots) - 1) // max(1, slots)) * average_seconds
                if position else 0.0
            )
            job_rows.append({
                "job_id": job_id,
                "user_id": job.get("owner_user_id"),
                "workload": workload,
                "engine": job.get("engine"),
                "operation": job.get("operation"),
                "status": job.get("status"),
                "message": job.get("message") or job.get("operation"),
                "model_id": job.get("model_id") or job.get("requested_model_id"),
                "part_id": job.get("part_id"),
                "filename": job.get("filename"),
                "created_at": job.get("created_at"),
                "started_at": job.get("started_at"),
                "queue_position": position,
                "estimated_wait_seconds": round(estimated_wait, 3),
            })

    jobs_by_user: dict[str, list[dict[str, Any]]] = {}
    for row in job_rows:
        jobs_by_user.setdefault(str(row.get("user_id") or ""), []).append(row)
    users = []
    for user in presence["users"]:
        user_jobs = jobs_by_user.get(user["user_id"], [])
        users.append({**user, "jobs": user_jobs})

    runtime = runtime_control_service.snapshot()
    resources = runtime.get("resources") or {}
    queue_counts = {
        "analysis": len(analysis_queue),
        "annotation": len(annotation_queue),
    }
    alerts = []
    for code, value, threshold, message in (
        ("CPU_HIGH", resources.get("cpu_percent"), 85.0, "CPU 使用率已超過 85%"),
        ("MEMORY_HIGH", resources.get("memory_percent"), 90.0, "記憶體使用率已超過 90%"),
        ("DISK_HIGH", resources.get("disk_percent"), 90.0, "磁碟使用率已超過 90%"),
    ):
        if value is not None and float(value) >= threshold:
            alerts.append({"code": code, "severity": "warning", "message": message, "value": value})
    for workload in ("analysis", "annotation"):
        pool = pool_capacity.get(workload) or {}
        slots = int(pool.get("recommended_active_slots") or 0)
        if slots and queue_counts[workload] >= slots * 2:
            alerts.append({
                "code": f"{workload.upper()}_QUEUE_HIGH",
                "severity": "warning",
                "message": f"{workload} 排隊已達建議同時容量的兩倍",
                "value": queue_counts[workload],
            })
    if not runtime["process_control"]["supervisor_available"]:
        alerts.append({
            "code": "SUPERVISOR_UNAVAILABLE",
            "severity": "error",
            "message": "後端未受 supervisor 管理，無法安全遠端重啟",
        })

    return {
        "status": "ok",
        "sampled_at": presence["sampled_at"],
        "summary": {
            **presence["summary"],
            "active_cad_users": len({row["user_id"] for row in job_rows if row.get("user_id") and row["status"] != "queued"}),
            "queued_cad_users": len({row["user_id"] for row in job_rows if row.get("user_id") and row["status"] == "queued"}),
            "active_jobs": sum(row["status"] != "queued" for row in job_rows),
            "queued_jobs": sum(row["status"] == "queued" for row in job_rows),
            "v3_active_jobs_count": len(v3_active),
        },
        "users": users,
        "jobs": sorted(job_rows, key=lambda item: item.get("created_at") or "", reverse=True),
        "trend": presence["trend"],
        "live_activities": presence_service.activities(limit=300),
        "capacity": capacity,
        "alerts": alerts,
    }


@app.post("/api/admin/runtime/maintenance")
def admin_set_runtime_maintenance(
    payload: AdminMaintenanceRequest,
    admin: CurrentUser = Depends(require_admin),
):
    active = _active_heavy_job_summary()
    if payload.enabled and any(active.values()):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "HEAVY_JOBS_ACTIVE",
                "message": "仍有重型工作執行中；請等待完成後再停止接單",
                "active_heavy_jobs": active,
            },
        )
    state = runtime_control_service.set_maintenance(payload.enabled, admin.id, payload.reason)
    return {"status": "ok", "runtime": state}


@app.post("/api/admin/runtime/restart")
def admin_restart_runtime(
    payload: Optional[AdminRestartRequest] = Body(default=None),
    admin: CurrentUser = Depends(require_admin),
):
    active = _active_heavy_job_summary()
    force = bool(payload and payload.force)
    if stress_test_service.active_run_id or (any(active.values()) and not force):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "SYSTEM_BUSY",
                "message": "仍有 CAD 工作或壓力測試執行中，不能重新啟動後端",
                "active_heavy_jobs": active,
                "stress_test_run_id": stress_test_service.active_run_id,
            },
        )
    if force and any(active.values()):
        _interrupt_active_jobs_for_forced_restart()
    try:
        result = runtime_control_service.request_restart()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"status": "accepted", "supervisor": result}


@app.get("/api/admin/stress-tests/config")
def admin_stress_test_config(admin: CurrentUser = Depends(require_admin)):
    settings = identity_store.cad_concurrency_limits()
    return {
        "status": "ok",
        "fixtures": stress_test_service.fixture_catalog(),
        "host_profile": stress_test_service.host_profile(probe_limit=STRESS_TEST_PROBE_LIMIT),
        "concurrency": settings,
        "probe_max_concurrency": STRESS_TEST_PROBE_LIMIT,
        "active_run_id": stress_test_service.active_run_id,
        "exclusive_mode": stress_test_service.exclusive_mode,
        "active_heavy_jobs": _active_heavy_job_summary(),
    }


@app.post("/api/admin/stress-tests/auto-safe")
def admin_start_auto_safe_stress_test(
    payload: Optional[AdminAutoSafeCapacityRequest] = Body(default=None),
    request: Request = None,
    admin: CurrentUser = Depends(require_admin),
):
    """One-click auto safe capacity detection for this host (defaults to V3 AAG dual-pool)."""
    req = payload or AdminAutoSafeCapacityRequest()
    settings = identity_store.cad_concurrency_limits()
    profile = stress_test_service.host_profile(probe_limit=STRESS_TEST_PROBE_LIMIT)
    fixture_id = req.fixture_id or profile.get("default_fixture_id")
    if not fixture_id:
        raise HTTPException(
            status_code=400,
            detail="模型目錄目前沒有可供自動檢測的 STEP 模型，請先上傳至少一個模型。",
        )
    active = _active_heavy_job_summary()
    if any(active.values()):
        raise HTTPException(status_code=409, detail={
            "code": "HEAVY_JOBS_ACTIVE",
            "message": f"目前仍有使用者正在分析或出圖（分析 {active['analysis']} 筆、出圖 {active['annotation']} 筆），請等待全部作業完成後再啟動壓力測試",
            "active_heavy_jobs": active,
        })
    health_url = f"{str(request.base_url).rstrip('/')}/api/health"
    probe_ceiling = max(2, min(STRESS_TEST_PROBE_LIMIT, int(profile.get("recommended_probe_ceiling") or 6)))
    try:
        run = stress_test_service.start(
            fixture_id=fixture_id,
            engine=req.engine,
            test_mode="auto_dual_capacity",
            max_concurrency=probe_ceiling,
            rounds=req.rounds,
            job_timeout_seconds=600,
            health_url=health_url,
            settings_before=settings,
            exclusive=True,
            requested_by=admin.id,
        )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"status": "ok", "run": run, "host_profile": profile}


@app.get("/api/admin/stress-tests")
def admin_list_stress_tests(admin: CurrentUser = Depends(require_admin)):
    return {"status": "ok", "runs": stress_test_service.list_runs()}


@app.post("/api/admin/stress-tests")
def admin_start_stress_test(
    payload: AdminStressTestRequest,
    request: Request,
    admin: CurrentUser = Depends(require_admin),
):
    settings = identity_store.cad_concurrency_limits()
    if payload.max_concurrency > STRESS_TEST_PROBE_LIMIT:
        raise HTTPException(
            status_code=400,
            detail=f"max_concurrency cannot exceed stress-test probe limit {STRESS_TEST_PROBE_LIMIT}",
        )
    active = _active_heavy_job_summary()
    if any(active.values()):
        raise HTTPException(status_code=409, detail={
            "code": "HEAVY_JOBS_ACTIVE",
            "message": f"目前仍有使用者正在分析或出圖（分析 {active['analysis']} 筆、出圖 {active['annotation']} 筆），請等待全部作業完成後再啟動壓力測試",
            "active_heavy_jobs": active,
        })
    health_url = f"{str(request.base_url).rstrip('/')}/api/health"
    try:
        run = stress_test_service.start(
            fixture_id=payload.fixture_id,
            engine=payload.engine,
            test_mode=payload.test_mode,
            max_concurrency=payload.max_concurrency,
            rounds=payload.rounds,
            job_timeout_seconds=payload.job_timeout_seconds,
            health_url=health_url,
            settings_before=settings,
            exclusive=True,
            requested_by=admin.id,
        )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"status": "ok", "run": run}


@app.get("/api/admin/stress-tests/{run_id}")
def admin_get_stress_test(run_id: str, admin: CurrentUser = Depends(require_admin)):
    try:
        return {"status": "ok", "run": stress_test_service.get(run_id)}
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.delete("/api/admin/stress-tests/{run_id}")
def admin_delete_stress_test(run_id: str, admin: CurrentUser = Depends(require_admin)):
    try:
        deleted = stress_test_service.delete(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, RuntimeError, OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"status": "ok", **deleted}


@app.post("/api/admin/stress-tests/{run_id}/stop")
def admin_stop_stress_test(run_id: str, admin: CurrentUser = Depends(require_admin)):
    try:
        return {"status": "ok", "run": stress_test_service.request_stop(run_id)}
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/admin/stress-tests/{run_id}/apply-recommendation")
def admin_apply_stress_recommendation(
    run_id: str,
    payload: Optional[AdminApplyCapacityRequest] = Body(default=None),
    admin: CurrentUser = Depends(require_admin),
):
    if stress_test_service.active_run_id:
        raise HTTPException(status_code=409, detail='壓力測試執行中，請完成後再套用容量。')
    try:
        selection = stress_test_service.capacity_selection(run_id, payload.mode if isinstance(payload, AdminApplyCapacityRequest) else 'recommendation')
    except (ValueError, RuntimeError, TypeError, KeyError, OSError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    current = identity_store.cad_concurrency_limits()
    recommended_analysis = selection['analysis_max_concurrency'] or current['analysis_max_concurrency']
    recommended_annotation = selection['annotation_max_concurrency']
    settings = identity_store.set_cad_concurrency_limits(
        recommended_analysis,
        recommended_annotation,
        admin.id,
        verified_analysis_limit=recommended_analysis,
        verified_annotation_limit=recommended_annotation,
        verified_hard_limit=max(recommended_analysis, recommended_annotation),
    )
    return {
        "status": "ok",
        "applied_from_run_id": run_id,
        "settings": settings,
        "scope": selection['scope'],
        "mode": selection['mode'],
        "restart_required": False,
    }


@app.post("/api/admin/stress-tests/{run_id}/restore-settings")
def admin_restore_stress_settings(
    run_id: str,
    admin: CurrentUser = Depends(require_admin),
):
    try:
        previous = stress_test_service.settings_before(run_id)
        settings = identity_store.set_cad_concurrency_limits(
            int(previous["analysis_max_concurrency"]),
            int(previous["annotation_max_concurrency"]),
            admin.id,
        )
    except (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=409, detail=f"Cannot restore settings: {exc}") from exc
    return {"status": "ok", "restored_from_run_id": run_id, "settings": settings}


@app.post("/api/admin/operation-logs/{operation_id}/replay")
def replay_annotation_operation(
    operation_id: str,
    admin: CurrentUser = Depends(require_admin),
):
    source = load_operation_replay_source(operation_id)
    if not source:
        raise HTTPException(status_code=404, detail="Operation replay source not found")
    audit = source.get("audit") or {}
    original_request = audit.get("request") or {}
    worker_request = source.get("worker_request") or {}
    engine_kind = str(
        original_request.get("candidate_engine")
        or worker_request.get("candidate_engine")
        or ""
    ).strip()
    if engine_kind == "v3_aag" or isinstance(worker_request.get("v3_params"), dict):
        return submit_v3_replay_job(admin, operation_id, worker_request)
    feature_records = worker_request.get("feature_records")
    if not isinstance(feature_records, list):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "REPLAY_INPUT_UNAVAILABLE",
                "message": "此紀錄沒有完整的特徵與參數快照，無法安全重跑",
            },
        )
    body = {
        "model_id": original_request.get("model_id"),
        "part_id": original_request.get("part_id") or worker_request.get("part_id"),
        "candidate_engine": original_request.get("candidate_engine")
        or worker_request.get("candidate_engine")
        or ("experimental_v026" if worker_request.get("action") == "experimental_render" else "legacy_smart"),
        "include_half_section": bool(
            original_request.get("include_half_section")
            or worker_request.get("include_half_section")
        ),
        "feature_records": feature_records,
        "title_info": worker_request.get("title_info") or original_request.get("title_info") or {},
        "storage_tag_ids": [],
        "part_category": original_request.get("part_category"),
        "product_family": original_request.get("product_family"),
    }
    if not body["model_id"] or not body["part_id"]:
        raise HTTPException(status_code=409, detail="Replay model or part reference is unavailable")
    return _submit_custom_annotation_drawing(
        body,
        admin,
        source_operation_id=operation_id,
        force_render=True,
    )


candidate_cache = CandidateCache()


def _read_candidate_cache(
    cache_path: str,
    signature: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    if not os.path.exists(cache_path):
        return None
    try:
        with open(cache_path, "r", encoding="utf-8") as cache_file:
            cached = json.load(cache_file)
        if cached.get("signature") != signature:
            return None
        response = dict(cached.get("response") or {})
        response["cached"] = True
        return response
    except (OSError, json.JSONDecodeError, TypeError):
        return None


def _write_candidate_cache(
    cache_path: str,
    signature: Dict[str, Any],
    response: Dict[str, Any],
) -> None:
    os.makedirs(os.path.dirname(cache_path), exist_ok=True)
    temporary = f"{cache_path}.{uuid.uuid4().hex}.tmp"
    with open(temporary, "w", encoding="utf-8") as cache_file:
        json.dump(
            {"signature": signature, "response": response},
            cache_file,
            ensure_ascii=False,
            indent=2,
            default=str,
        )
    os.replace(temporary, cache_path)


def _candidate_annotation_rules_impl(
    model_id: str,
    part_id: str,
    candidate_engine: Literal["legacy_smart", "experimental_v026"] = "legacy_smart",
    force_refresh: bool = False,
):
    """
    為指定零件動態掃描並產出所有候選標註規則 (Candidate Dimension Rules)
    """
    _reject_heavy_work_during_exclusive_stress_test()
    output_dir = _safe_output_dir(model_id)
    _safe_part_id(part_id)

    stp_candidates = [
        os.path.join(output_dir, "_parts", f"{part_id}.stp"),
        os.path.join(output_dir, "_parts", f"{part_id}.step"),
        os.path.join(output_dir, f"{part_id}.stp"),
        os.path.join(output_dir, f"{part_id}.step"),
    ]
    stp_path = None
    for p in stp_candidates:
        if os.path.exists(p):
            stp_path = p
            break

    if not stp_path:
        raise HTTPException(status_code=404, detail=f"STEP file for {part_id} not found")

    cache_path = os.path.join(
        output_dir, "_candidate_rules", candidate_engine, part_id, "candidate_rules.json"
    )
    # Waiting callers recheck the disk entry after the first worker finishes.
    # Do not consume a CAD slot for cache hits or identical waiting requests.
    with candidate_cache.single_flight(cache_path):
        signature = candidate_cache.signature(stp_path, candidate_engine, REPO_ROOT)
        cached = None if force_refresh else _read_candidate_cache(cache_path, signature)
        if cached is not None:
            return cached

        acquired = False
        try:
            if candidate_engine == "experimental_v026":
                limiter = shadow_analysis_slots
                limit_provider = lambda: EXPERIMENTAL_SHADOW_MAX_WORKERS
                worker_action = "experimental_candidates"
            else:
                limiter = annotation_slots
                limit_provider = _annotation_capacity
                worker_action = "candidates"
            limiter.acquire(limit_provider, blocking=True)
            acquired = True
            worker_result = _run_cad_annotation_worker(
                {
                    "action": worker_action,
                    "step_path": stp_path,
                    "part_id": part_id,
                },
                os.path.join(output_dir, "_worker_jobs", f"candidates_{uuid.uuid4().hex}"),
            )
            response = {
                "status": "ok",
                "model_id": model_id,
                "part_id": part_id,
                "rules": worker_result.get("rules", []),
                "worker_pid": worker_result.get("pid"),
                "candidate_engine": worker_result.get("candidate_engine") or "legacy_smart",
                "candidate_schema_version": worker_result.get("candidate_schema_version") or 1,
                "analysis_method": worker_result.get("analysis_method"),
                "summary": worker_result.get("summary") or {
                    "total": len(worker_result.get("rules", [])),
                },
                "cached": False,
            }
            if signature == candidate_cache.signature(stp_path, candidate_engine, REPO_ROOT):
                _write_candidate_cache(cache_path, signature, response)
            return response
        except Exception as e:
            print(f"Candidate rules extraction error: {e}")
            import traceback
            traceback.print_exc()
            raise HTTPException(status_code=500, detail=str(e))
        finally:
            if acquired:
                limiter.release()


@app.get("/api/annotation/candidate-rules/{model_id}/{part_id}")
def get_candidate_annotation_rules(
    model_id: str,
    part_id: str,
    engine: Literal["legacy_smart", "experimental_v026"] = "legacy_smart",
    refresh: bool = False,
    current_user: CurrentUser = Depends(require_user),
):
    # Both legacy_smart (V1) and experimental_v026 (V2) are now archived and admin-only!
    _require_archive_engine_admin(current_user, engine)
    if refresh and not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Administrator access required for re-analysis")
    assert_model_access(current_user, model_id)
    return _candidate_annotation_rules_impl(
        model_id,
        part_id,
        engine,
        force_refresh=refresh,
    )


@app.get("/api/features/{model_id}/{part_id}")
def get_part_features(
    model_id: str,
    part_id: str,
    refresh: bool = False,
    current_user: CurrentUser = Depends(require_user),
):
    """
    動態取得或即時提取任何零件的完整 3D 機械特徵清單
    若無快取或為舊版 2D 格式，會自動載入實體 STEP 進行即時提取並更新快取
    """
    assert_model_access(current_user, model_id)
    if refresh and not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Administrator access required for re-analysis")
    output_dir = _safe_output_dir(model_id)
    _safe_part_id(part_id)

    parts_map = build_parts_map(output_dir, model_id)
    part_entry = parts_map.get(part_id, {})

    feature_json_rel = part_entry.get("features_json")
    part_stl_path = os.path.join(output_dir, "_parts", f"{part_id}.stl")
    part_stl_url = (
        _api_file_url(model_id, "_parts", f"{part_id}.stl")
        if os.path.exists(part_stl_path)
        else None
    )
    json_path = None
    if feature_json_rel:
        json_path = os.path.join(output_dir, os.path.basename(feature_json_rel))
    else:
        json_path = os.path.join(output_dir, f"{part_id}_feature_records.json")

    # 1. 檢查快取是否有有效 3D 特徵 (center 必須為 3D 座標)
    if not refresh and json_path and os.path.exists(json_path):
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                records = normalize_canonical_feature_records(json.load(f))
            if isinstance(records, list) and len(records) > 0:
                has_3d = any(
                    isinstance(r.get("geometry"), dict) and
                    isinstance(r.get("geometry", {}).get("center"), list) and
                    len(r.get("geometry", {}).get("center", [])) >= 3
                    for r in records
                )
                if has_3d:
                    return {
                        "status": "ok",
                        "records": records,
                        "source": "cache",
                        "stl_url": part_stl_url,
                    }
        except Exception:
            pass

    # 2. 若無 3D 快取，即時從實體 STEP 進行 OpenCASCADE 幾何拓撲動態提取
    stp_candidates = [
        os.path.join(output_dir, "_parts", f"{part_id}.stp"),
        os.path.join(output_dir, f"{part_id}.stp"),
        os.path.join(MODELS_DIR, f"{model_id}.stp"),
        os.path.join(MODELS_DIR, f"{model_id.replace('_batch', '')}.stp"),
    ]

    for stp_path in stp_candidates:
        if os.path.exists(stp_path):
            try:
                shape = load_step(stp_path)
                if shape and not shape.IsNull():
                    records = extract_canonical_features(shape, part_hint=part_id).records
                    save_path = json_path or os.path.join(output_dir, f"{part_id}_feature_records.json")
                    with open(save_path, "w", encoding="utf-8") as f:
                        json.dump(records, f, indent=2, ensure_ascii=False)
                    if refresh and not os.path.exists(part_stl_path):
                        try:
                            from OCC.Core.StlAPI import StlAPI_Writer

                            temporary_stl = f"{part_stl_path}.{uuid.uuid4().hex}.tmp.stl"
                            if StlAPI_Writer().Write(shape, temporary_stl):
                                os.replace(temporary_stl, part_stl_path)
                                part_stl_url = _api_file_url(
                                    model_id, "_parts", f"{part_id}.stl"
                                )
                            elif os.path.exists(temporary_stl):
                                os.remove(temporary_stl)
                        except Exception as stl_error:
                            print(f"Dynamic STL regeneration failed for {stp_path}: {stl_error}")
                    return {
                        "status": "ok",
                        "records": records,
                        "source": "dynamic_extracted",
                        "stl_url": part_stl_url,
                    }
            except Exception as e:
                print(f"Dynamic feature extraction failed for {stp_path}: {e}")

    # Fallback
    if json_path and os.path.exists(json_path):
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                return {
                    "status": "ok",
                    "records": json.load(f),
                    "source": "2d_fallback",
                    "stl_url": part_stl_url,
                }
        except Exception:
            pass

    return {"status": "ok", "records": [], "source": "none", "stl_url": part_stl_url}


def _build_drawing_package(model_id: str, user_id: Optional[str] = None) -> dict:
    output_dir = _safe_output_dir(model_id)
    parts_map = build_parts_map(output_dir, model_id)
    parts = {}

    for part_id, entry in parts_map.items():
        package_entry = {
            "part_id": part_id,
            "main": {
                key: entry[key]
                for key in ("pdf", "svg", "png", "dxf", "stl")
                if key in entry
            },
            "views": _view_urls(entry),
            "feature_layer": {
                key.replace("features_", ""): entry[key]
                for key in ("features_pdf", "features_svg", "features_json")
                if key in entry
            },
        }

        annotations_path = _annotation_path(output_dir, part_id, user_id) if user_id else None
        if annotations_path and os.path.exists(annotations_path):
            package_entry["external_annotations"] = _api_file_url(
                model_id, "_users", user_id, "_annotations", os.path.basename(annotations_path)
            )

        parts[part_id] = package_entry

    tree_path = os.path.join(output_dir, "_parts", "assembly_tree.json")
    tree_data = None
    if os.path.exists(tree_path):
        with open(tree_path, "r", encoding="utf-8") as f:
            tree_data = json.load(f)

    return {
        "model_id": model_id,
        "output_dir": model_id,
        "tree": tree_data,
        "parts": parts,
    }


def _resolve_model_reanalysis_source(model_id: str) -> tuple[str, Optional[Dict[str, Any]]]:
    """Locate the retained full-model STEP used by the original analysis."""
    output_dir = _safe_output_dir(model_id)
    registration = identity_store.model_registration(model_id)
    candidates: List[str] = []

    if registration:
        owner_id = str(registration.get("owner_user_id") or "")
        source_filename = os.path.basename(str(registration.get("source_filename") or ""))
        owner_root = os.path.join(MODELS_DIR, "_users", owner_id)
        if owner_id and source_filename and os.path.isdir(owner_root):
            candidates.append(os.path.join(owner_root, source_filename))
            model_stem = model_id[:-6] if model_id.endswith("_batch") else model_id
            job_hint = model_stem.rsplit("_", 1)[-1].lower()
            for child in os.listdir(owner_root):
                child_path = os.path.join(owner_root, child)
                if os.path.isdir(child_path) and child.lower().startswith(job_hint):
                    candidates.append(os.path.join(child_path, source_filename))
            for root, _dirs, files in os.walk(owner_root):
                if source_filename in files:
                    candidates.append(os.path.join(root, source_filename))

    candidates.extend([
        os.path.join(output_dir, "_parts", "_full_assembly.stp"),
        os.path.join(output_dir, "_parts", "_full_assembly.step"),
    ])
    seen = set()
    for candidate in candidates:
        normalized = os.path.normcase(os.path.abspath(candidate))
        if normalized in seen:
            continue
        seen.add(normalized)
        if os.path.isfile(candidate) and os.path.splitext(candidate)[1].lower() in {".stp", ".step"}:
            return candidate, registration
    raise HTTPException(
        status_code=409,
        detail={
            "code": "SOURCE_STEP_UNAVAILABLE",
            "message": "找不到此模型保留的原始 STEP，無法執行完整重新解析。",
        },
    )


def _active_reanalysis_for_model(model_id: str) -> Optional[tuple[str, Dict[str, Any]]]:
    with jobs_lock:
        active = [
            (job_id, job)
            for job_id, job in jobs.items()
            if job.get("job_type") == "model_reanalysis"
            and job.get("requested_model_id") == model_id
            and job.get("status") in ACTIVE_JOB_STATUSES
        ]
    return min(active, key=lambda item: item[1].get("created_at", "")) if active else None


def _reanalysis_status_path(job_id: str) -> str:
    safe_job_id = str(uuid.UUID(job_id))
    return os.path.join(OUTPUT_DIR, "_system", "reanalysis_jobs", f"{safe_job_id}.json")


def _persist_reanalysis_status(job_id: str, job: Dict[str, Any]) -> None:
    payload = {
        key: job.get(key)
        for key in (
            "job_type", "status", "message", "total", "current", "filename",
            "owner_user_id", "requested_model_id", "output_dir", "created_at",
            "updated_at", "started_at", "completed_at",
        )
    }
    payload["job_id"] = job_id
    _atomic_json_write(_reanalysis_status_path(job_id), payload)


def _load_reanalysis_status(job_id: str) -> Optional[Dict[str, Any]]:
    try:
        path = _reanalysis_status_path(job_id)
    except ValueError:
        return None
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as status_file:
            payload = json.load(status_file)
        return payload if isinstance(payload, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _replace_model_output_directory(
    source: str,
    destination: str,
    *,
    timeout_seconds: int = 30,
) -> None:
    """Run a potentially blocking Windows directory rename outside the API process."""
    parent = os.path.dirname(os.path.abspath(source))
    result_path = os.path.join(parent, f"._swap_result_{uuid.uuid4().hex}.json")
    try:
        completed = subprocess.run(
            [
                sys.executable,
                MODEL_OUTPUT_SWAP_WORKER,
                "--source", source,
                "--destination", destination,
                "--result", result_path,
            ],
            cwd=REPO_ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=max(5, timeout_seconds),
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(
            f"模型輸出目錄切換超過 {timeout_seconds} 秒；可能仍有 Windows 檔案鎖"
        ) from exc
    try:
        with open(result_path, "r", encoding="utf-8") as result_file:
            payload = json.load(result_file)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"模型輸出目錄切換程序未回傳有效結果（exit={completed.returncode}）"
        ) from exc
    finally:
        try:
            os.remove(result_path)
        except OSError:
            pass
    if completed.returncode != 0 or payload.get("status") != "ok":
        raise RuntimeError(
            f"模型輸出目錄切換失敗：{payload.get('error_type') or 'UNKNOWN'}: "
            f"{payload.get('error') or 'no detail'}"
        )


def _run_model_output_operation(
    arguments: List[str],
    result_parent: str,
    *,
    timeout_seconds: int,
) -> Dict[str, Any]:
    """Run a blocking model-output operation behind a killable process boundary."""
    result_path = os.path.join(result_parent, f"._swap_result_{uuid.uuid4().hex}.json")
    try:
        completed = subprocess.run(
            [sys.executable, MODEL_OUTPUT_SWAP_WORKER, *arguments, "--result", result_path],
            cwd=REPO_ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=max(5, timeout_seconds),
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(
            f"Model output operation exceeded {timeout_seconds} seconds and was terminated."
        ) from exc
    try:
        with open(result_path, "r", encoding="utf-8") as result_file:
            payload = json.load(result_file)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Model output worker returned no valid result (exit={completed.returncode})."
        ) from exc
    finally:
        try:
            os.remove(result_path)
        except OSError:
            pass
    if completed.returncode != 0 or payload.get("status") != "ok":
        raise RuntimeError(
            f"Model output operation failed ({payload.get('error_type') or 'UNKNOWN'}): "
            f"{payload.get('error') or 'no detail'}"
        )
    return payload


def _promote_model_reanalysis_output(
    staging: str,
    current: str,
    backup: str,
    *,
    timeout_seconds: int = 120,
) -> None:
    _run_model_output_operation(
        [
            "--operation", "promote",
            "--staging", staging,
            "--current", current,
            "--backup", backup,
        ],
        os.path.dirname(os.path.abspath(current)),
        timeout_seconds=timeout_seconds,
    )


def _remove_model_output_directory(target: str, *, timeout_seconds: int = 30) -> None:
    _run_model_output_operation(
        ["--operation", "remove", "--target", target],
        os.path.dirname(os.path.abspath(target)),
        timeout_seconds=timeout_seconds,
    )


def _run_isolated_batch_generate(
    job_id: str,
    source: str,
    target_dir: str,
    *,
    assembly_name: str = "組合件",
    timeout_seconds: int = MODEL_REANALYSIS_TIMEOUT_SECONDS,
    label: str = "Model upload batch",
) -> None:
    """Run ``batch_generate`` (OpenCASCADE + svglib + pypdfium2) in an isolated child OS process.

    Prevents native C/C++ thread-safety crashes (e.g. concurrent ``pypdfium2`` SIGTRAP / -5)
    or OOMs in one upload from ever crashing the main FastAPI server or impacting other users,
    while polling ``progress_path`` every 0.35s for live UI progress updates.
    """
    state_dir = os.path.dirname(_reanalysis_status_path(job_id))
    result_path = os.path.join(state_dir, f"{job_id}.worker-result.json")
    progress_path = os.path.join(state_dir, f"{job_id}.worker-progress.json")
    log_path = os.path.join(state_dir, f"{job_id}.worker.log")
    os.makedirs(state_dir, exist_ok=True)
    for stale in (result_path, progress_path):
        try:
            if os.path.exists(stale):
                os.remove(stale)
        except OSError:
            pass

    cmd = [
        sys.executable,
        MODEL_REANALYSIS_WORKER,
        "--source", source,
        "--staging", target_dir,
        "--progress", progress_path,
        "--result", result_path,
        "--assembly-name", assembly_name,
    ]
    import time as _time

    last_progress_sig = None
    deadline = _time.monotonic() + max(30, int(timeout_seconds))
    with open(log_path, "w", encoding="utf-8") as log_file:
        proc = subprocess.Popen(
            cmd,
            cwd=REPO_ROOT,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        while proc.poll() is None:
            if _time.monotonic() > deadline:
                try:
                    proc.terminate()
                    proc.wait(timeout=3.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=3.0)
                    except Exception:
                        pass
                raise RuntimeError(
                    "STEP 初始解析超過上限時間，系統已自動終止並釋放算力（不影響其他使用者），請檢查檔案大小或稍後重試。"
                )
            try:
                if os.path.isfile(progress_path):
                    with open(progress_path, "r", encoding="utf-8") as pf:
                        prog = json.load(pf)
                    sig = (prog.get("total"), prog.get("current"), prog.get("message"))
                    if sig != last_progress_sig:
                        last_progress_sig = sig
                        _set_job_state(
                            job_id,
                            total=prog.get("total", 0),
                            current=prog.get("current", 0),
                            message=prog.get("message", "處理模型中..."),
                        )
            except (OSError, json.JSONDecodeError):
                pass
            _time.sleep(0.35)
        rc = proc.returncode

    def _is_native_crash_exit(code: int) -> bool:
        return (
            code < 0
            or code >= 128
            or code in (133, 134, 139, -5, -6, -11, 3221225477, -1073741819, 3221225725, -1073741571)
        )

    def _read_concise_worker_tail() -> str:
        try:
            with open(log_path, "r", encoding="utf-8", errors="ignore") as lf:
                lines = [ln.strip() for ln in lf.read().splitlines() if ln.strip()]
            return lines[-1][:180] if lines else ""
        except OSError:
            return ""

    payload: Optional[Dict[str, Any]] = None
    try:
        with open(result_path, "r", encoding="utf-8") as result_file:
            parsed = json.load(result_file)
            if isinstance(parsed, dict):
                payload = parsed
    except (OSError, json.JSONDecodeError) as exc:
        if _is_native_crash_exit(rc):
            raise RuntimeError(
                "此 STEP 模型在初始幾何解析時發生底層異常中斷，系統已自動隔離保護伺服器"
                "（不影響其他使用者與排隊任務），請檢查 STEP 檔案完整性或重試。"
                f" (worker terminated unexpectedly) [exit={rc}]"
            ) from exc
        tail = _read_concise_worker_tail()
        detail_suffix = f"：{tail}" if tail else ""
        raise RuntimeError(
            "STEP 初始解析背景行程異常中止，系統已自動隔離保護伺服器（不影響其他使用者與排隊任務），"
            f"請檢查 STEP 檔案或稍後重試{detail_suffix} (worker terminated unexpectedly) [exit={rc}]"
        ) from exc

    if rc != 0 or payload is None or payload.get("status") != "ok":
        if _is_native_crash_exit(rc):
            raise RuntimeError(
                "此 STEP 模型在初始幾何解析時發生底層異常中斷，系統已自動隔離保護伺服器"
                "（不影響其他使用者與排隊任務），請檢查 STEP 檔案完整性或重試。"
                f" (worker terminated unexpectedly) [exit={rc}]"
            )
        err_type = str((payload or {}).get("error_type") or "ERROR").strip()
        err_detail = str((payload or {}).get("error") or _read_concise_worker_tail() or "未知錯誤").strip()
        raise RuntimeError(
            f"STEP 初始解析失敗（{err_type}）：{err_detail}（系統已自動隔離保護，不影響其他使用者，請檢查檔案或稍後重試。）"
        )
    try:
        if os.path.isfile(progress_path):
            with open(progress_path, "r", encoding="utf-8") as progress_file:
                progress = json.load(progress_file)
            _set_job_state(
                job_id,
                total=progress.get("total", 0),
                current=progress.get("current", 0),
                message=progress.get("message", "模型解析完成，準備整理索引與權限。"),
            )
    except (OSError, json.JSONDecodeError):
        pass


def _run_model_reanalysis_generation(job_id: str, source: str, staging: str) -> None:
    """Run OpenCASCADE generation in a child so all native handles die before promotion."""
    _run_isolated_batch_generate(
        job_id,
        source,
        staging,
        assembly_name="重新解析組立",
        timeout_seconds=MODEL_REANALYSIS_TIMEOUT_SECONDS,
        label="Model reanalysis",
    )


def run_model_reanalysis_job(job_id: str, file_path: str):
    """Replay the full import pipeline in staging, preserving user-authored artifacts."""
    acquired = False
    staging_dir = os.path.join(OUTPUT_DIR, f"._reanalyze_{job_id}")
    backup_dir = os.path.join(OUTPUT_DIR, f"._reanalyze_backup_{job_id}")
    output_dir = ""
    try:
        analysis_slots.acquire(_analysis_capacity, blocking=True)
        acquired = True
        model_id = str(jobs[job_id]["requested_model_id"])
        output_dir = _safe_output_dir(model_id)
        _set_job_state(
            job_id,
            status="processing",
            message="正在重新解析完整模型…",
            started_at=_utc_iso(),
        )
        assembly_info = {
            "_assembly": {
                "name": "組立件",
                "drawing_no": os.path.splitext(os.path.basename(file_path))[0],
                "revision": "R00",
                "material": "---",
                "model_code": "---",
            }
        }
        _run_model_reanalysis_generation(job_id, file_path, staging_dir)
        _set_job_state(job_id, status="finalizing", message="正在安全切換重新解析結果…")

        _promote_model_reanalysis_output(staging_dir, output_dir, backup_dir)

        tree_path = os.path.join(output_dir, "_parts", "assembly_tree.json")
        tree_data = None
        if os.path.exists(tree_path):
            with open(tree_path, "r", encoding="utf-8") as handle:
                tree_data = json.load(handle)
        parts_map = build_parts_map(output_dir, model_id)
        if not tree_data or not parts_map:
            raise RuntimeError("重新解析結果缺少組立樹或零件資料")

        with jobs_lock:
            jobs[job_id]["result"] = tree_data
            jobs[job_id]["parts_map"] = parts_map
            jobs[job_id]["output_dir"] = model_id
        _schedule_experimental_shadow_analysis(job_id, file_path, output_dir, model_id)
        try:
            _remove_model_output_directory(backup_dir)
        except Exception as cleanup_error:
            print(f"Model reanalysis backup cleanup deferred: {cleanup_error}")
        _set_job_state(
            job_id,
            status="completed",
            message="完整模型重新解析完成",
            completed_at=_utc_iso(),
        )
    except Exception as exc:
        if backup_dir and os.path.isdir(backup_dir) and output_dir and not os.path.exists(output_dir):
            try:
                _replace_model_output_directory(backup_dir, output_dir)
            except Exception as rollback_error:
                print(f"Model reanalysis rollback failed: {rollback_error}")
        _set_job_state(
            job_id,
            status="error",
            message=f"完整模型重新解析失敗：{exc}",
            completed_at=_utc_iso(),
        )
    finally:
        if acquired:
            analysis_slots.release()


def run_job(job_id: str, file_path: str):
    def progress_callback(total, current, message):
        _set_job_state(job_id, total=total, current=current, message=message)

    acquired = False
    try:
        analysis_slots.acquire(_analysis_capacity, blocking=True)
        acquired = True
        _set_job_state(
            job_id,
            status="processing",
            message="已取得工作執行權，準備處理模型...",
            started_at=_utc_iso(),
        )
        model_name = os.path.splitext(os.path.basename(file_path))[0]
        output_dir_name = jobs[job_id]["requested_model_id"]
        output_dir = os.path.join(OUTPUT_DIR, output_dir_name)
        
        assembly_info = {
            '_assembly': {
                'name': '組合件',
                'drawing_no': model_name,
                'revision': 'R00',
                'material': '---',
                'model_code': '---',
            }
        }
        
        use_isolated_upload = str(os.environ.get("CAD_UPLOAD_SUBPROCESS_ISOLATION", "1")).strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }
        if use_isolated_upload:
            _run_isolated_batch_generate(
                job_id,
                file_path,
                output_dir,
                assembly_name="組合件",
                timeout_seconds=MODEL_REANALYSIS_TIMEOUT_SECONDS,
                label="Model upload batch",
            )
        else:
            batch_generate(file_path, output_dir, assembly_info, progress_cb=progress_callback)
        _set_job_state(job_id, status="finalizing", message="工程圖已產生，正在整理索引與權限...")
        
        # Read assembly tree to return as result
        tree_path = os.path.join(output_dir, "_parts", "assembly_tree.json")
        if os.path.exists(tree_path):
            with open(tree_path, "r", encoding="utf-8") as f:
                jobs[job_id]["result"] = json.load(f)
        jobs[job_id]["parts_map"] = build_parts_map(output_dir, output_dir_name)
        jobs[job_id]["output_dir"] = output_dir_name
        identity_store.claim_model(
            output_dir_name,
            jobs[job_id]["owner_user_id"],
            jobs[job_id].get("filename"),
            display_name=jobs[job_id].get("display_name"),
            file_sha256=jobs[job_id].get("file_sha256"),
        )
        try:
            _ensure_model_thumbnail(Path(output_dir))
        except Exception:
            pass
        _schedule_experimental_shadow_analysis(
            job_id,
            file_path,
            output_dir,
            output_dir_name,
        )
        _set_job_state(job_id, status="completed", message="處理完成", completed_at=_utc_iso())
        
    except Exception as e:
        _set_job_state(job_id, status="error", message=f"發生錯誤: {str(e)}", completed_at=_utc_iso())
    finally:
        if acquired:
            analysis_slots.release()


@app.post("/api/upload")
def upload_file(
    file: UploadFile = File(...),
    display_name: Optional[str] = Form(default=None),
    allow_duplicate: bool = Form(default=False),
    current_user: CurrentUser = Depends(require_user),
):
    _reject_heavy_work_during_exclusive_stress_test()
    job_id = str(uuid.uuid4())

    safe_filename = os.path.basename(file.filename or "")
    if not safe_filename or os.path.splitext(safe_filename)[1].lower() not in {".stp", ".step"}:
        raise HTTPException(status_code=400, detail="Only STEP/STP files are supported")
    clean_display = (display_name or "").strip()[:200] or None
    model_name = os.path.splitext(safe_filename)[0]
    requested_model_id = f"{model_name}_{job_id[:8]}_batch"

    with jobs_lock:
        active = _active_job_for_user(current_user.id)
        if active:
            active_id, active_job = active
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "ACTIVE_JOB_EXISTS",
                    "message": "此帳號已有模型工作進行中",
                    "job": _job_status_payload(active_id, active_job),
                },
            )

    user_model_dir = os.path.join(MODELS_DIR, "_users", current_user.id, job_id)
    os.makedirs(user_model_dir, exist_ok=True)
    file_path = os.path.join(user_model_dir, safe_filename)

    hasher = hashlib.sha256()
    try:
        with open(file_path, "wb") as buffer:
            while True:
                chunk = file.file.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
                buffer.write(chunk)
    except Exception as exc:
        shutil.rmtree(user_model_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail="Failed to store uploaded STEP file") from exc

    file_sha256 = hasher.hexdigest()
    if not allow_duplicate:
        dup = identity_store.find_duplicate_model(current_user.id, file_sha256, Path(OUTPUT_DIR))
        if dup is not None:
            shutil.rmtree(user_model_dir, ignore_errors=True)
            dup_mid = str(dup["model_id"])
            dup_name = (
                dup.get("display_name")
                or re.sub(r"_[0-9a-f]{8}_batch$", "", dup_mid, flags=re.IGNORECASE)
                or dup_mid.replace("_batch", "")
            )
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "DUPLICATE_MODEL",
                    "message": f"系統中已存在完全相同的模型「{dup_name}」",
                    "existing_model": {
                        "id": dup_mid,
                        "name": dup_name,
                        "source_filename": dup.get("source_filename"),
                        "created_at": dup.get("created_at"),
                    },
                },
            )

    with jobs_lock:
        active = _active_job_for_user(current_user.id)
        if active:
            shutil.rmtree(user_model_dir, ignore_errors=True)
            active_id, active_job = active
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "ACTIVE_JOB_EXISTS",
                    "message": "此帳號已有模型工作進行中",
                    "job": _job_status_payload(active_id, active_job),
                },
            )
        now = _utc_iso()
        jobs[job_id] = {
            "status": "queued",
            "total": 0,
            "current": 0,
            "message": "已接收工作，正在等待 CAD 處理資源...",
            "filename": safe_filename,
            "display_name": clean_display,
            "file_sha256": file_sha256,
            "owner_user_id": current_user.id,
            "requested_model_id": requested_model_id,
            "result": None,
            "output_dir": None,
            "created_at": now,
            "updated_at": now,
            "started_at": None,
        }

    executor.submit(run_job, job_id, file_path)
    return {"job_id": job_id, "status": "queued", "queue_position": _queue_position(job_id)}


@app.post("/api/models/{model_id}/reanalyze")
def reanalyze_model(
    model_id: str,
    current_user: CurrentUser = Depends(require_user),
):
    """Queue a full replay of the original model import for an authorized user."""
    _reject_heavy_work_during_exclusive_stress_test()
    assert_model_access(current_user, model_id)
    source_path, _registration = _resolve_model_reanalysis_source(model_id)
    job_id = str(uuid.uuid4())

    with jobs_lock:
        active = _active_job_for_user(current_user.id)
        if active:
            active_id, active_job = active
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "ACTIVE_JOB_EXISTS",
                    "message": "此帳號已有模型工作進行中。",
                    "job": _job_status_payload(active_id, active_job),
                },
            )
        model_active = _active_reanalysis_for_model(model_id)
        if model_active:
            active_id, active_job = model_active
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "MODEL_REANALYSIS_ACTIVE",
                    "message": "此模型已在重新解析佇列中。",
                    "job": _job_status_payload(active_id, active_job),
                },
            )
        now = _utc_iso()
        jobs[job_id] = {
            "job_type": "model_reanalysis",
            "status": "queued",
            "total": 0,
            "current": 0,
            "message": "完整模型重新解析已加入 CAD 工作佇列。",
            "filename": os.path.basename(source_path),
            "owner_user_id": current_user.id,
            "requested_model_id": model_id,
            "result": None,
            "output_dir": None,
            "created_at": now,
            "updated_at": now,
            "started_at": None,
        }

    _persist_reanalysis_status(job_id, jobs[job_id])
    executor.submit(run_model_reanalysis_job, job_id, source_path)
    return _job_status_payload(job_id, jobs[job_id])


@app.get("/api/status/{job_id}")
async def get_status(job_id: str, current_user: CurrentUser = Depends(require_user)):
    if job_id not in jobs:
        recovered = _load_reanalysis_status(job_id)
        if not recovered:
            raise HTTPException(status_code=404, detail="Job not found")
        model_id = str(recovered.get("requested_model_id") or "")
        assert_model_access(current_user, model_id)
        return _job_status_payload(job_id, recovered)
    job = jobs[job_id]
    if not current_user.is_admin and job.get("owner_user_id") != current_user.id:
        raise HTTPException(status_code=404, detail="Job not found")
    return _job_status_payload(job_id, job)


@app.get("/api/jobs/active")
async def get_active_job(current_user: CurrentUser = Depends(require_user)):
    active = _active_job_for_user(current_user.id)
    return {
        "status": "ok",
        "job": _job_status_payload(active[0], active[1]) if active else None,
    }


@app.get("/api/jobs/{job_id}")
async def get_job_status(job_id: str, current_user: CurrentUser = Depends(require_user)):
    return await get_status(job_id, current_user)


@app.get("/api/results/{job_id}")
async def get_results(job_id: str, current_user: CurrentUser = Depends(require_user)):
    if job_id not in jobs:
        recovered = _load_reanalysis_status(job_id)
        if not recovered:
            raise HTTPException(status_code=404, detail="Job not found")
        model_id = str(recovered.get("requested_model_id") or "")
        assert_model_access(current_user, model_id)
        if recovered.get("status") != "completed":
            raise HTTPException(status_code=400, detail="Job not completed yet")
        output_dir = _safe_output_dir(model_id)
        tree_path = os.path.join(output_dir, "_parts", "assembly_tree.json")
        if not os.path.isfile(tree_path):
            raise HTTPException(status_code=500, detail="Recovered model tree is missing")
        with open(tree_path, "r", encoding="utf-8") as tree_file:
            tree_data = json.load(tree_file)
        reg = identity_store.model_registration(model_id)
        return {
            "tree": tree_data,
            "parts_map": build_parts_map(output_dir, model_id),
            "output_dir": model_id,
            "display_name": (reg or {}).get("display_name"),
            "recovered_after_restart": True,
        }
    
    job = jobs[job_id]
    if not current_user.is_admin and job.get("owner_user_id") != current_user.id:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["status"] != "completed":
        raise HTTPException(status_code=400, detail="Job not completed yet")
        
    return {
        "tree": job.get("result"),
        "parts_map": job.get("parts_map", {}),
        "output_dir": job.get("output_dir"),
        "display_name": job.get("display_name"),
        "diff_result": job.get("diff_result"),
        "stats": job.get("stats"),
        "comparison_basis": job.get("comparison_basis"),
        "tree_old": job.get("tree_old"),
        "tree_new": job.get("tree_new"),
        "parts_diff": job.get("parts_diff"),
        "diff_regions": job.get("diff_regions"),
        "reports": job.get("reports"),
        "filename": job.get("filename"),
        "engine_version": job.get("engine_version"),
        "duration_ms": job.get("duration_ms"),
        "precision_mode": job.get("precision_mode"),
        "decimal_places": job.get("decimal_places"),
        "align_centroids": job.get("align_centroids"),
        "region_count": job.get("region_count"),
    }


class ModelDiffRecomputeRequest(BaseModel):
    precision_mode: str = Field(default="precision")
    decimal_places: int = Field(default=3)
    align_centroids: bool = Field(default=False)
    async_mode: bool = Field(default=True)


def _diff_meta_path(output_dir: str) -> str:
    return os.path.join(output_dir, "diff_meta.json")


def _write_diff_meta(output_dir: str, meta: Dict[str, Any]) -> None:
    try:
        with open(_diff_meta_path(output_dir), "w", encoding="utf-8") as mf:
            json.dump(meta, mf, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _read_diff_meta(output_dir: str) -> Optional[Dict[str, Any]]:
    meta_path = _diff_meta_path(output_dir)
    if not os.path.isfile(meta_path):
        return None
    try:
        with open(meta_path, "r", encoding="utf-8") as mf:
            data = json.load(mf)
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def _build_diff_urls(output_dir_name: str, results: Dict[str, Any], raw_reports: Dict[str, Any], rev_tag: Optional[str] = None) -> tuple[Dict[str, str], Dict[str, str]]:
    suffix = f"?v={rev_tag}" if rev_tag else ""
    diff_urls: Dict[str, str] = {}
    for key, path in results.items():
        if isinstance(path, str) and path.lower().endswith(".stl") and os.path.isfile(path):
            diff_urls[key] = f"/api/files/{output_dir_name}/{os.path.basename(path)}{suffix}"
    report_urls: Dict[str, str] = {}
    for rkey, rpath in raw_reports.items():
        if isinstance(rpath, str) and os.path.isfile(rpath):
            report_urls[rkey] = f"/api/files/{output_dir_name}/{os.path.basename(rpath)}{suffix}"
    return diff_urls, report_urls


# === 模型比對 API ===
def run_compare_job(
    job_id: str,
    old_path: str,
    new_path: str,
    precision_mode: str = "precision",
    decimal_places: int = 3,
    align_centroids: bool = False,
):
    import time as _time

    acquired = False
    try:
        analysis_slots.acquire(_analysis_capacity, blocking=True)
        acquired = True
        _set_job_state(
            job_id,
            status="processing",
            message="已取得工作執行權，V2 B-Rep 面級 3D 差異分析啟動中...",
            started_at=_utc_iso(),
        )
        from drawing_v3_aag.engine.model_diff_v2 import (
            compare_step_files_v2,
            normalize_decimal_places,
            normalize_precision_mode,
        )

        mode = normalize_precision_mode(precision_mode)
        dp = normalize_decimal_places(decimal_places)
        align_flag = bool(align_centroids)

        output_dir_name = f"diff_{job_id[:8]}"
        output_dir = os.path.join(OUTPUT_DIR, output_dir_name)

        def progress_cb(msg):
            with jobs_lock:
                logs = list(jobs[job_id].get("logs", []))
                logs.append(msg)
            _set_job_state(job_id, message=msg, logs=logs[-200:])

        t0 = _time.perf_counter()
        results = compare_step_files_v2(
            old_path,
            new_path,
            output_dir,
            progress_callback=progress_cb,
            precision_mode=mode,
            decimal_places=dp,
            align_centroids=align_flag,
        )
        duration_ms = round((_time.perf_counter() - t0) * 1000.0, 2)

        stats = results.pop("stats", None)
        comparison_basis = results.pop("comparison_basis", None) or (stats or {}).get("comparison_basis")
        tree_old = results.pop("tree_old", None)
        tree_new = results.pop("tree_new", None)
        parts_diff = results.pop("parts_diff", [])
        diff_regions = results.pop("diff_regions", [])
        raw_reports = results.pop("reports", {}) or {}
        engine_ver = results.pop("engine_version", "model_diff_v2")
        region_count = len(diff_regions)

        # Convert generated STL paths and ECN report paths to authenticated /api/files URLs
        diff_urls, report_urls = _build_diff_urls(output_dir_name, results, raw_reports)

        jobs[job_id]["diff_result"] = diff_urls
        jobs[job_id]["stats"] = stats
        jobs[job_id]["comparison_basis"] = comparison_basis
        jobs[job_id]["tree_old"] = tree_old
        jobs[job_id]["tree_new"] = tree_new
        jobs[job_id]["parts_diff"] = parts_diff
        jobs[job_id]["diff_regions"] = diff_regions
        jobs[job_id]["reports"] = report_urls
        jobs[job_id]["engine_version"] = engine_ver
        jobs[job_id]["output_dir"] = output_dir_name
        jobs[job_id]["duration_ms"] = duration_ms
        jobs[job_id]["precision_mode"] = mode
        jobs[job_id]["decimal_places"] = dp
        jobs[job_id]["align_centroids"] = align_flag
        jobs[job_id]["region_count"] = region_count

        _write_diff_meta(
            output_dir,
            {
                "diff_id": output_dir_name,
                "job_id": job_id,
                "owner_user_id": jobs[job_id].get("owner_user_id"),
                "filename": jobs[job_id].get("filename"),
                "old_path": old_path,
                "new_path": new_path,
                "precision_mode": mode,
                "decimal_places": dp,
                "align_centroids": align_flag,
                "duration_ms": duration_ms,
                "region_count": region_count,
                "comparison_basis": comparison_basis,
                "updated_at": _utc_iso(),
            },
        )

        identity_store.claim_model(
            output_dir_name,
            jobs[job_id]["owner_user_id"],
            jobs[job_id].get("filename"),
            display_name=jobs[job_id].get("display_name"),
            file_sha256=jobs[job_id].get("file_sha256"),
        )
        try:
            identity_store.record_audit_event(
                jobs[job_id].get("owner_user_id"),
                "model_diff.complete",
                "model_diff",
                output_dir_name,
                {
                    "job_id": job_id,
                    "filename": jobs[job_id].get("filename"),
                    "duration_ms": duration_ms,
                    "precision_mode": mode,
                    "decimal_places": dp,
                    "align_centroids": align_flag,
                    "region_count": region_count,
                    "part_count": len(parts_diff),
                    "engine_version": engine_ver,
                },
            )
        except Exception:
            pass
        try:
            _ensure_model_thumbnail(Path(output_dir))
        except Exception:
            pass
        _set_job_state(job_id, status="completed", message="3D 版本比對與差異報表產出完成", completed_at=_utc_iso())
        
    except Exception as e:
        _set_job_state(job_id, status="error", message=f"比對發生錯誤: {str(e)}", completed_at=_utc_iso())
    finally:
        if acquired:
            analysis_slots.release()
        
@app.post("/api/compare")
@app.post("/api/model-diff")
def compare_files(
    file_old: UploadFile = File(...),
    file_new: UploadFile = File(...),
    precision_mode: str = Form("precision"),
    decimal_places: int = Form(3),
    align_centroids: bool = Form(False),
    current_user: CurrentUser = Depends(require_user),
):
    from drawing_v3_aag.engine.model_diff_v2 import (
        normalize_decimal_places,
        normalize_precision_mode,
    )

    _reject_heavy_work_during_exclusive_stress_test()
    mode = normalize_precision_mode(precision_mode)
    dp = normalize_decimal_places(decimal_places)
    align_flag = bool(align_centroids)

    job_id = str(uuid.uuid4())
    old_name = os.path.basename(file_old.filename or "old.step")
    new_name = os.path.basename(file_new.filename or "new.step")
    if any(os.path.splitext(name)[1].lower() not in {".stp", ".step"} for name in (old_name, new_name)):
        raise HTTPException(status_code=400, detail="Only STEP/STP files are supported")

    with jobs_lock:
        active = _active_job_for_user(current_user.id)
        if active:
            active_id, active_job = active
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "ACTIVE_JOB_EXISTS",
                    "message": "此帳號已有模型工作進行中",
                    "job": _job_status_payload(active_id, active_job),
                },
            )
        now = _utc_iso()
        jobs[job_id] = {
            "status": "queued",
            "total": 0,
            "current": 0,
            "message": "已接收比對工作，正在等待 CAD 處理資源...",
            "filename": f"{old_name} vs {new_name}",
            "owner_user_id": current_user.id,
            "result": None,
            "output_dir": None,
            "is_diff": True,
            "precision_mode": mode,
            "decimal_places": dp,
            "align_centroids": align_flag,
            "logs": [],
            "created_at": now,
            "updated_at": now,
            "started_at": None,
        }

    user_model_dir = os.path.join(MODELS_DIR, "_users", current_user.id, job_id)
    os.makedirs(user_model_dir, exist_ok=True)
    old_path = os.path.join(user_model_dir, f"old_{old_name}")
    new_path = os.path.join(user_model_dir, f"new_{new_name}")
    
    try:
        with open(old_path, "wb") as buffer:
            shutil.copyfileobj(file_old.file, buffer)
        with open(new_path, "wb") as buffer:
            shutil.copyfileobj(file_new.file, buffer)
    except Exception as exc:
        _set_job_state(job_id, status="error", message=f"比對檔案儲存失敗: {exc}", completed_at=_utc_iso())
        raise HTTPException(status_code=500, detail="Failed to store comparison STEP files") from exc
    
    executor.submit(run_compare_job, job_id, old_path, new_path, mode, dp, align_flag)
    return {
        "job_id": job_id,
        "status": "queued",
        "queue_position": _queue_position(job_id),
        "precision_mode": mode,
        "decimal_places": dp,
        "align_centroids": align_flag,
    }


def _finalize_model_diff_recompute(
    *,
    diff_id: str,
    output_dir: str,
    results: Dict[str, Any],
    mode: str,
    dp: int,
    align_flag: bool,
    duration_ms: float,
    queue_wait_ms: float,
    owner_user_id: str,
    job_id: Optional[str] = None,
) -> Dict[str, Any]:
    import time as _time

    stats = results.pop("stats", None)
    comparison_basis = results.pop("comparison_basis", None) or (stats or {}).get("comparison_basis")
    tree_old = results.pop("tree_old", None)
    tree_new = results.pop("tree_new", None)
    parts_diff = results.pop("parts_diff", [])
    diff_regions = results.pop("diff_regions", [])
    raw_reports = results.pop("reports", {}) or {}
    engine_ver = results.pop("engine_version", "model_diff_v2")
    region_count = len(diff_regions)

    rev_tag = str(int(_time.time() * 1000))
    diff_urls, report_urls = _build_diff_urls(diff_id, results, raw_reports, rev_tag=rev_tag)

    meta = _read_diff_meta(output_dir) or {}
    meta.update(
        {
            "precision_mode": mode,
            "decimal_places": dp,
            "align_centroids": align_flag,
            "duration_ms": duration_ms,
            "queue_wait_ms": queue_wait_ms,
            "region_count": region_count,
            "comparison_basis": comparison_basis,
            "updated_at": _utc_iso(),
        }
    )
    _write_diff_meta(output_dir, meta)

    parent_job_id = meta.get("job_id")
    if isinstance(parent_job_id, str) and parent_job_id in jobs:
        with jobs_lock:
            jobs[parent_job_id]["diff_result"] = diff_urls
            jobs[parent_job_id]["stats"] = stats
            jobs[parent_job_id]["comparison_basis"] = comparison_basis
            jobs[parent_job_id]["tree_old"] = tree_old
            jobs[parent_job_id]["tree_new"] = tree_new
            jobs[parent_job_id]["parts_diff"] = parts_diff
            jobs[parent_job_id]["diff_regions"] = diff_regions
            jobs[parent_job_id]["reports"] = report_urls
            jobs[parent_job_id]["duration_ms"] = duration_ms
            jobs[parent_job_id]["queue_wait_ms"] = queue_wait_ms
            jobs[parent_job_id]["precision_mode"] = mode
            jobs[parent_job_id]["decimal_places"] = dp
            jobs[parent_job_id]["align_centroids"] = align_flag
            jobs[parent_job_id]["region_count"] = region_count

    audit_details: Dict[str, Any] = {
        "filename": meta.get("filename"),
        "duration_ms": duration_ms,
        "queue_wait_ms": queue_wait_ms,
        "total_server_ms": round(queue_wait_ms + duration_ms, 2),
        "precision_mode": mode,
        "decimal_places": dp,
        "align_centroids": align_flag,
        "region_count": region_count,
        "part_count": len(parts_diff),
        "engine_version": engine_ver,
    }
    if job_id:
        audit_details["job_id"] = job_id

    try:
        identity_store.record_audit_event(
            owner_user_id,
            "model_diff.recompute",
            "model_diff",
            diff_id,
            audit_details,
        )
    except Exception:
        pass

    return {
        "diff_id": diff_id,
        "output_dir": diff_id,
        "filename": meta.get("filename"),
        "diff_result": diff_urls,
        "stats": stats,
        "comparison_basis": comparison_basis,
        "tree_old": tree_old,
        "tree_new": tree_new,
        "parts_diff": parts_diff,
        "diff_regions": diff_regions,
        "reports": report_urls,
        "engine_version": engine_ver,
        "duration_ms": duration_ms,
        "queue_wait_ms": queue_wait_ms,
        "precision_mode": mode,
        "decimal_places": dp,
        "align_centroids": align_flag,
        "region_count": region_count,
    }


def run_recompute_diff_job(
    job_id: str,
    diff_id: str,
    old_path: str,
    new_path: str,
    output_dir: str,
    mode: str,
    dp: int,
    align_flag: bool,
    owner_user_id: str,
    submitted_at_perf: Optional[float] = None,
) -> None:
    import time as _time
    from drawing_v3_aag.engine.model_diff_v2 import compare_step_files_v2

    t_submit = submitted_at_perf if submitted_at_perf is not None else _time.perf_counter()
    acquired = False
    try:
        _set_job_state(
            job_id,
            status="queued",
            progress=0.05,
            current=5,
            total=100,
            message="已排入伺服器 CAD 佇列，正在等待計算資源...",
        )
        analysis_slots.acquire(_analysis_capacity, blocking=True)
        acquired = True
        queue_wait_ms = round((_time.perf_counter() - t_submit) * 1000.0, 2)
        _set_job_state(
            job_id,
            status="processing",
            started_at=_utc_iso(),
            queue_wait_ms=queue_wait_ms,
            progress=0.18,
            current=18,
            total=100,
            message="正在讀取新舊 STEP 3D 幾何模型...",
        )

        def progress_cb(msg: str) -> None:
            with jobs_lock:
                cur_job = jobs.get(job_id) or {}
                logs = list(cur_job.get("logs", []))
                logs.append(msg)
                cur_prog = float(cur_job.get("progress") or 0.45)
            next_prog = min(0.92, round(cur_prog + 0.08, 2))
            _set_job_state(
                job_id,
                message=msg,
                progress=next_prog,
                current=int(round(next_prog * 100)),
                total=100,
                logs=logs[-200:],
            )

        _set_job_state(
            job_id,
            status="processing",
            progress=0.45,
            current=45,
            total=100,
            message="正在伺服器執行 B-Rep 精密差異比對與網格建置...",
        )
        t0 = _time.perf_counter()
        results = compare_step_files_v2(
            old_path,
            new_path,
            output_dir,
            progress_callback=progress_cb,
            precision_mode=mode,
            decimal_places=dp,
            align_centroids=align_flag,
        )
        duration_ms = round((_time.perf_counter() - t0) * 1000.0, 2)

        recompute_payload = _finalize_model_diff_recompute(
            diff_id=diff_id,
            output_dir=output_dir,
            results=results,
            mode=mode,
            dp=dp,
            align_flag=align_flag,
            duration_ms=duration_ms,
            queue_wait_ms=queue_wait_ms,
            owner_user_id=owner_user_id,
            job_id=job_id,
        )
        _set_job_state(
            job_id,
            status="completed",
            progress=1.0,
            current=100,
            total=100,
            message="重新比對完成",
            completed_at=_utc_iso(),
            recompute_result=recompute_payload,
            diff_result=recompute_payload["diff_result"],
            stats=recompute_payload["stats"],
            comparison_basis=recompute_payload["comparison_basis"],
            tree_old=recompute_payload["tree_old"],
            tree_new=recompute_payload["tree_new"],
            parts_diff=recompute_payload["parts_diff"],
            diff_regions=recompute_payload["diff_regions"],
            reports=recompute_payload["reports"],
            engine_version=recompute_payload["engine_version"],
            output_dir=diff_id,
            duration_ms=duration_ms,
            queue_wait_ms=queue_wait_ms,
            precision_mode=mode,
            decimal_places=dp,
            align_centroids=align_flag,
            region_count=recompute_payload["region_count"],
        )
    except Exception as exc:
        _set_job_state(
            job_id,
            status="error",
            error=str(exc),
            message=f"重新比對失敗: {exc}",
            completed_at=_utc_iso(),
        )
    finally:
        if acquired:
            analysis_slots.release()


@app.post("/api/model-diff/{diff_id}/recompute")
def recompute_model_diff(
    diff_id: str,
    payload: ModelDiffRecomputeRequest = Body(default_factory=ModelDiffRecomputeRequest),
    current_user: CurrentUser = Depends(require_user),
):
    import time as _time
    from drawing_v3_aag.engine.model_diff_v2 import (
        compare_step_files_v2,
        normalize_decimal_places,
        normalize_precision_mode,
    )

    _reject_heavy_work_during_exclusive_stress_test()
    assert_model_access(current_user, diff_id)
    output_dir = _safe_output_dir(diff_id)
    meta = _read_diff_meta(output_dir)
    if not meta:
        raise HTTPException(status_code=404, detail="找不到比對來源中繼資料，請重新上傳 STEP 檔案進行比對")

    old_path = str(meta.get("old_path") or "")
    new_path = str(meta.get("new_path") or "")
    if not (os.path.isfile(old_path) and os.path.isfile(new_path)):
        raise HTTPException(status_code=404, detail="原始比對 STEP 檔案已不存在，請重新上傳")

    mode = normalize_precision_mode(payload.precision_mode)
    dp = normalize_decimal_places(payload.decimal_places)
    align_flag = bool(payload.align_centroids)

    if payload.async_mode:
        with jobs_lock:
            active = _active_job_for_user(current_user.id)
            if active:
                active_id, active_job = active
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "ACTIVE_JOB_EXISTS",
                        "message": "此帳號已有模型工作進行中",
                        "job": _job_status_payload(active_id, active_job),
                    },
                )
            job_id = f"diffrecomp_{uuid.uuid4().hex[:12]}"
            now = _utc_iso()
            jobs[job_id] = {
                "status": "queued",
                "total": 100,
                "current": 5,
                "progress": 0.05,
                "message": "已排入伺服器 CAD 佇列，正在等待計算資源...",
                "filename": meta.get("filename"),
                "owner_user_id": current_user.id,
                "result": None,
                "output_dir": diff_id,
                "diff_id": diff_id,
                "is_diff": True,
                "is_diff_recompute": True,
                "precision_mode": mode,
                "decimal_places": dp,
                "align_centroids": align_flag,
                "recompute_result": None,
                "logs": [],
                "created_at": now,
                "updated_at": now,
                "started_at": None,
            }
            q_pos = _queue_position(job_id)

        t_submit = _time.perf_counter()
        executor.submit(
            run_recompute_diff_job,
            job_id,
            diff_id,
            old_path,
            new_path,
            output_dir,
            mode,
            dp,
            align_flag,
            current_user.id,
            t_submit,
        )
        return {
            "async_job": True,
            "job_id": job_id,
            "diff_id": diff_id,
            "status": "queued",
            "queue_position": q_pos,
            "active_analysis": analysis_slots.active,
            "analysis_capacity": _analysis_capacity(),
            "precision_mode": mode,
            "decimal_places": dp,
            "align_centroids": align_flag,
            "message": "已排入伺服器 CAD 佇列，正在等待計算資源...",
        }

    t_submit = _time.perf_counter()
    acquired = False
    try:
        analysis_slots.acquire(_analysis_capacity, blocking=True)
        acquired = True
        queue_wait_ms = round((_time.perf_counter() - t_submit) * 1000.0, 2)
        t0 = _time.perf_counter()
        results = compare_step_files_v2(
            old_path,
            new_path,
            output_dir,
            precision_mode=mode,
            decimal_places=dp,
            align_centroids=align_flag,
        )
        duration_ms = round((_time.perf_counter() - t0) * 1000.0, 2)
    finally:
        if acquired:
            analysis_slots.release()

    return _finalize_model_diff_recompute(
        diff_id=diff_id,
        output_dir=output_dir,
        results=results,
        mode=mode,
        dp=dp,
        align_flag=align_flag,
        duration_ms=duration_ms,
        queue_wait_ms=queue_wait_ms,
        owner_user_id=current_user.id,
    )


@app.get("/api/model-diff/{diff_id}/export/{fmt}")
def export_model_diff_report(
    diff_id: str,
    fmt: Literal["xlsx", "csv", "json"],
    precision_mode: Optional[str] = None,
    decimal_places: Optional[int] = None,
    align_centroids: Optional[bool] = None,
    current_user: CurrentUser = Depends(require_user),
):
    from drawing_v3_aag.engine.model_diff_v2 import (
        compare_step_files_v2,
        normalize_decimal_places,
        normalize_precision_mode,
        reformat_ecn_reports,
    )

    assert_model_access(current_user, diff_id)
    output_dir = _safe_output_dir(diff_id)
    meta = _read_diff_meta(output_dir) or {}

    cur_mode = normalize_precision_mode(meta.get("precision_mode"))
    cur_dp = normalize_decimal_places(meta.get("decimal_places"))
    cur_align = bool(meta.get("align_centroids", False))

    req_mode = normalize_precision_mode(precision_mode) if precision_mode is not None else cur_mode
    req_dp = normalize_decimal_places(decimal_places) if decimal_places is not None else cur_dp
    req_align = bool(align_centroids) if align_centroids is not None else cur_align

    if req_mode != cur_mode or req_align != cur_align:
        _reject_heavy_work_during_exclusive_stress_test()
        old_path = str(meta.get("old_path") or "")
        new_path = str(meta.get("new_path") or "")
        if not (os.path.isfile(old_path) and os.path.isfile(new_path)):
            raise HTTPException(
                status_code=409,
                detail="原始 STEP 檔案已不存在，無法以不同精度或對齊條件重新計算報表。",
            )
        acquired = False
        try:
            analysis_slots.acquire(_analysis_capacity, blocking=True)
            acquired = True
            res = compare_step_files_v2(
                old_path,
                new_path,
                output_dir,
                precision_mode=req_mode,
                decimal_places=req_dp,
                align_centroids=req_align,
            )
        finally:
            if acquired:
                analysis_slots.release()
        meta.update(
            {
                "precision_mode": req_mode,
                "decimal_places": req_dp,
                "align_centroids": req_align,
                "region_count": len(res.get("diff_regions") or []),
                "comparison_basis": res.get("comparison_basis"),
                "updated_at": _utc_iso(),
            }
        )
        _write_diff_meta(output_dir, meta)
    elif req_dp != cur_dp and os.path.isfile(os.path.join(output_dir, "diff_report.json")):
        reformat_ecn_reports(output_dir, decimal_places=req_dp)
        meta["decimal_places"] = req_dp
        meta["updated_at"] = _utc_iso()
        _write_diff_meta(output_dir, meta)

    ext_map = {
        "xlsx": ("diff_report.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        "csv": ("diff_report.csv", "text/csv; charset=utf-8"),
        "json": ("diff_report.json", "application/json; charset=utf-8"),
    }
    target_name, media_type = ext_map[fmt]
    target_path = os.path.join(output_dir, target_name)
    if not os.path.isfile(target_path):
        raise HTTPException(status_code=404, detail=f"Report file {target_name} not found")

    download_name = f"ECN_diff_{diff_id}_{req_mode}_{req_dp}dp.{fmt}"
    return FileResponse(
        path=target_path,
        media_type=media_type,
        filename=download_name,
        headers={"Cache-Control": "no-store"},
    )

def _render_stl_isometric_thumbnail(stl_path: Path, thumb_path: Path, size: tuple[int, int] = (320, 220)) -> bool:
    """Fast lightweight isometric silhouette/wireframe PNG renderer (~10-20 KB) from an STL file."""
    import struct
    import numpy as np
    from PIL import Image, ImageDraw

    data = stl_path.read_bytes()
    if len(data) < 84:
        return False
    tri_count = struct.unpack_from("<I", data, 80)[0]
    expected_bin_len = 84 + tri_count * 50
    verts = None
    if tri_count > 0 and abs(len(data) - expected_bin_len) <= 4:
        # Binary STL fast path
        step = max(1, tri_count // 4500)
        rec_dtype = np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("attr", "<u2")])
        arr = np.frombuffer(data, dtype=rec_dtype, offset=84, count=tri_count)[::step]
        verts = arr["v"].astype(np.float64)
        normals = arr["n"].astype(np.float64)
    else:
        # ASCII STL fallback
        pts: list[list[float]] = []
        for line in data.decode("utf-8", errors="ignore").splitlines():
            s = line.strip()
            if s.startswith("vertex "):
                parts = s.split()
                if len(parts) >= 4:
                    try:
                        pts.append([float(parts[1]), float(parts[2]), float(parts[3])])
                    except ValueError:
                        continue
        n_tri = len(pts) // 3
        if n_tri == 0:
            return False
        step = max(1, n_tri // 4500)
        verts = np.array(pts[: n_tri * 3], dtype=np.float64).reshape(n_tri, 3, 3)[::step]
        e1 = verts[:, 1] - verts[:, 0]
        e2 = verts[:, 2] - verts[:, 0]
        normals = np.cross(e1, e2)

    if verts is None or len(verts) == 0:
        return False

    # Isometric projection basis (right, up, view_dir)
    az = np.radians(38.0)
    el = np.radians(26.0)
    v_dir = np.array([np.cos(el) * np.cos(az), np.cos(el) * np.sin(az), np.sin(el)])
    r_axis = np.array([-np.sin(az), np.cos(az), 0.0])
    u_axis = np.cross(v_dir, r_axis)
    u_axis /= max(float(np.linalg.norm(u_axis)), 1e-9)

    flat = verts.reshape(-1, 3)
    center = 0.5 * (flat.min(axis=0) + flat.max(axis=0))
    rel = verts - center

    px = np.einsum("ijk,k->ij", rel, r_axis)
    py = np.einsum("ijk,k->ij", rel, u_axis)
    pz = np.einsum("ijk,k->ij", rel, v_dir)

    x_min, x_max = float(px.min()), float(px.max())
    y_min, y_max = float(py.min()), float(py.max())
    span_x = max(x_max - x_min, 1e-3)
    span_y = max(y_max - y_min, 1e-3)
    w, h = size
    pad = 18.0
    scale = min((w - 2 * pad) / span_x, (h - 2 * pad) / span_y)
    ox = 0.5 * w - 0.5 * (x_min + x_max) * scale
    oy = 0.5 * h + 0.5 * (y_min + y_max) * scale

    sx = ox + px * scale
    sy = oy - py * scale

    # Painter's sort back-to-front + simple directional Lambert shading
    depths = pz.mean(axis=1)
    order = np.argsort(depths)
    light = np.array([0.45, 0.35, 0.82])
    light /= np.linalg.norm(light)
    n_norm = np.linalg.norm(normals, axis=1, keepdims=True)
    n_unit = np.where(n_norm > 1e-9, normals / np.maximum(n_norm, 1e-9), 0.0)
    shade = np.clip(np.abs(np.einsum("ij,j->i", n_unit, light)), 0.18, 1.0)

    img = Image.new("RGB", (w, h), (20, 23, 28))
    draw = ImageDraw.Draw(img)
    for idx in order:
        sh = float(shade[idx])
        c_r = int(56 + 118 * sh)
        c_g = int(96 + 114 * sh)
        c_b = int(146 + 96 * sh)
        poly = [
            (float(sx[idx, 0]), float(sy[idx, 0])),
            (float(sx[idx, 1]), float(sy[idx, 1])),
            (float(sx[idx, 2]), float(sy[idx, 2])),
        ]
        draw.polygon(poly, fill=(c_r, c_g, c_b))
    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = thumb_path.with_name(f".{thumb_path.name}.{uuid.uuid4().hex[:6]}.tmp")
    img.save(str(tmp), format="PNG", optimize=True)
    os.replace(tmp, thumb_path)
    return True


def _ensure_model_thumbnail(output_dir: Path, *, force: bool = False) -> Optional[Path]:
    """Lazily generate and cache a lightweight 320x220 PNG thumbnail (~10-25 KB) for Home list cards."""
    thumb_path = output_dir / "_thumbnail.png"
    if (not force) and thumb_path.is_file() and thumb_path.stat().st_size > 400:
        return thumb_path

    # Priority 1: Fast isometric 3D render from _full_assembly.stl or largest part .stl (crisp 3D preview!)
    parts_dir = output_dir / "_parts"
    stl_candidate: Optional[Path] = None
    if parts_dir.is_dir():
        full_stl = parts_dir / "_full_assembly.stl"
        if full_stl.is_file() and full_stl.stat().st_size > 84:
            stl_candidate = full_stl
        else:
            stls = sorted(
                (p for p in parts_dir.glob("*.stl") if p.is_file() and p.stat().st_size > 84),
                key=lambda p: p.stat().st_size,
                reverse=True,
            )
            if stls:
                stl_candidate = stls[0]
    if stl_candidate is not None:
        try:
            if _render_stl_isometric_thumbnail(stl_candidate, thumb_path):
                return thumb_path
        except Exception:
            pass

    # Priority 2: Downscale latest V5/V3 rendered dark PNG or existing overview PNG
    png_candidates: list[Path] = []
    v3_root = output_dir / "_v3_renders"
    if v3_root.is_dir():
        png_candidates.extend(
            sorted(v3_root.rglob("v3_multiview_dark.png"), key=lambda p: p.stat().st_mtime, reverse=True)[:1]
        )
    if not png_candidates:
        png_candidates.extend(
            sorted(
                (p for p in output_dir.glob("*.png") if p.name != "_thumbnail.png" and p.stat().st_size > 2000),
                key=lambda p: p.stat().st_size,
                reverse=True,
            )[:1]
        )
    if png_candidates:
        try:
            from PIL import Image, ImageOps

            with Image.open(png_candidates[0]) as src:
                fit = ImageOps.contain(src.convert("RGB"), (320, 220))
                canvas = Image.new("RGB", (320, 220), (20, 23, 28))
                canvas.paste(fit, ((320 - fit.width) // 2, (220 - fit.height) // 2))
                tmp = thumb_path.with_name(f".{thumb_path.name}.{uuid.uuid4().hex[:6]}.tmp")
                canvas.save(str(tmp), format="PNG", optimize=True)
                os.replace(tmp, thumb_path)
                return thumb_path
        except Exception:
            pass
    return None


class ModelRenameRequest(BaseModel):
    display_name: str = Field(..., min_length=1, max_length=200)


@app.get("/api/models")
async def list_models(current_user: CurrentUser = Depends(require_user)):
    """列出所有已生成的模型 (output 目錄下的資料夾)，含自訂名稱與縮圖 URL"""
    models = []
    accessible_ids = identity_store.accessible_model_ids(current_user)
    meta_map = identity_store.list_model_metadata_map(current_user)
    if os.path.exists(OUTPUT_DIR):
        for item in os.listdir(OUTPUT_DIR):
            item_path = os.path.join(OUTPUT_DIR, item)
            if (
                os.path.isdir(item_path)
                and item.endswith("_batch")
                and (accessible_ids is None or item in accessible_ids)
            ):
                meta = meta_map.get(item) or {}
                raw_name = item.replace("_batch", "")
                clean_default = re.sub(r"_[0-9a-f]{8}$", "", raw_name, flags=re.IGNORECASE) or raw_name
                display_name = (meta.get("display_name") or "").strip() or None
                try:
                    mtime = os.path.getmtime(item_path)
                except OSError:
                    mtime = 0.0
                models.append({
                    "id": item,
                    "name": display_name or clean_default,
                    "display_name": display_name,
                    "raw_name": raw_name,
                    "source_filename": meta.get("source_filename"),
                    "created_at": meta.get("created_at"),
                    "thumbnail_url": f"/api/models/{item}/thumbnail",
                    "_sort_ts": meta.get("created_at") or f"{mtime:020.3f}",
                })
    models.sort(key=lambda m: str(m.get("_sort_ts") or ""), reverse=True)
    for m in models:
        m.pop("_sort_ts", None)
    return {"models": models}


@app.get("/api/models/{model_id}/thumbnail")
async def get_model_thumbnail(
    model_id: str,
    current_user: CurrentUser = Depends(require_user),
):
    """取得模型輕量縮圖（320x220 PNG，約 10-25 KB，首次請求懶快取）"""
    assert_model_access(current_user, model_id)
    output_dir = Path(_safe_output_dir(model_id))
    if not output_dir.is_dir():
        raise HTTPException(status_code=404, detail="Model not found")
    thumb = _ensure_model_thumbnail(output_dir)
    if thumb is None or not thumb.is_file():
        return Response(status_code=204)
    return FileResponse(
        str(thumb),
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=300"},
    )


@app.patch("/api/models/{model_id}")
async def rename_model_endpoint(
    model_id: str,
    payload: ModelRenameRequest,
    current_user: CurrentUser = Depends(require_user),
):
    """修改首頁模型顯示名稱（僅修改顯示名稱，不影響檔案路徑與既有關聯）"""
    assert_model_access(current_user, model_id)
    output_dir = _safe_output_dir(model_id)
    if not os.path.isdir(output_dir):
        raise HTTPException(status_code=404, detail="Model not found")
    try:
        updated = identity_store.rename_model(current_user, model_id, payload.display_name)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "status": "ok",
        "id": model_id,
        "name": updated["display_name"],
        "display_name": updated["display_name"],
    }


@app.get("/api/models/{model_id}/db-impact")
async def get_model_db_impact(
    model_id: str,
    current_user: CurrentUser = Depends(require_user),
):
    """查詢刪除模型前，資料庫中與此模型關聯的圖面、公差案例與歷史紀錄數量"""
    assert_model_access(current_user, model_id)
    output_dir = _safe_output_dir(model_id)
    if not os.path.isdir(output_dir):
        raise HTTPException(status_code=404, detail="Model not found")
    from web_app.backend.v3_aag_api import get_v3_service

    v3_impact = get_v3_service().store.inspect_model_db_impact(
        model_id,
        current_user.id,
        is_admin=bool(current_user.is_admin),
    )
    legacy_artifacts = identity_store.count_model_artifacts(current_user, model_id)
    return {
        "model_id": model_id,
        **v3_impact,
        "legacy_artifacts": legacy_artifacts,
        "has_db_records": bool(
            v3_impact.get("total_ref_records", 0) > 0
            or v3_impact.get("render_history", 0) > 0
            or legacy_artifacts > 0
        ),
    }


@app.delete("/api/models/{model_id}")
async def delete_model_endpoint(
    model_id: str,
    delete_db_records: bool = False,
    include_company_db: bool = False,
    current_user: CurrentUser = Depends(require_user),
):
    """刪除模型輸出目錄與擁有紀錄，並依使用者選擇決定是否連同資料庫紀錄一併刪除"""
    assert_model_access(current_user, model_id)
    output_dir = _safe_output_dir(model_id)
    if not os.path.isdir(output_dir):
        raise HTTPException(status_code=404, detail="Model not found")

    with jobs_lock:
        for _, job in jobs.items():
            if job.get("requested_model_id") == model_id and job.get("status") in {"queued", "processing", "finalizing"}:
                raise HTTPException(status_code=409, detail="此模型目前正在處理中，請等待完成後再刪除")

    reg = identity_store.model_registration(model_id)
    # Remove output folder safely
    try:
        shutil.rmtree(output_dir)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"無法刪除模型檔案目錄: {exc}") from exc

    # Clean up corresponding uploaded STEP file under MODELS_DIR/_users/<owner>/<uuid>/ if matched by job prefix
    try:
        owner_id = (reg or {}).get("owner_user_id") or current_user.id
        m_prefix = re.search(r"_([0-9a-f]{8})_batch$", model_id, flags=re.IGNORECASE)
        user_uploads_root = Path(MODELS_DIR) / "_users" / str(owner_id)
        if m_prefix and user_uploads_root.is_dir():
            short_id = m_prefix.group(1).lower()
            for sub in user_uploads_root.iterdir():
                if sub.is_dir() and sub.name.lower().startswith(short_id):
                    shutil.rmtree(sub, ignore_errors=True)
    except Exception:
        pass

    id_deleted = identity_store.delete_model_record(
        current_user,
        model_id,
        delete_artifacts=bool(delete_db_records),
    )

    v3_deleted: Dict[str, int] = {
        "deleted_personal_snapshots": 0,
        "deleted_company_snapshots": 0,
        "deleted_personal_cases": 0,
        "deleted_render_history": 0,
    }
    if delete_db_records:
        from web_app.backend.v3_aag_api import get_v3_service

        svc = get_v3_service()
        v3_deleted = svc.store.delete_model_db_records(
            model_id,
            current_user.id,
            is_admin=bool(current_user.is_admin),
            include_company=bool(include_company_db and current_user.is_admin),
        )
        svc.invalidate_analysis_cache(
            profile_id=None if (include_company_db and current_user.is_admin) else current_user.id
        )

    return {
        "status": "ok",
        "model_id": model_id,
        "deleted_db_records": bool(delete_db_records),
        **id_deleted,
        **v3_deleted,
    }


@app.get("/api/model/{model_id}")
async def get_model(model_id: str, current_user: CurrentUser = Depends(require_user)):
    """直接讀取已生成模型的資料"""
    assert_model_access(current_user, model_id)
    output_dir = os.path.join(OUTPUT_DIR, model_id)
    if not os.path.exists(output_dir):
        raise HTTPException(status_code=404, detail="Model not found")
    
    # 讀取 tree
    tree_path = os.path.join(output_dir, "_parts", "assembly_tree.json")
    tree_data = None
    if os.path.exists(tree_path):
        with open(tree_path, "r", encoding="utf-8") as f:
            tree_data = json.load(f)
            
    parts_map = build_parts_map(output_dir, model_id)
    reg = identity_store.model_registration(model_id)
                
    return {
        "tree": tree_data,
        "parts_map": parts_map,
        "output_dir": model_id,
        "display_name": (reg or {}).get("display_name"),
    }


@app.get("/api/drawings/{model_id}")
async def get_drawing_package(
    model_id: str,
    current_user: CurrentUser = Depends(require_user),
):
    """取得外部對接用的工程圖套件：合圖、三視圖、STL、特徵標註檔。"""
    assert_model_access(current_user, model_id)
    return _build_drawing_package(model_id, current_user.id)


@app.get("/api/drawings/{model_id}/parts/{part_id}/features")
async def get_drawing_part_features(
    model_id: str,
    part_id: str,
    current_user: CurrentUser = Depends(require_user),
):
    """取得指定零件/組合件的特徵標註候選資料。"""
    assert_model_access(current_user, model_id)
    output_dir = _safe_output_dir(model_id)
    part_id = _safe_part_id(part_id)
    parts_map = build_parts_map(output_dir, model_id)
    if part_id not in parts_map:
        raise HTTPException(status_code=404, detail="Part not found")

    features_url = parts_map[part_id].get("features_json")
    if not features_url:
        raise HTTPException(status_code=404, detail="Feature records not found")

    features_path = os.path.join(output_dir, os.path.basename(features_url))
    if not os.path.exists(features_path):
        raise HTTPException(status_code=404, detail="Feature records not found")

    with open(features_path, "r", encoding="utf-8") as f:
        records = json.load(f)

    return {
        "model_id": model_id,
        "part_id": part_id,
        "features_url": features_url,
        "records": records,
    }


@app.get("/api/drawings/{model_id}/parts/{part_id}/annotations")
async def get_part_annotations(
    model_id: str,
    part_id: str,
    current_user: CurrentUser = Depends(require_user),
):
    """取得外部系統回傳並已儲存的標註資訊。"""
    assert_model_access(current_user, model_id)
    output_dir = _safe_output_dir(model_id)
    part_id = _safe_part_id(part_id)
    annotations_path = _annotation_path(output_dir, part_id, current_user.id)
    if not os.path.exists(annotations_path):
        raise HTTPException(status_code=404, detail="Annotations not found")

    with open(annotations_path, "r", encoding="utf-8") as f:
        annotations = json.load(f)

    return {
        "model_id": model_id,
        "part_id": part_id,
        "annotations": annotations,
    }


@app.post("/api/drawings/{model_id}/parts/{part_id}/annotations")
async def save_part_annotations(
    model_id: str,
    part_id: str,
    annotations: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    """接收外部系統回傳的標註資訊，儲存在該模型輸出資料夾內。"""
    assert_model_access(current_user, model_id)
    output_dir = _safe_output_dir(model_id)
    part_id = _safe_part_id(part_id)
    parts_map = build_parts_map(output_dir, model_id)
    if part_id not in parts_map:
        raise HTTPException(status_code=404, detail="Part not found")

    annotations_dir = os.path.join(_user_workspace(output_dir, current_user.id), "_annotations")
    os.makedirs(annotations_dir, exist_ok=True)
    annotations_path = _annotation_path(output_dir, part_id, current_user.id)
    with open(annotations_path, "w", encoding="utf-8") as f:
        json.dump(annotations, f, indent=2, ensure_ascii=False)

    return {
        "status": "success",
        "message": "Annotations saved.",
        "model_id": model_id,
        "part_id": part_id,
        "annotations_url": _api_file_url(
            model_id, "_users", current_user.id, "_annotations", os.path.basename(annotations_path)
        ),
    }

# === 範例圖 API ===
EXAMPLE_DIR = os.path.join(PROJECT_ROOT, "auto_2d_drawing", "reference", "example_output")
NEW_EXAMPLE_DIR = os.path.abspath(os.environ.get("CAD_NEW_EXAMPLE_DIR", r"F:\School\力致\new_data"))
PROCESSED_FAN_20260625_DIR_NAME = "fan_20260625_autodraw"
PROCESSED_FAN_20260625_DIR = os.path.join(OUTPUT_DIR, PROCESSED_FAN_20260625_DIR_NAME)

def clean_example_filename(filename):
    """清理檔名作為顯示名稱 — 直接使用原始檔名（去掉副檔名）"""
    return os.path.splitext(filename)[0]

def build_file_tree(current_path, name, base_dir, url_prefix, allowed_exts):
    node = {"name": name, "type": "folder", "children": []}
    if os.path.isdir(current_path):
        for entry in sorted(os.listdir(current_path)):
            entry_path = os.path.join(current_path, entry)
            if os.path.isdir(entry_path):
                child = build_file_tree(entry_path, entry, base_dir, url_prefix, allowed_exts)
                if child["children"]:
                    node["children"].append(child)
            elif entry.lower().endswith(allowed_exts):
                rel_path = os.path.relpath(entry_path, base_dir)
                node["children"].append({
                    "name": clean_example_filename(entry),
                    "display_name": entry,
                    "type": "file",
                    "url": f"{url_prefix}/{rel_path.replace(os.sep, '/')}",
                    "filename": entry
                })
    return node

VIEW_SUFFIX_LABELS = {
    "_features_view": "特徵圖層",
    "_front": "前視圖",
    "_back": "背面視圖",
    "_top": "俯視圖",
    "_right": "右側視圖",
    "_left": "左側視圖",
}
VIEW_ORDER = {
    "main": 0,
    "_features_view": 1,
    "_front": 2,
    "_back": 3,
    "_top": 4,
    "_right": 5,
    "_left": 6,
    "dxf": 7,
}
EXT_PRIORITY = {".pdf": 0, ".svg": 1, ".dxf": 2}

def split_generated_view_name(filename):
    stem, ext = os.path.splitext(filename)
    lower_ext = ext.lower()
    for suffix in VIEW_SUFFIX_LABELS:
        if stem.endswith(suffix):
            return stem[:-len(suffix)], suffix, lower_ext
    return stem, "dxf" if lower_ext == ".dxf" else "main", lower_ext

def build_grouped_processed_tree(current_path, name, base_dir, url_prefix):
    """Group generated variants so each model is one collapsible node in the UI."""
    node = {"name": name, "type": "folder", "children": []}
    if not os.path.isdir(current_path):
        return node

    file_groups = {}
    for entry in sorted(os.listdir(current_path)):
        entry_path = os.path.join(current_path, entry)
        if os.path.isdir(entry_path):
            child = build_grouped_processed_tree(entry_path, entry, base_dir, url_prefix)
            if child["children"]:
                node["children"].append(child)
            continue

        ext = os.path.splitext(entry)[1].lower()
        if ext not in (".pdf", ".svg", ".dxf"):
            continue

        group_name, variant, ext = split_generated_view_name(entry)
        file_groups.setdefault(group_name, {})

        # Keep the most viewable artifact for each variant: PDF, then SVG, then DXF.
        previous = file_groups[group_name].get(variant)
        if previous and EXT_PRIORITY.get(previous["ext"], 99) <= EXT_PRIORITY.get(ext, 99):
            continue

        rel_path = os.path.relpath(entry_path, base_dir)
        file_groups[group_name][variant] = {
            "ext": ext,
            "node": {
                "name": VIEW_SUFFIX_LABELS.get(variant, "DXF" if variant == "dxf" else "合圖"),
                "display_name": VIEW_SUFFIX_LABELS.get(variant, "DXF" if variant == "dxf" else "合圖"),
                "type": "file",
                "url": f"{url_prefix}/{rel_path.replace(os.sep, '/')}",
                "filename": entry,
            },
        }

    for group_name in sorted(file_groups):
        variants = file_groups[group_name]
        children = [
            variants[key]["node"]
            for key in sorted(variants, key=lambda item: VIEW_ORDER.get(item, 99))
        ]
        if len(children) == 1:
            only_child = dict(children[0])
            only_child["name"] = group_name
            only_child["display_name"] = f"{group_name} / {children[0]['display_name']}"
            node["children"].append(only_child)
            continue

        node["children"].append({
            "name": group_name,
            "display_name": group_name,
            "type": "folder",
            "children": children,
        })

    return node

if os.path.exists(EXAMPLE_DIR):
    app.mount("/api/examples/files", StaticFiles(directory=EXAMPLE_DIR), name="example_files")

if os.path.exists(NEW_EXAMPLE_DIR):
    app.mount("/api/examples/new_files", StaticFiles(directory=NEW_EXAMPLE_DIR), name="new_example_files")

@app.get("/api/examples")
async def list_examples(admin: CurrentUser = Depends(require_admin)):
    """列出範例資料夾下的所有檔案，並維持資料夾結構"""
    def _build_tree(current_path, name, base_dir, url_prefix):
        return build_file_tree(
            current_path,
            name,
            base_dir,
            url_prefix,
            ('.pdf', '.svg', '.dwg', '.xls', '.xlsx', '.7z', '.zip')
        )

    root_node = {"name": "所有公司範例圖", "type": "folder", "children": []}
    
    if os.path.exists(EXAMPLE_DIR):
        old_tree = _build_tree(EXAMPLE_DIR, "公司範例圖 (舊版)", EXAMPLE_DIR, "/api/examples/files")
        if old_tree["children"]:
            root_node["children"].append(old_tree)
            
    if os.path.exists(NEW_EXAMPLE_DIR):
        new_tree = _build_tree(NEW_EXAMPLE_DIR, "公司範例圖 (新版)", NEW_EXAMPLE_DIR, "/api/examples/new_files")
        if new_tree["children"]:
            root_node["children"].append(new_tree)

    return {"example_tree": root_node if root_node["children"] else None}

@app.get("/api/processed/fan-20260625")
async def list_processed_fan_20260625(admin: CurrentUser = Depends(require_admin)):
    """列出 FAN 20260625 批次輸出的工程圖，維持原始資料夾結構。"""
    if not os.path.exists(PROCESSED_FAN_20260625_DIR):
        return {"processed_tree": None, "manifest": None}

    tree = build_grouped_processed_tree(
        PROCESSED_FAN_20260625_DIR,
        "FAN 20260625 已處理工程圖",
        PROCESSED_FAN_20260625_DIR,
        f"/api/files/{PROCESSED_FAN_20260625_DIR_NAME}"
    )
    manifest = None
    manifest_path = os.path.join(PROCESSED_FAN_20260625_DIR, "batch_index.json")
    if os.path.exists(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
    return {"processed_tree": tree if tree["children"] else None, "manifest": manifest}


@app.get("/api/health", tags=["system"])
def health_check():
    """Container/orchestrator liveness endpoint; does not execute CAD work."""
    return {
        "status": "ok",
        "service": "forcecon-step-to-2d",
        "recommendation_scope_version": 2,
        "version": app.version,
        "models_dir": MODELS_DIR,
        "output_dir": OUTPUT_DIR,
        "maintenance_mode": runtime_control_service.maintenance_mode,
    }


# === 公差設定相容 API ===
# 保留給仍使用全域預設值的舊整合；新的逐特徵整合應使用
# /api/tolerance/external-predictions 與 annotation render payload。
class ToleranceConfig(BaseModel):
    default_tolerance: Optional[str] = "±0.1"
    feature_overrides: Optional[Dict[str, str]] = Field(default_factory=dict)


global_tolerances = ToleranceConfig(
    default_tolerance="±0.1",
    feature_overrides={"shaft": "±0.05", "hole": "±0.02"},
)


@app.get("/api/tolerances")
async def get_tolerances():
    """取得目前的相容性全域公差設定。"""
    return global_tolerances.model_dump()


@app.post("/api/tolerances")
async def update_tolerances(
    config: ToleranceConfig,
    admin: CurrentUser = Depends(require_admin),
):
    """更新相容性全域公差設定；資料只存在目前 process。"""
    global global_tolerances
    global_tolerances = config
    return {
        "status": "success",
        "message": "Tolerances updated.",
        "data": global_tolerances.model_dump(),
    }

# === 前端網頁路由 ===
@app.get(
    "/tolerance-inspector.html",
    include_in_schema=False,
    dependencies=[Depends(require_admin)],
)
def tolerance_inspector_page():
    """Serve the source-controlled inspector even before a frontend rebuild."""
    public_page = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "frontend",
        "public",
        "tolerance-inspector.html",
    )
    if not os.path.exists(public_page):
        raise HTTPException(status_code=404, detail="Tolerance inspector is not installed")
    return FileResponse(public_page, media_type="text/html")


@app.get(
    "/tolerance-audit-v2.html",
    include_in_schema=False,
    dependencies=[Depends(require_admin)],
)
def tolerance_audit_v2_page():
    """Serve the performance-oriented visual tolerance audit page."""
    public_page = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "frontend",
        "public",
        "tolerance-audit-v2.html",
    )
    if not os.path.exists(public_page):
        raise HTTPException(status_code=404, detail="Tolerance audit V2 is not installed")
    return FileResponse(public_page, media_type="text/html")


@app.get("/convergence", include_in_schema=False, dependencies=[Depends(require_admin)])
@app.get("/convergence/", include_in_schema=False, dependencies=[Depends(require_admin)])
@app.get("/v5-convergence-monitor.html", include_in_schema=False, dependencies=[Depends(require_admin)])
def v5_convergence_monitor_page():
    """Serve the live V5.1 autonomous convergence monitor (lab sandbox only)."""
    if os.environ.get("CAD_V4_LAB_MODE", "").strip().lower() not in {"1", "true", "yes", "on"}:
        raise HTTPException(status_code=404, detail="Convergence monitor is only available in lab sandbox mode")
    public_page = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "frontend",
        "public",
        "v5-convergence-monitor.html",
    )
    if not os.path.exists(public_page):
        raise HTTPException(status_code=404, detail="Convergence monitor page is not installed")
    return FileResponse(public_page, media_type="text/html")


FRONTEND_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontend", "dist")
if os.path.exists(FRONTEND_DIR):
    @app.get("/admin", include_in_schema=False)
    @app.get("/admin/", include_in_schema=False)
    @app.get("/admin/accounts/import", include_in_schema=False)
    @app.get("/admin/accounts/passwords", include_in_schema=False)
    @app.get("/admin/presence", include_in_schema=False)
    @app.get("/admin/service-control", include_in_schema=False)
    @app.get("/admin/tags", include_in_schema=False)
    @app.get("/admin/trash", include_in_schema=False)
    @app.get("/admin/logs", include_in_schema=False)
    @app.get("/admin/settings", include_in_schema=False)
    @app.get("/admin/accounts", include_in_schema=False)
    def admin_accounts_page():
        return FileResponse(os.path.join(FRONTEND_DIR, "index.html"), media_type="text/html")

    @app.get(
        "/admin/api-graph",
        include_in_schema=False,
        dependencies=[Depends(require_admin)],
    )
    def admin_api_graph_page():
        return FileResponse(os.path.join(FRONTEND_DIR, "index.html"), media_type="text/html")

    @app.get("/admin/stress-test", include_in_schema=False)
    def admin_stress_test_page():
        return FileResponse(os.path.join(FRONTEND_DIR, "index.html"), media_type="text/html")

    @app.get("/admin/system", include_in_schema=False)
    def admin_system_page():
        return FileResponse(os.path.join(FRONTEND_DIR, "index.html"), media_type="text/html")

    @app.get("/admin/knowledge-base", include_in_schema=False)
    def admin_knowledge_base_page():
        return FileResponse(os.path.join(FRONTEND_DIR, "index.html"), media_type="text/html")

    @app.get("/admin/operations/{operation_id}", include_in_schema=False)
    def admin_operation_replay_page(operation_id: str):
        return FileResponse(os.path.join(FRONTEND_DIR, "index.html"), media_type="text/html")

    app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
else:
    print(f"Warning: Frontend dist directory not found at {FRONTEND_DIR}. Please run 'npm run build' in frontend folder.")

if __name__ == "__main__":
    import uvicorn
    # Trigger reload 22 — Force reload for backend stats & tree_diff
    uvicorn.run("server:app", host="0.0.0.0", port=8000, reload=True)
