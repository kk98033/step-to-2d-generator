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

import hashlib
import json
import os
import re
import shutil
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, Dict, List, Optional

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
    IsolatedWorkerCrashError,
    is_subprocess_isolation_enabled,
    run_isolated_v3_job,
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


_bridge: Optional[V3RuntimeBridge] = None
_service_lock = threading.RLock()
_v3_service: Optional[V3EngineService] = None

_v3_jobs_lock = threading.RLock()
_v3_active_jobs: Dict[str, Dict[str, Any]] = {}
_v3_render_jobs: Dict[str, Dict[str, Any]] = {}
_v3_analysis_jobs: Dict[str, Dict[str, Any]] = {}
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

    # Allow promoting directly from an existing render history entry!
    if history_id and (not selections or not model_id or not part_id):
        h_item = svc.store.get_render_history_item(history_id, current_user.id)
        if not h_item:
            raise HTTPException(status_code=404, detail="找不到指定的歷史出圖紀錄")
        model_id = model_id or str(h_item.get("model_id") or "")
        part_id = part_id or str(h_item.get("part_id") or "")
        part_name = str(body.get("part_name") or h_item.get("part_name") or part_id)
        render_id = render_id or str(h_item.get("render_id") or "")
        req_p = h_item.get("request_payload") or {}
        if not selections:
            selections = list(req_p.get("selections") or [])
        if material_process == "UNSPECIFIED" and req_p.get("material_process"):
            material_process = str(req_p.get("material_process"))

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
    try:
        bridge.analysis_slots.acquire(bridge.analysis_capacity_fn, blocking=True)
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
        _prune_terminal_v3_analysis_jobs()


def _run_v3_isolated_or_direct(
    svc: V3EngineService,
    action: str,
    payload: Dict[str, Any],
    fallback_fn: Callable[[], Dict[str, Any]],
) -> Dict[str, Any]:
    if not is_subprocess_isolation_enabled():
        return fallback_fn()
    return run_isolated_v3_job(
        action,
        payload,
        runs_dir=svc.runs_dir,
        personal_db_path=svc.personal_db_path,
        historical_db_path=svc.historical_db_path,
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

    def _build_payload(*, use_isolation: bool = False) -> Dict[str, Any]:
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
        lambda: _build_payload(use_isolation=True),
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

    def _work(*, use_isolation: bool = False) -> Dict[str, Any]:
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
        lambda: _work(use_isolation=True),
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
) -> Dict[str, Any]:
    model_id = params["model_id"]
    part_id = params["part_id"]
    render_id = f"{part_id}_{uuid.uuid4().hex[:8]}"
    out_dir = bridge.output_root / model_id / "_users" / current_user.id / "_v3_renders" / render_id
    out_dir.mkdir(parents=True, exist_ok=True)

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
            "archive_to_personal": params["archive_to_personal"],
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
            archive_to_personal=params["archive_to_personal"],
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
    )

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
    # (even when advisory QA gates are 13/14 so complex assemblies still get instant cache reuse!)
    has_valid_output = bool(files_urls.get("dxf")) and bool(svg_url or svg_dark_url)
    if payload["success"] or has_valid_output:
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
) -> None:
    acquired = False
    try:
        bridge.annotation_slots.acquire(bridge.annotation_capacity_fn, blocking=True)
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

        payload = _execute_v3_render_payload(bridge, svc, current_user, params, cache_key)
        done_at = _utc_iso()
        with _v3_jobs_lock:
            if job_id in _v3_render_jobs:
                _v3_render_jobs[job_id].update(
                    status="completed",
                    stage="completed",
                    progress=1.0,
                    message="V5.8 工程圖已完成並自動保存至歷史紀錄",
                    result=payload,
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
        _prune_terminal_v3_render_jobs()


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
