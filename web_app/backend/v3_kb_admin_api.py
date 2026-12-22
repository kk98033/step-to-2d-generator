"""Administrator API for V3 Company Historical Knowledge Base & Folder Batch Ingestion."""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, Request, UploadFile

from drawing_v3_aag.historical_v3.admin_ingest_service import (
    KB_ALLOWED_UPLOAD_EXTS,
    KB_MAX_SINGLE_FILE_BYTES,
    KB_MAX_SUBMISSION_FILES,
    KbStagingManager,
    V3KnowledgeBaseAdminService,
)
from web_app.backend.account_api import require_admin, require_user
from web_app.backend.identity_store import CurrentUser
from web_app.backend import v3_aag_api

router = APIRouter(prefix="/api/admin/v3-kb", tags=["admin-v3-kb"])
submission_router = APIRouter(prefix="/api/kb/submissions", tags=["kb-submissions"])

_kb_lock = threading.RLock()
_kb_admin_service: Optional[V3KnowledgeBaseAdminService] = None
_kb_staging_manager: Optional[KbStagingManager] = None


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _invalidate_ref_dxf_cache() -> None:
    with v3_aag_api._ref_dxf_index_lock:
        v3_aag_api._ref_dxf_index = None


def get_kb_staging_manager() -> KbStagingManager:
    global _kb_staging_manager
    with _kb_lock:
        env_dir = os.environ.get("CAD_KB_STAGING_DIR", "").strip()
        if env_dir:
            root = Path(env_dir).expanduser()
        else:
            bridge = v3_aag_api._require_bridge()
            root = bridge.output_root.parent / "uploads_staging"
        if _kb_staging_manager is None or _kb_staging_manager.staging_root.resolve() != root.resolve():
            _kb_staging_manager = KbStagingManager(root)
        return _kb_staging_manager


def _forward_bom_files_to_service(files_dir: Path, cookie_header: str) -> List[Dict[str, Any]]:
    """Forward any uploaded .xlsx/.xls BOM files inside a submission to the DrawBridge BOM microservice."""
    bom_url = os.environ.get("BOM_SERVICE_URL", "http://127.0.0.1:8010").rstrip("/")
    results: List[Dict[str, Any]] = []
    bom_files = [
        fp for fp in sorted(files_dir.rglob("*"))
        if fp.is_file()
        and fp.suffix.lower() in (".xlsx", ".xls")
        and not fp.name.startswith("~$")
        and not fp.name.startswith(".")
    ]
    for fp in bom_files:
        try:
            url = f"{bom_url}/api/bom/upload?filename={urllib.parse.quote(fp.name)}"
            headers = {
                "Content-Type": "application/octet-stream",
                "X-DrawBridge-BOM": "1",
            }
            if cookie_header:
                headers["Cookie"] = cookie_header
            req = urllib.request.Request(url, data=fp.read_bytes(), method="POST", headers=headers)
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                results.append({"filename": fp.name, "ok": True, **data})
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:200]
            results.append({"filename": fp.name, "ok": False, "error": f"HTTP {exc.code}: {err_body}"})
        except Exception as exc:
            results.append({"filename": fp.name, "ok": False, "error": str(exc)})
    return results


