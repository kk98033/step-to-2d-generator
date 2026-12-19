"""Administrator API for V3 Company Historical Knowledge Base & Folder Batch Ingestion."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query

from drawing_v3_aag.historical_v3.admin_ingest_service import V3KnowledgeBaseAdminService
from web_app.backend.account_api import require_admin
from web_app.backend.identity_store import CurrentUser
from web_app.backend import v3_aag_api

router = APIRouter(prefix="/api/admin/v3-kb", tags=["admin-v3-kb"])

_kb_lock = threading.RLock()
_kb_admin_service: Optional[V3KnowledgeBaseAdminService] = None


def _invalidate_ref_dxf_cache() -> None:
    with v3_aag_api._ref_dxf_index_lock:
        v3_aag_api._ref_dxf_index = None


def get_kb_admin_service() -> V3KnowledgeBaseAdminService:
    global _kb_admin_service
    with _kb_lock:
        svc = v3_aag_api.get_v3_service()
        hstore = svc.tolerance._get_v3_hist_store()
        if hstore is None:
            raise HTTPException(status_code=503, detail="V3 歷史圖庫資料庫尚未掛載或不可用")
        if _kb_admin_service is None or _kb_admin_service.store.db_path != hstore.db_path:
            bridge = v3_aag_api._require_bridge()
            default_inbox = bridge.output_root.parent / "inbox"
            env_ref = os.environ.get("CAD_TOLERANCE_DXF_DIR") or os.environ.get("CAD_NEW_EXAMPLE_DIR")
            default_archive = Path(env_ref) if env_ref else (hstore.db_path.parent / "dxf_reference")
            _kb_admin_service = V3KnowledgeBaseAdminService(
                hstore,
                default_inbox_dir=default_inbox,
                default_dxf_archive_dir=default_archive,
                on_dxf_updated=_invalidate_ref_dxf_cache,
            )
        return _kb_admin_service


@router.get("/overview")
def kb_overview(admin: CurrentUser = Depends(require_admin)):
    kb = get_kb_admin_service()
    stats = kb.store.get_stats()
    return {
        "status": "ok",
        "stats": stats,
        "config": kb.get_config(),
        "schemes": kb.store.list_schemes(),
        "batches_count": len(kb.store.list_batches()),
        "ingest_job": kb.get_job_status(),
    }


@router.put("/config")
def kb_update_config(
    body: Dict[str, Any] = Body(...),
    admin: CurrentUser = Depends(require_admin),
):
    kb = get_kb_admin_service()
    try:
        cfg = kb.update_config(
            inbox_folder=body.get("inbox_folder"),
            dxf_archive_folder=body.get("dxf_archive_folder"),
            oda_converter_path=body.get("oda_converter_path"),
        )
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"無法建立或存取資料夾：{exc}") from exc
    return {"status": "ok", "config": cfg}


@router.get("/schemes")
def kb_list_schemes(admin: CurrentUser = Depends(require_admin)):
    kb = get_kb_admin_service()
    return {"status": "ok", "schemes": kb.store.list_schemes()}


@router.post("/schemes")
def kb_create_scheme(
    body: Dict[str, Any] = Body(...),
    admin: CurrentUser = Depends(require_admin),
):
    kb = get_kb_admin_service()
    try:
        created = kb.store.create_scheme(
            name=str(body.get("name") or ""),
            description=str(body.get("description") or ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "ok", "scheme": created}


@router.post("/scan")
def kb_scan_folder(
    body: Optional[Dict[str, Any]] = Body(default=None),
    admin: CurrentUser = Depends(require_admin),
):
    kb = get_kb_admin_service()
    folder_path = (body or {}).get("folder_path")
    try:
        result = kb.scan_folder(folder_path=folder_path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "ok", **result}


@router.post("/ingest")
def kb_start_ingest(
    body: Dict[str, Any] = Body(...),
    admin: CurrentUser = Depends(require_admin),
):
    kb = get_kb_admin_service()
    try:
        job = kb.start_ingest_job(
            folder_path=body.get("folder_path"),
            batch_name=str(body.get("batch_name") or ""),
            scheme_id=str(body.get("scheme_id") or "COMPANY_MAIN"),
            skip_duplicates=bool(body.get("skip_duplicates", True)),
            notes=str(body.get("notes") or ""),
            imported_by=admin.email or admin.username or admin.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"status": "ok", "job": job}


@router.get("/ingest/status")
def kb_ingest_status(admin: CurrentUser = Depends(require_admin)):
    kb = get_kb_admin_service()
    return {"status": "ok", "job": kb.get_job_status()}


@router.get("/batches")
def kb_list_batches(admin: CurrentUser = Depends(require_admin)):
    kb = get_kb_admin_service()
    return {"status": "ok", "batches": kb.store.list_batches()}


@router.post("/batches/{batch_id}/rollback")
def kb_rollback_batch(
    batch_id: str,
    admin: CurrentUser = Depends(require_admin),
):
    kb = get_kb_admin_service()
    try:
        result = kb.store.rollback_batch(batch_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _invalidate_ref_dxf_cache()
    return {"status": "ok", **result}


@router.get("/drawings")
def kb_list_drawings(
    batch_id: Optional[str] = Query(None),
    scheme_id: Optional[str] = Query(None),
    domain: Optional[str] = Query(None),
    part_family: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    limit: int = Query(80, ge=1, le=300),
    offset: int = Query(0, ge=0),
    admin: CurrentUser = Depends(require_admin),
):
    kb = get_kb_admin_service()
    return {
        "status": "ok",
        **kb.store.list_drawings(
            batch_id=batch_id or None,
            scheme_id=scheme_id or None,
            domain=domain or None,
            part_family=part_family or None,
            search=q or None,
            limit=limit,
            offset=offset,
        ),
    }


@router.patch("/drawings/{drawing_file}")
def kb_toggle_drawing(
    drawing_file: str,
    body: Dict[str, Any] = Body(...),
    admin: CurrentUser = Depends(require_admin),
):
    kb = get_kb_admin_service()
    if "enabled" not in body:
        raise HTTPException(status_code=400, detail="enabled boolean is required")
    try:
        res = kb.store.set_drawing_enabled(drawing_file, bool(body["enabled"]))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"status": "ok", **res}


@router.delete("/drawings/{drawing_file}")
def kb_delete_drawing(
    drawing_file: str,
    admin: CurrentUser = Depends(require_admin),
):
    kb = get_kb_admin_service()
    try:
        res = kb.store.delete_drawing(drawing_file)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"status": "ok", **res}
