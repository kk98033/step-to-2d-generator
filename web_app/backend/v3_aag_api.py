"""Production FastAPI router integrating top-level `drawing_v3_aag` into Forcecon `web_app`.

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
import os
import re
import threading
import uuid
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
) -> Any:
    bridge = _require_bridge()
    bridge.reject_heavy_fn()

    job_id = f"v3-{kind[:4]}-{uuid.uuid4().hex[:8]}"
    limiter = bridge.analysis_slots if kind == "analysis" else bridge.annotation_slots
    cap_fn = bridge.analysis_capacity_fn if kind == "analysis" else bridge.annotation_capacity_fn

    with _v3_jobs_lock:
        _v3_active_jobs[job_id] = {
            "job_id": job_id,
            "kind": kind,
            "engine": ENGINE_ID,
            "status": "queued",
            "owner_user_id": current_user.id,
            "owner_name": current_user.display_name,
            "model_id": model_id,
            "part_id": part_id,
            "created_at": _utc_iso(),
        }

    acquired = False
    try:
        limiter.acquire(cap_fn, blocking=True)
        acquired = True
        with _v3_jobs_lock:
            if job_id in _v3_active_jobs:
                _v3_active_jobs[job_id]["status"] = "processing"
                _v3_active_jobs[job_id]["started_at"] = _utc_iso()
        return fn()
    finally:
        if acquired:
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
            "description": "B-Rep AAG 幾何拓樸引擎 · 3,090 張公司歷史圖庫 · 個人／客戶持續學習公差推薦",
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
    return svc.store.update_profile(
        current_user.id,
        display_name=body.get("display_name") or current_user.display_name,
        tolerance_display_format=body.get("tolerance_display_format"),
        default_material_process=body.get("default_material_process"),
        default_customer_id=body.get("default_customer_id"),
    )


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
    return svc.store.create_customer(
        name=name,
        profile_id=current_user.id,
        notes=str(body.get("notes") or ""),
    )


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
    return {"status": "saved", "rule": rule}


# ---------------------------------------------------------------------------
# Core V3 AAG Workflow Endpoints (Queue-Governed Heavy Ops + Fast Queries)
# ---------------------------------------------------------------------------


@router.post("/analyse")
def analyse_part_v3(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    model_id = str(body.get("model_id") or "")
    part_id = str(body.get("part_id") or "")
    customer_id = body.get("customer_id") or None
    stp_path = _resolve_model_step(current_user, model_id, part_id)
    svc = get_v3_service()

    def _work():
        return svc.load_and_analyse(
            stp_path,
            profile_id=current_user.id,
            customer_id=customer_id,
        )

    result = _run_with_capacity_slot(
        kind="analysis",
        current_user=current_user,
        model_id=model_id,
        part_id=part_id,
        fn=_work,
    )
    return {
        "engine_id": ENGINE_ID,
        "model_id": model_id,
        "part_id": part_id,
        **result,
    }


@router.get("/mesh/{model_id}/{part_id}")
def get_face_mesh_v3(
    model_id: str,
    part_id: str,
    current_user: CurrentUser = Depends(require_user),
):
    stp_path = _resolve_model_step(current_user, model_id, part_id)
    svc = get_v3_service()
    return svc.get_face_mesh(stp_path)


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
    return svc.recommend_tolerances(
        stp_path,
        extra_intents=body.get("extra_intents") or (),
        profile_id=current_user.id,
        customer_id=body.get("customer_id") or None,
        material_process=str(body.get("material_process") or "UNSPECIFIED"),
        fit_functions=body.get("fit_functions") or None,
        include_company_cases=bool(body.get("include_company_cases", True)),
        company_source=str(body.get("company_source") or "auto"),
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
    try:
        return svc.map_company_drawing_rules(
            stp_path,
            drawing_ref,
            profile_id=current_user.id,
            customer_id=body.get("customer_id") or None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/render")
def render_drawing_v3(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    bridge = _require_bridge()
    model_id = str(body.get("model_id") or "")
    part_id = str(body.get("part_id") or "")
    selections = list(body.get("selections") or [])
    if not selections:
        raise HTTPException(status_code=400, detail="selections must not be empty")
    stp_path = _resolve_model_step(current_user, model_id, part_id)
    svc = get_v3_service()

    render_id = f"{part_id}_{uuid.uuid4().hex[:8]}"
    out_dir = bridge.output_root / model_id / "_users" / current_user.id / "_v3_renders" / render_id
    out_dir.mkdir(parents=True, exist_ok=True)

    def _work():
        return svc.render_and_optionally_archive(
            stp_path,
            selections,
            out_dir,
            part_name=str(body.get("part_name") or part_id),
            profile_id=current_user.id,
            customer_id=body.get("customer_id") or None,
            material_process=str(body.get("material_process") or "UNSPECIFIED"),
            drawing_notes=tuple(body.get("drawing_notes") or ()),
            include_section=bool(body.get("include_section", False)),
            simplified_views=bool(body.get("simplified_views", False)),
            archive_to_personal=bool(body.get("archive_to_personal", False)),
        )

    res = _run_with_capacity_slot(
        kind="annotation",
        current_user=current_user,
        model_id=model_id,
        part_id=part_id,
        fn=_work,
    )

    files_urls: Dict[str, str] = {}
    for key, fname in (("dxf", "v3_multiview.dxf"), ("svg", "v3_multiview.svg"), ("pdf", "v3_multiview.pdf"), ("png", "v3_multiview.png")):
        fp = out_dir / fname
        if fp.is_file():
            files_urls[key] = _file_url_from_output(bridge, fp)

    return {
        "success": bool(res.get("success", True)),
        "engine_id": ENGINE_ID,
        "render_id": render_id,
        "model_id": model_id,
        "part_id": part_id,
        "part_name": str(body.get("part_name") or part_id),
        "files": files_urls,
        "views": res.get("views"),
        "paper_scale": res.get("paper_scale"),
        "paper_scale_label": res.get("paper_scale_label"),
        "layout_strategy": res.get("layout_strategy"),
        "audit": res.get("audit"),
        "archived": res.get("archived"),
        "archived_snapshot_id": (res.get("archived") or {}).get("snapshot_id"),
    }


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
    # v2 cache uses explicit 1600x1130 px SVG Page so browser never renders tiny mm-sized SVGs
    cached_svg = cache_dir / f"{safe_stem}_{key_hash}_v2.svg"

    if not cached_svg.is_file() or cached_svg.stat().st_size < 200:
        import ezdxf
        from ezdxf.addons.drawing import Frontend, RenderContext
        from ezdxf.addons.drawing.config import BackgroundPolicy, Configuration
        from ezdxf.addons.drawing.layout import Margins, Page, Units
        from ezdxf.addons.drawing.svg import SVGBackend

        doc = ezdxf.readfile(str(dxf_path))
        ctx = RenderContext(doc)
        backend = SVGBackend()
        cfg = Configuration(background_policy=BackgroundPolicy.CUSTOM, custom_bg_color="#121820")
        Frontend(ctx, backend, config=cfg).draw_layout(doc.modelspace())
        svg_str = backend.get_string(Page(1600, 1130, Units.px, Margins.all(18)))
        cached_svg.write_text(svg_str, encoding="utf-8")

    return FileResponse(str(cached_svg), media_type="image/svg+xml")


@router.get("/jobs/active")
def list_active_v3_jobs(current_user: CurrentUser = Depends(require_user)):
    all_jobs = get_v3_active_jobs_snapshot()
    if getattr(current_user, "is_admin", False):
        return {"jobs": all_jobs, "total_active": len(all_jobs)}
    mine = [j for j in all_jobs if j.get("owner_user_id") == current_user.id]
    return {"jobs": mine, "total_active": len(all_jobs)}