def _approve_submission_impl(
    submission_id: str,
    *,
    admin: CurrentUser,
    scheme_id: str = "COMPANY_MAIN",
    batch_name: str = "",
    skip_duplicates: bool = True,
    review_notes: str = "",
    cookie_header: str = "",
) -> Dict[str, Any]:
    kb = get_kb_admin_service()
    staging = get_kb_staging_manager()
    sub = staging.get_submission(submission_id)
    if sub is None:
        raise HTTPException(status_code=404, detail=f"找不到投稿紀錄：{submission_id}")
    if sub.get("status") == "INGESTING":
        raise HTTPException(status_code=409, detail="此投稿正在解析入庫中，請稍候完成")

    files_dir = staging.get_files_dir(submission_id)
    reviewer = admin.email or admin.username or admin.id
    scan = kb.scan_folder(folder_path=str(files_dir))
    bom_results = _forward_bom_files_to_service(files_dir, cookie_header) if scan.get("bom_count", 0) > 0 else []

    has_cad_or_step = int(scan.get("total_cad_files") or 0) > 0 or int(scan.get("step_count") or 0) > 0
    if not has_cad_or_step:
        updated = staging.update_submission(
            submission_id,
            status="APPROVED",
            reviewed_by=reviewer,
            reviewed_at=_utc_iso(),
            review_notes=review_notes.strip(),
            bom_results=bom_results,
            scan_summary={
                **(sub.get("scan_summary") or {}),
                "bom_count": int(scan.get("bom_count") or 0),
            },
            ingest_result={
                "ingested_drawings": 0,
                "archived_steps": 0,
                "bom_uploaded": sum(1 for r in bom_results if r.get("ok")),
            },
        )
        return {"status": "ok", "submission": updated, "job": None, "bom_results": bom_results}

    def _on_done(done_status: str, summary: Dict[str, Any]) -> None:
        try:
            staging.update_submission(
                submission_id,
                status="APPROVED" if done_status == "completed" else "FAILED",
                batch_id=summary.get("batch_id"),
                ingest_result=summary,
                bom_results=bom_results,
            )
        except Exception:
            pass

    eff_batch_name = batch_name.strip() or f"[投稿核准] {sub.get('title') or submission_id}"
    eff_notes = review_notes.strip() or f"投稿人：{sub.get('submitted_by_email') or sub.get('submitted_by_name')} | {sub.get('notes') or ''}"

    try:
        job = kb.start_ingest_job(
            folder_path=str(files_dir),
            batch_name=eff_batch_name,
            scheme_id=scheme_id or "COMPANY_MAIN",
            skip_duplicates=bool(skip_duplicates),
            notes=eff_notes,
            imported_by=reviewer,
            on_job_finished=_on_done,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    updated = staging.update_submission(
        submission_id,
        status="INGESTING",
        reviewed_by=reviewer,
        reviewed_at=_utc_iso(),
        review_notes=review_notes.strip(),
        bom_results=bom_results,
    )
    return {"status": "ok", "submission": updated, "job": job, "bom_results": bom_results}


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
    staging = get_kb_staging_manager()
    stats = kb.store.get_stats()
    pending = staging.list_submissions(status="PENDING_REVIEW")
    return {
        "status": "ok",
        "stats": stats,
        "config": kb.get_config(),
        "schemes": kb.store.list_schemes(),
        "batches_count": len(kb.store.list_batches()),
        "pending_submissions_count": len(pending),
        "staging_root": str(staging.staging_root),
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


# ---------------------------------------------------------------------------
# Staged Web Upload & Admin Review Queue
# ---------------------------------------------------------------------------

@router.get("/submissions")
def admin_list_submissions(
    status: Optional[str] = Query(None),
    admin: CurrentUser = Depends(require_admin),
):
    staging = get_kb_staging_manager()
    items = staging.list_submissions(status=status or None)
    pending_count = sum(1 for it in staging.list_submissions() if it.get("status") == "PENDING_REVIEW")
    return {
        "status": "ok",
        "submissions": items,
        "count": len(items),
        "pending_count": pending_count,
        "staging_root": str(staging.staging_root),
    }


@router.post("/submissions/{submission_id}/rescan")
def admin_rescan_submission(
    submission_id: str,
    admin: CurrentUser = Depends(require_admin),
):
    kb = get_kb_admin_service()
    staging = get_kb_staging_manager()
    try:
        updated = staging.rescan_submission(submission_id, kb)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "ok", "submission": updated}


@router.post("/submissions/{submission_id}/approve")
def admin_approve_submission(
    submission_id: str,
    request: Request,
    body: Optional[Dict[str, Any]] = Body(default=None),
    admin: CurrentUser = Depends(require_admin),
):
    payload = body or {}
    return _approve_submission_impl(
        submission_id,
        admin=admin,
        scheme_id=str(payload.get("scheme_id") or "COMPANY_MAIN"),
        batch_name=str(payload.get("batch_name") or ""),
        skip_duplicates=bool(payload.get("skip_duplicates", True)),
        review_notes=str(payload.get("review_notes") or ""),
        cookie_header=request.headers.get("cookie", ""),
    )


@router.post("/submissions/{submission_id}/reject")
def admin_reject_submission(
    submission_id: str,
    body: Optional[Dict[str, Any]] = Body(default=None),
    admin: CurrentUser = Depends(require_admin),
):
    staging = get_kb_staging_manager()
    sub = staging.get_submission(submission_id)
    if sub is None:
        raise HTTPException(status_code=404, detail=f"找不到投稿紀錄：{submission_id}")
    if sub.get("status") == "INGESTING":
        raise HTTPException(status_code=409, detail="正在入庫中的投稿無法退回")
    reason = str((body or {}).get("review_notes") or "").strip() or "管理員退回此批資料"
    updated = staging.update_submission(
        submission_id,
        status="REJECTED",
        reviewed_by=admin.email or admin.username or admin.id,
        reviewed_at=_utc_iso(),
        review_notes=reason,
    )
    return {"status": "ok", "submission": updated}


@router.delete("/submissions/{submission_id}")
def admin_delete_submission(
    submission_id: str,
    admin: CurrentUser = Depends(require_admin),
):
    staging = get_kb_staging_manager()
    sub = staging.get_submission(submission_id)
    if sub is None:
        raise HTTPException(status_code=404, detail=f"找不到投稿紀錄：{submission_id}")
    if sub.get("status") == "INGESTING":
        raise HTTPException(status_code=409, detail="正在入庫中的投稿無法刪除")
    deleted = staging.delete_submission(submission_id)
    return {"status": "ok", "deleted": deleted}


# --- Authenticated Engineer & Admin Submission Endpoints (/api/kb/submissions) ---

@submission_router.get("/capabilities")
def kb_submission_capabilities(current_user: CurrentUser = Depends(require_user)):
    kb = get_kb_admin_service()
    cfg = kb.get_config()
    oda = cfg.get("oda_status") or {}
    return {
        "status": "ok",
        "oda_available": bool(oda.get("available")),
        "oda_message": str(oda.get("message") or ""),
        "accepted_extensions": sorted(KB_ALLOWED_UPLOAD_EXTS),
        "max_single_file_mb": KB_MAX_SINGLE_FILE_BYTES // (1024 * 1024),
        "max_files": KB_MAX_SUBMISSION_FILES,
        "is_admin": bool(getattr(current_user, "is_admin", False) or getattr(current_user, "role", "") == "ADMIN"),
    }


@submission_router.post("/upload")
async def kb_upload_submission(
    request: Request,
    files: List[UploadFile] = File(...),
    title: str = Form(""),
    notes: str = Form(""),
    auto_approve: bool = Form(False),
    scheme_id: str = Form("COMPANY_MAIN"),
    skip_duplicates: bool = Form(True),
    current_user: CurrentUser = Depends(require_user),
):
    kb = get_kb_admin_service()
    staging = get_kb_staging_manager()
    uploaded_items: List[tuple[str, bytes]] = []
    for uf in files:
        fname = uf.filename or "unnamed"
        raw = await uf.read()
        uploaded_items.append((fname, raw))

    try:
        submission = staging.create_submission_from_uploads(
            uploaded_items,
            title=title,
            notes=notes,
            submitted_by_id=str(current_user.id),
            submitted_by_email=str(getattr(current_user, "email", "") or ""),
            submitted_by_name=str(getattr(current_user, "display_name", "") or getattr(current_user, "username", "") or current_user.id),
            submitted_by_role=str(getattr(current_user, "role", "ENGINEER")),
            kb_service=kb,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    is_admin = bool(getattr(current_user, "is_admin", False) or getattr(current_user, "role", "") == "ADMIN")
    if auto_approve and is_admin:
        approved = _approve_submission_impl(
            submission["submission_id"],
            admin=current_user,
            scheme_id=scheme_id or "COMPANY_MAIN",
            batch_name=title.strip(),
            skip_duplicates=bool(skip_duplicates),
            review_notes="管理員網頁直接上傳並核准入庫",
            cookie_header=request.headers.get("cookie", ""),
        )
        return {
            "status": "ok",
            "auto_approved": True,
            "submission": approved["submission"],
            "job": approved["job"],
            "bom_results": approved["bom_results"],
        }

    return {
        "status": "ok",
        "auto_approved": False,
        "submission": submission,
        "job": None,
        "bom_results": [],
    }


@submission_router.get("/mine")
def kb_list_my_submissions(current_user: CurrentUser = Depends(require_user)):
    staging = get_kb_staging_manager()
    items = staging.list_submissions(owner_user_id=str(current_user.id))
    return {"status": "ok", "submissions": items, "count": len(items)}


@submission_router.delete("/{submission_id}")
def kb_delete_my_submission(
    submission_id: str,
    current_user: CurrentUser = Depends(require_user),
):
    staging = get_kb_staging_manager()
    sub = staging.get_submission(submission_id)
    if sub is None:
        raise HTTPException(status_code=404, detail=f"找不到投稿紀錄：{submission_id}")
    is_admin = bool(getattr(current_user, "is_admin", False) or getattr(current_user, "role", "") == "ADMIN")
    if (not is_admin) and str(sub.get("submitted_by_id") or "") != str(current_user.id):
        raise HTTPException(status_code=403, detail="僅能撤回自己上傳的投稿紀錄")
    if sub.get("status") == "INGESTING":
        raise HTTPException(status_code=409, detail="正在入庫中的投稿無法撤回")
    if (not is_admin) and sub.get("status") == "APPROVED":
        raise HTTPException(status_code=400, detail="已核准入庫的批次無法由一般帳號刪除，請聯絡管理員")
    deleted = staging.delete_submission(submission_id)
    return {"status": "ok", "deleted": deleted}
