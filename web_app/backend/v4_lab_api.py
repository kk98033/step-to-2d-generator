"""V4 Lab FastAPI Router (`/api/v4/*`).

Exposes V4 Lab capabilities while keeping all `/api/v3/*` routes 100%
backward-compatible:
- `GET  /api/v4/lab-info` — V4 Lab edition badge, sandbox isolation status, and DB/BOM counts.
- `POST /api/v4/generate-notes` — Strict 4-tier (L1/L2/L3/L4) evidence-backed engineering notes.
- `POST /api/v4/derived-materials` — Full parent-child BOM hierarchy + 4-status derived materials.
- `POST /api/v4/derived-materials/generate-2d` — Verified 1:1 mm parametric 2D sheet DXF/SVG/PNG generator.
- `GET  /api/v4/derived-materials/sheets/{sheet_id}/{filename}` — User-scoped generated 2D sheet artifacts.
- `POST /api/v4/derived-materials/download-pack` — Cleanly separated companion ZIP pack (BOM CSV +
  `generated_verified/` + `historical_reference/`).

Zero runtime imports from `experimental_lab`.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import FileResponse

from drawing_v3_aag.engine.derived_materials_engine import (
    STATUS_GENERATED_VERIFIED,
    STATUS_HISTORICAL_REFERENCE,
    build_companion_download_zip,
    resolve_derived_materials,
)
from drawing_v3_aag.engine.engineering_notes_engine import (
    filter_confirmed_notes_for_drawing,
    generate_structured_engineering_notes,
)
from drawing_v3_aag.engine.parametric_2d_sheet_generator import (
    generate_parametric_2d_sheet,
)
from drawing_v3_aag.historical_v3.bom_store import extract_part_no_and_rev
from drawing_v3_aag.historical_v3.schema_store import DEFAULT_V3_HIST_DB
from web_app.backend.account_api import require_user
from web_app.backend.identity_store import CurrentUser
from web_app.backend import v3_aag_api

router = APIRouter(prefix="/api/v4", tags=["v4-lab"])

REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_SANDBOX_DIR = REPO_ROOT / "web_app" / "backend" / "data" / "exp_v4_sandbox"


def _resolve_v4_db_path() -> Tuple[Path, bool]:
    """Return `(active_v4_db_path, sandbox_isolated)`."""
    env_v4 = os.environ.get("CAD_V4_HISTORICAL_DB", "").strip()
    if env_v4:
        p = Path(env_v4)
        lab_mode = os.environ.get("CAD_V4_LAB_MODE", "").strip().lower() in {"1", "true", "yes", "on"}
        is_sbx = lab_mode or ("sandbox" in str(p).lower())
        return (p, is_sbx)
    sandbox_v5_db = _DEFAULT_SANDBOX_DIR / "v5_historical_tolerances.db"
    if sandbox_v5_db.is_file():
        return (sandbox_v5_db, True)
    sandbox_db = _DEFAULT_SANDBOX_DIR / "v4_historical_tolerances.db"
    if sandbox_db.is_file():
        return (sandbox_db, True)
    env_v3 = os.environ.get("CAD_V3_HISTORICAL_DB", "").strip()
    if env_v3:
        p = Path(env_v3)
        is_sbx = "sandbox" in str(p).lower()
        return (p, is_sbx)
    return (DEFAULT_V3_HIST_DB, False)


def _resolve_v4_stats_path() -> Path:
    env_stats = os.environ.get("CAD_V4_NOTES_STATS", "").strip()
    if env_stats:
        return Path(env_stats)
    return _DEFAULT_SANDBOX_DIR / "notes_corpus_stats.json"


def _v4_output_root() -> Path:
    bridge = getattr(v3_aag_api, "_bridge", None)
    if bridge is not None and getattr(bridge, "output_root", None) is not None:
        return Path(bridge.output_root)
    fallback = REPO_ROOT / "auto_2d_drawing" / "output"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def _safe_id(value: str, label: str) -> str:
    cleaned = str(value or "").strip()
    if not cleaned or not re.fullmatch(r"[A-Za-z0-9._-]{1,96}", cleaned) or ".." in cleaned:
        raise HTTPException(status_code=400, detail=f"Invalid {label}")
    return cleaned


def _run_v4_with_capacity_slot(
    *,
    kind: str,
    current_user: CurrentUser,
    model_id: str,
    part_id: str,
    operation: str,
    fn: Callable[[], Any],
    fast_cached: bool = False,
) -> Any:
    """Route heavy V4 Lab endpoints through V3's capacity slot + active-job visibility bridge."""
    if getattr(v3_aag_api, "_bridge", None) is not None:
        return v3_aag_api._run_with_capacity_slot(
            kind=kind,
            current_user=current_user,
            model_id=model_id or "v4_lab",
            part_id=part_id or operation,
            operation=operation,
            engine="v4_lab",
            fast_cached=fast_cached,
            fn=fn,
        )
    return fn()


def _load_step_context_optional(
    current_user: CurrentUser,
    model_id: str,
    part_id: str,
    *,
    stp_path: Optional[Path] = None,
) -> Tuple[Any, Any, Optional[Dict[str, Any]]]:
    """Load cached or freshly analysed `(shape, aag, analysis)` when `model_id` & `part_id` are given."""
    if stp_path is None:
        if not model_id or not part_id:
            return (None, None, None)
        stp_path = v3_aag_api._resolve_model_step(current_user, model_id, part_id)
    svc = v3_aag_api.get_v3_service()
    analysis_result = svc.load_and_analyse(stp_path, profile_id=current_user.id)
    cached = svc.get_cached_shape_and_aag(stp_path)
    shape = cached[0] if cached else None
    aag = cached[1] if cached else None
    return (shape, aag, analysis_result)


# ---------------------------------------------------------------------------
# 1. V4 Lab Status & Sandbox Info
# ---------------------------------------------------------------------------


@router.get("/lab-info")
def get_v4_lab_info(current_user: CurrentUser = Depends(require_user)):
    """Return V4 Lab edition metadata, sandbox isolation flag, and DB/BOM counts."""
    db_path, sandbox_isolated = _resolve_v4_db_path()
    stats_path = _resolve_v4_stats_path()

    db_drawings_count = 0
    bom_count = 0
    bom_non_blind_count = 0
    notes_items_count = 0

    if db_path.is_file():
        try:
            with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                tables = {
                    str(r[0])
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                if "drawings" in tables:
                    db_drawings_count = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM drawings WHERE COALESCE(admin_disabled, 0) = 0"
                        ).fetchone()[0]
                    )
                if "bom_documents" in tables:
                    bom_count = int(conn.execute("SELECT COUNT(*) FROM bom_documents").fetchone()[0])
                    bom_non_blind_count = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM bom_documents WHERE COALESCE(is_blind_holdout, 0) = 0"
                        ).fetchone()[0]
                    )
                if "drawing_notes_items" in tables:
                    notes_items_count = int(
                        conn.execute("SELECT COUNT(*) FROM drawing_notes_items").fetchone()[0]
                    )
        except Exception:
            pass

    return {
        "engine_edition": "V4_LAB",
        "v5_engine_active": bool(db_path.is_file() and db_path.name.startswith("v5_")),
        "engine_version": "V5.0" if (db_path.is_file() and db_path.name.startswith("v5_")) else "V4.4",
        "audit_gates_total": 14,
        "sandbox_isolated": bool(sandbox_isolated),
        "db_name": db_path.name if db_path.is_file() else "",
        "db_drawings_count": db_drawings_count,
        "bom_count": bom_count,
        "bom_non_blind_count": bom_non_blind_count,
        "notes_items_count": notes_items_count,
        "notes_corpus_stats_available": bool(stats_path.is_file()),
        "capabilities": [
            "structured_4tier_engineering_notes",
            "parent_child_bom_derived_materials",
            "verified_parametric_2d_sheet_generator",
            "cjk_dxf_svg_png_rendering",
        ],
    }


# ---------------------------------------------------------------------------
# 2. Strict 4-Tier Engineering Notes API
# ---------------------------------------------------------------------------


@router.post("/generate-notes")
def generate_notes_v4(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    """Generate strict 4-tier (L1/L2/L3/L4) evidence-backed engineering notes."""
    model_id = str(body.get("model_id") or "").strip()
    part_id = str(body.get("part_id") or "").strip()
    stp_path: Optional[Path] = None
    if model_id and part_id:
        stp_path = v3_aag_api._resolve_model_step(current_user, model_id, part_id)

    db_path, _ = _resolve_v4_db_path()
    stats_path = _resolve_v4_stats_path()

    def _work() -> Dict[str, Any]:
        shape, aag, analysis = _load_step_context_optional(
            current_user, model_id, part_id, stp_path=stp_path
        )
        if analysis is None and isinstance(body.get("analysis_override"), dict):
            analysis = body["analysis_override"]

        res = generate_structured_engineering_notes(
            shape=shape,
            aag=aag,
            analysis=analysis,
            reference_drawing_file=body.get("reference_drawing_file") or None,
            material_process=str(body.get("material_process") or "UNSPECIFIED"),
            material_grade=body.get("material_grade") or None,
            part_family=body.get("part_family") or None,
            selected_tolerances=body.get("selected_tolerances") or None,
            historical_db_path=db_path if db_path.is_file() else None,
            corpus_stats_path=stats_path if stats_path.is_file() else None,
        )

        confirmed_ids = body.get("confirmed_note_ids")
        excluded_ids = body.get("excluded_note_ids")
        edited_texts = body.get("edited_texts") if isinstance(body.get("edited_texts"), dict) else None
        res["drawing_ready_notes"] = filter_confirmed_notes_for_drawing(
            res,
            confirmed_ids=confirmed_ids,
            excluded_ids=excluded_ids,
            edited_texts=edited_texts,
        )
        return res

    return _run_v4_with_capacity_slot(
        kind="analysis",
        current_user=current_user,
        model_id=model_id,
        part_id=part_id or str(body.get("reference_drawing_file") or "notes"),
        operation="v4_generate_notes",
        fn=_work,
    )


# ---------------------------------------------------------------------------
# 3. Parent-Child BOM + 4-Status Derived Materials API
# ---------------------------------------------------------------------------


@router.post("/derived-materials")
def resolve_derived_materials_v4(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    """Resolve derived companion materials via full parent-child BOM hierarchy (blind hold-outs excluded)."""
    model_id = str(body.get("model_id") or "").strip()
    part_id = str(body.get("part_id") or "").strip()
    stp_path: Optional[Path] = None
    if model_id and part_id:
        stp_path = v3_aag_api._resolve_model_step(current_user, model_id, part_id)

    part_no = str(body.get("part_no") or "").strip()
    revision = str(body.get("revision") or "").strip()
    reference_drawing_file = body.get("reference_drawing_file") or None
    similar_drawings = list(body.get("similar_drawings") or ())
    part_family = str(body.get("part_family") or "").strip()
    present_3d_part_nos = list(body.get("present_3d_part_nos") or ())
    part_bbox_mm = body.get("part_bbox_mm")
    db_path, _ = _resolve_v4_db_path()

    def _work() -> Dict[str, Any]:
        eff_part_no = part_no
        eff_revision = revision
        eff_part_family = part_family
        eff_bbox = part_bbox_mm
        eff_similar = list(similar_drawings)

        if stp_path is not None:
            _, aag, analysis = _load_step_context_optional(
                current_user, model_id, part_id, stp_path=stp_path
            )
            if not eff_part_no:
                p_from_id, rev_from_id = extract_part_no_and_rev(part_id)
                if p_from_id:
                    eff_part_no = p_from_id
                    if not eff_revision and rev_from_id:
                        eff_revision = rev_from_id
            if analysis:
                if not eff_part_family:
                    eff_part_family = str((analysis.get("classification") or {}).get("part_family") or "GENERAL")
                if not eff_bbox:
                    if aag is not None and getattr(aag, "size", None) is not None:
                        eff_bbox = [round(float(v), 3) for v in aag.size]
                    else:
                        sz = (analysis.get("aag_summary") or {}).get("bbox_size")
                        if sz:
                            eff_bbox = sz
                if not eff_similar:
                    eff_similar = list(analysis.get("similar_drawings") or ())

        # Strict governance: user-facing API ALWAYS keeps include_blind=False!
        return resolve_derived_materials(
            part_no=eff_part_no or None,
            revision=eff_revision or None,
            reference_drawing_file=reference_drawing_file,
            similar_drawings=eff_similar,
            part_family=eff_part_family or "GENERAL",
            present_3d_part_nos=present_3d_part_nos,
            part_bbox_mm=eff_bbox,
            historical_db_path=db_path if db_path.is_file() else None,
            include_blind=False,
        )

    return _run_v4_with_capacity_slot(
        kind="analysis",
        current_user=current_user,
        model_id=model_id,
        part_id=part_id or part_no or "derived_materials",
        operation="v4_derived_materials",
        fn=_work,
    )


# ---------------------------------------------------------------------------
# 4. Verified Parametric 2D Sheet Generation & Artifact Serving
# ---------------------------------------------------------------------------


@router.post("/derived-materials/generate-2d")
def generate_parametric_2d_sheet_v4(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    """Generate a verified 1:1 mm parametric 2D sheet DXF/SVG/PNG."""
    model_id = str(body.get("model_id") or "").strip()
    if model_id:
        bridge = v3_aag_api._require_bridge()
        bridge.assert_model_access_fn(current_user, model_id)

    spec = {
        "shape_type": str(body.get("shape_type") or "RECTANGLE").strip().upper(),
        "part_name": str(body.get("part_name") or body.get("item_code") or "parametric_2d_sheet").strip(),
        "length_mm": body.get("length_mm"),
        "width_mm": body.get("width_mm"),
        "corner_radius_mm": body.get("corner_radius_mm", 0.0),
        "thickness_mm": body.get("thickness_mm"),
        "thickness_tolerance": body.get("thickness_tolerance"),
        "outer_diameter_mm": body.get("outer_diameter_mm"),
        "inner_diameter_mm": body.get("inner_diameter_mm", 0.0),
        "holes": body.get("holes") or [],
        "bolt_circle_holes": body.get("bolt_circle_holes"),
        "material": body.get("material"),
        "adhesive": body.get("adhesive"),
        "release_liner_direction": body.get("release_liner_direction"),
        "peel_strength": body.get("peel_strength"),
        "print_ink": body.get("print_ink"),
        "notes": body.get("notes") or [],
        "engineer_confirmed_markings": bool(body.get("engineer_confirmed_markings", False)),
        "label_text_fields": body.get("label_text_fields"),
    }

    sheet_id = f"sheet_{uuid.uuid4().hex[:10]}"
    out_dir = _v4_output_root() / "_v4_2d_sheets" / current_user.id / sheet_id
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        gen_res = _run_v4_with_capacity_slot(
            kind="annotation",
            current_user=current_user,
            model_id=model_id,
            part_id=spec["part_name"],
            operation="v4_generate_2d_sheet",
            fn=lambda: generate_parametric_2d_sheet(
                spec,
                out_dir,
                stem=sheet_id,
                render_visuals=bool(body.get("render_visuals", True)),
            ),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    files_urls: Dict[str, str] = {}
    for key, p_key in (
        ("dxf", "dxf_path"),
        ("svg", "svg_path"),
        ("png", "png_path"),
        ("verification_json", "verification_json_path"),
    ):
        fp_str = gen_res.get(p_key)
        if fp_str and Path(fp_str).is_file():
            fname = Path(fp_str).name
            files_urls[key] = f"/api/v4/derived-materials/sheets/{sheet_id}/{fname}"

    return {
        "sheet_id": sheet_id,
        "item_id": body.get("item_id"),
        "status": gen_res["status"],
        "passed": gen_res["passed"],
        "files": files_urls,
        "verification": gen_res["verification"],
        "unknown_parameters_requiring_confirmation": gen_res["unknown_parameters_requiring_confirmation"],
        "spec_used": spec,
    }


@router.get("/derived-materials/sheets/{sheet_id}/{filename}")
def get_parametric_2d_sheet_file_v4(
    sheet_id: str,
    filename: str,
    current_user: CurrentUser = Depends(require_user),
):
    """Serve a user-owned generated parametric 2D sheet file (DXF/SVG/PNG/JSON)."""
    safe_sid = _safe_id(sheet_id, "sheet_id")
    safe_fn = _safe_id(filename, "filename")
    target = (_v4_output_root() / "_v4_2d_sheets" / current_user.id / safe_sid / safe_fn).resolve()
    base = (_v4_output_root() / "_v4_2d_sheets" / current_user.id).resolve()

    try:
        target.relative_to(base)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="Access denied") from exc

    if not target.is_file():
        raise HTTPException(status_code=404, detail="Generated sheet file not found")

    ext = target.suffix.lower()
    media_map = {
        ".dxf": "application/dxf",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".json": "application/json",
    }
    return FileResponse(str(target), media_type=media_map.get(ext, "application/octet-stream"), filename=safe_fn)


def _collect_allowed_reference_roots(db_path: Path) -> List[Path]:
    """Collect server-configured reference DXF root directories for strict containment checks."""
    roots: List[Path] = []
    multi_dirs = os.environ.get("CAD_REFERENCE_DXF_DIRS", "").strip()
    if multi_dirs:
        for entry in multi_dirs.split(os.pathsep):
            entry = entry.strip()
            if entry and Path(entry).is_dir():
                roots.append(Path(entry).resolve())
    for env_key in ("CAD_TOLERANCE_DXF_DIR", "CAD_NEW_EXAMPLE_DIR", "CAD_REFERENCE_DIR"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            p = Path(raw)
            if p.is_dir():
                roots.append(p.resolve())
    if db_path.is_file():
        hist_dir = db_path.parent
        cfg_file = hist_dir / "kb_ingest_config.json"
        if cfg_file.is_file():
            try:
                cfg_data = json.loads(cfg_file.read_text(encoding="utf-8"))
                arc = str(cfg_data.get("dxf_archive_folder") or "").strip()
                if arc and Path(arc).is_dir():
                    roots.append(Path(arc).resolve())
            except Exception:
                pass
        default_hist_ref = hist_dir / "dxf_reference"
        if default_hist_ref.is_dir():
            roots.append(default_hist_ref.resolve())
    default_docker_ref = Path("/data/company-reference")
    if default_docker_ref.is_dir():
        roots.append(default_docker_ref.resolve())
    return roots


def _is_within_any_root(target: Path, roots: List[Path]) -> bool:
    resolved = target.resolve()
    for root in roots:
        try:
            resolved.relative_to(root.resolve())
            return True
        except ValueError:
            continue
    return False


def _resolve_allowed_reference_dxf_for_pack(
    db_path: Path,
    drawing_file: str,
    *,
    allowed_roots: List[Path],
) -> Optional[Path]:
    """Strictly resolve a historical reference DXF server-side from the active V4 DB.

    Security & governance gates:
    1. Rejects path separators / traversal tokens in `drawing_file`.
    2. Requires an active (`admin_disabled = 0`) row in the V4 SQLite `drawings` table.
    3. Rejects drawings exclusively linked to blind hold-out BOMs (`is_blind_holdout = 1`).
    4. Enforces `.dxf` suffix on resolved target AND directory containment within
       server-approved reference roots (or exact server-registered DB `dxf_path`).
    """
    df = str(drawing_file or "").strip()
    if not df or "/" in df or "\\" in df or ".." in df or not db_path.is_file():
        return None

    db_drawing_file = ""
    db_dxf_path = ""
    try:
        with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                """
                SELECT drawing_file, dxf_path
                FROM drawings
                WHERE drawing_file = ? AND COALESCE(admin_disabled, 0) = 0
                """,
                (df,),
            ).fetchone()
            if row is None:
                return None
            db_drawing_file = str(row["drawing_file"] or "")
            db_dxf_path = str(row["dxf_path"] or "")

            # Strict blind hold-out guard: refuse drawings exclusively linked to blind BOMs
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "bom_drawing_links" in tables and "bom_documents" in tables:
                b_row = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total_links,
                        COALESCE(
                            SUM(CASE WHEN COALESCE(bl.is_blind_holdout, 0) = 0 AND COALESCE(bd.is_blind_holdout, 0) = 0 THEN 1 ELSE 0 END),
                            0
                        ) AS non_blind_links
                    FROM bom_drawing_links bl
                    JOIN bom_documents bd ON bd.bom_id = bl.bom_id
                    WHERE bl.drawing_file = ?
                    """,
                    (db_drawing_file,),
                ).fetchone()
                if b_row is not None and int(b_row["total_links"] or 0) > 0 and int(b_row["non_blind_links"] or 0) == 0:
                    return None
    except Exception:
        return None

    try:
        fp = v3_aag_api._resolve_reference_dxf_path(db_dxf_path, db_drawing_file)
    except Exception:
        fp = None
    if fp is None or not fp.is_file():
        return None

    resolved_fp = fp.resolve()
    if resolved_fp.suffix.lower() != ".dxf":
        return None

    # Containment gate: must reside inside an approved reference root (or match exact server DB dxf_path)
    exact_db_match = False
    if db_dxf_path:
        try:
            db_p = Path(db_dxf_path)
            if db_p.suffix.lower() == ".dxf" and db_p.is_file() and db_p.resolve() == resolved_fp:
                exact_db_match = True
        except Exception:
            exact_db_match = False

    if not exact_db_match and not _is_within_any_root(resolved_fp, allowed_roots):
        return None

    return resolved_fp


# ---------------------------------------------------------------------------
# 5. Companion Download Pack ZIP
# ---------------------------------------------------------------------------


@router.post("/derived-materials/download-pack")
def download_companion_pack_v4(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    """Build and stream a cleanly separated companion ZIP pack.

    ZIP layout:
    - `derived_bom.csv`
    - `manifest.json`
    - `generated_verified/` (ONLY verified newly generated 2D sheets owned by `current_user`)
    - `historical_reference/` (clearly isolated reference drawings + warning README)
    """
    derived_items = list(body.get("derived_items") or ())
    sheet_ids = list(body.get("sheet_ids") or ())
    include_hist = bool(body.get("include_historical_references", True))
    raw_pack_name = str(body.get("pack_name") or "v4_companion_pack").strip()
    safe_pack_name = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_pack_name)[:64].strip("_") or "v4_companion_pack"

    user_sheets_root = (_v4_output_root() / "_v4_2d_sheets" / current_user.id).resolve()
    generated_files: List[Dict[str, Any]] = []

    for sid in sheet_ids:
        safe_sid = _safe_id(str(sid), "sheet_id")
        sdir = (user_sheets_root / safe_sid).resolve()
        try:
            sdir.relative_to(user_sheets_root)
        except ValueError:
            continue
        if not sdir.is_dir():
            continue

        # Enforce verification gate: ONLY include sheets with verification status == GENERATED_VERIFIED
        ver_files = list(sdir.glob("*_verification.json"))
        if not ver_files:
            continue
        try:
            ver_data = json.loads(ver_files[0].read_text(encoding="utf-8"))
        except Exception:
            continue
        if ver_data.get("status") != STATUS_GENERATED_VERIFIED or not ver_data.get("passed"):
            continue

        for ext in ("*.dxf", "*.svg", "*.png"):
            for fp in sorted(sdir.glob(ext)):
                if fp.is_file():
                    generated_files.append(
                        {"path": str(fp), "arcname": fp.name, "status": STATUS_GENERATED_VERIFIED}
                    )

    # Strictly server-side resolution of historical reference DXFs (NEVER trust client paths!)
    hist_ref_files: List[Dict[str, Any]] = []
    seen_ref_paths: set[str] = set()
    if include_hist:
        db_path, _ = _resolve_v4_db_path()
        allowed_roots = _collect_allowed_reference_roots(db_path)
        for it in derived_items:
            if not isinstance(it, dict):
                continue
            for cd in it.get("companion_drawings") or ():
                if not isinstance(cd, dict):
                    continue
                df = str(cd.get("drawing_file") or "").strip()
                if not df:
                    continue
                fp = _resolve_allowed_reference_dxf_for_pack(
                    db_path,
                    df,
                    allowed_roots=allowed_roots,
                )
                if fp is not None and fp.is_file():
                    key = str(fp.resolve())
                    if key not in seen_ref_paths:
                        seen_ref_paths.add(key)
                        hist_ref_files.append(
                            {
                                "path": str(fp),
                                "arcname": fp.name,
                                "status": STATUS_HISTORICAL_REFERENCE,
                            }
                        )

    pack_dir = _v4_output_root() / "_v4_packs" / current_user.id
    pack_dir.mkdir(parents=True, exist_ok=True)
    zip_path = pack_dir / f"{safe_pack_name}_{uuid.uuid4().hex[:8]}.zip"
    build_companion_download_zip(
        derived_items,
        generated_files=generated_files,
        historical_reference_files=hist_ref_files,
        out_zip_path=zip_path,
    )
    return FileResponse(str(zip_path), media_type="application/zip", filename=f"{safe_pack_name}.zip")


# ---------------------------------------------------------------------------
# 6. V5.1 Live Autonomous Convergence Monitor (Lab Sandbox Only)
# ---------------------------------------------------------------------------


def _require_v4_lab_sandbox() -> Path:
    if os.environ.get("CAD_V4_LAB_MODE", "").strip().lower() not in {"1", "true", "yes", "on"}:
        raise HTTPException(status_code=404, detail="V5 convergence monitor is only enabled in isolated lab mode")
    conv_dir = (_DEFAULT_SANDBOX_DIR / "v5_1_convergence").resolve()
    return conv_dir


def _is_inside_sandbox(candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(_DEFAULT_SANDBOX_DIR.resolve())
        return True
    except ValueError:
        return False


def _read_convergence_json(path: Path, default: Any = None) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _sanitize_ledger_for_web(ledger: Dict[str, Any]) -> Dict[str, Any]:
    """Strip host filesystem paths and replace image pointers with safe API URLs."""
    if not isinstance(ledger, dict):
        return {}
    models_raw = ledger.get("models") or {}
    models_clean: Dict[str, Any] = {}
    _img_ver = urllib.parse.quote(
        str(ledger.get("updated_at") or ledger.get("current_iteration") or "0"),
        safe="",
    )
    for mid, m in models_raw.items():
        if not isinstance(m, dict):
            continue
        views_clean: List[Dict[str, Any]] = []
        for vw in m.get("views") or []:
            vk = str(vw.get("view_key") or "unknown").lower()
            has_latest = bool(vw.get("latest_pair_png") and Path(str(vw["latest_pair_png"])).is_file())
            has_base = bool(vw.get("baseline_pair_png") and Path(str(vw["baseline_pair_png"])).is_file())
            views_clean.append({
                "view_key": vk,
                "view_label": vw.get("view_label") or vk.upper(),
                "status": vw.get("status") or "WARN",
                "polarity_status": vw.get("polarity_status") or "",
                "hits_label": vw.get("hits_label") or "",
                "root_cause": vw.get("root_cause") or "-",
                "verdict_summary": vw.get("verdict_summary") or "",
                "ok_points": list(vw.get("ok_points") or []),
                "defects": list(vw.get("defects") or []),
                "defect_ids": list(vw.get("defect_ids") or []),
                "user_signoff": vw.get("user_signoff"),
                "latest_pair_url": f"/api/v4/convergence/image/{mid}/view_latest__{vk}?v={_img_ver}" if has_latest else None,
                "baseline_pair_url": f"/api/v4/convergence/image/{mid}/view_baseline__{vk}?v={_img_ver}" if has_base else None,
            })

        has_latest_full = bool(m.get("latest_full_png") and Path(str(m["latest_full_png"])).is_file())
        has_base_full = bool(m.get("baseline_full_png") and Path(str(m["baseline_full_png"])).is_file())
        has_gt_full = bool(m.get("gt_full_png") and Path(str(m["gt_full_png"])).is_file())
        models_clean[mid] = {
            "id": mid,
            "category": m.get("category") or mid,
            "is_blind": bool(m.get("is_blind")),
            "is_anchor": bool(m.get("is_anchor")),
            "overall_verdict": m.get("overall_verdict") or "FAIL",
            "pixel_recall_label": m.get("pixel_recall_label") or "",
            "executive_summary": m.get("executive_summary") or "",
            "metrics": m.get("metrics") or {},
            "baseline_metrics": m.get("baseline_metrics") or {},
            "latest_full_url": f"/api/v4/convergence/image/{mid}/latest_full?v={_img_ver}" if has_latest_full else None,
            "baseline_full_url": f"/api/v4/convergence/image/{mid}/baseline_full?v={_img_ver}" if has_base_full else None,
            "gt_full_url": f"/api/v4/convergence/image/{mid}/gt_full?v={_img_ver}" if has_gt_full else None,
            "views": views_clean,
        }

    return {
        "schema_version": ledger.get("schema_version") or "1.0",
        "baseline_commit": ledger.get("baseline_commit") or "",
        "active_branch": ledger.get("active_branch") or "",
        "active_commit": ledger.get("active_commit") or "",
        "current_iteration": ledger.get("current_iteration", 0),
        "updated_at": ledger.get("updated_at") or "",
        "updated_display": ledger.get("updated_display") or "",
        "summary": ledger.get("summary") or {},
        "models": models_clean,
        "defects": ledger.get("defects") or [],
    }


@router.get("/convergence/state")
def get_v5_convergence_state(current_user: CurrentUser = Depends(require_user)):
    """Return real-time V5.1 convergence live status, defect ledger, and scoreboard history."""
    conv_dir = _require_v4_lab_sandbox()
    live_status = _read_convergence_json(conv_dir / "LIVE_STATUS.json", {}) or {}
    ledger_raw = _read_convergence_json(conv_dir / "DEFECT_LEDGER.json", {}) or {}
    ledger_clean = _sanitize_ledger_for_web(ledger_raw)

    history: List[Dict[str, Any]] = []
    sb_path = conv_dir / "SCOREBOARD_HISTORY.jsonl"
    if sb_path.is_file():
        for line in sb_path.read_text(encoding="utf-8").splitlines()[-50:]:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                row.pop("run_dir", None)
                history.append(row)
            except Exception:
                continue

    brief_path = conv_dir / "NEXT_DISPATCH_BRIEF.md"
    brief_md = brief_path.read_text(encoding="utf-8") if brief_path.is_file() else ""

    return {
        "initialized": bool(ledger_clean.get("models")),
        "live_status": live_status,
        "ledger": ledger_clean,
        "scoreboard_history": history,
        "next_dispatch_brief": brief_md,
    }


@router.get("/convergence/image/{model_id}/{slot}")
def get_v5_convergence_image(
    model_id: str,
    slot: str,
    current_user: CurrentUser = Depends(require_user),
):
    """Stream a server-resolved convergence comparison PNG strictly inside exp_v4_sandbox."""
    conv_dir = _require_v4_lab_sandbox()
    safe_mid = _safe_id(model_id, "model_id")
    safe_slot = _safe_id(slot, "slot")
    ledger_raw = _read_convergence_json(conv_dir / "DEFECT_LEDGER.json", {}) or {}
    model_obj = (ledger_raw.get("models") or {}).get(safe_mid)
    if not isinstance(model_obj, dict):
        raise HTTPException(status_code=404, detail="Model not found in convergence ledger")

    target_path_str: Optional[str] = None
    if safe_slot == "latest_full":
        target_path_str = model_obj.get("latest_full_png")
    elif safe_slot == "baseline_full":
        target_path_str = model_obj.get("baseline_full_png")
    elif safe_slot == "gt_full":
        target_path_str = model_obj.get("gt_full_png")
    elif safe_slot.startswith("view_latest__"):
        vk = safe_slot.removeprefix("view_latest__").lower()
        for vw in model_obj.get("views") or []:
            if str(vw.get("view_key") or "").lower() == vk:
                target_path_str = vw.get("latest_pair_png")
                break
    elif safe_slot.startswith("view_baseline__"):
        vk = safe_slot.removeprefix("view_baseline__").lower()
        for vw in model_obj.get("views") or []:
            if str(vw.get("view_key") or "").lower() == vk:
                target_path_str = vw.get("baseline_pair_png")
                break

    if not target_path_str:
        raise HTTPException(status_code=404, detail="Convergence image slot not available")

    resolved = Path(str(target_path_str)).resolve()
    if not resolved.is_file() or not _is_inside_sandbox(resolved) or resolved.suffix.lower() != ".png":
        raise HTTPException(status_code=404, detail="Convergence image not accessible")

    return FileResponse(str(resolved), media_type="image/png")


@router.post("/convergence/review")
def post_v5_convergence_user_review(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    """Record Human-in-the-Loop user approval or rejection for a view or defect."""
    conv_dir = _require_v4_lab_sandbox()
    model_id = _safe_id(str(body.get("model_id") or ""), "model_id")
    view_key = str(body.get("view_key") or "__FULL__").strip()
    action = str(body.get("action") or "").strip()
    defect_id = str(body.get("defect_id") or "").strip() or None
    note = str(body.get("note") or "").strip()[:1000]
    if action not in {"approve_defect", "reject_defect", "approve_view", "reject_view"}:
        raise HTTPException(status_code=400, detail="Unsupported review action")

    from tools.v5_convergence_workbench import record_user_review

    reviewer = getattr(current_user, "display_name", None) or getattr(current_user, "email", None) or "engineer"
    try:
        return record_user_review(
            conv_dir,
            model_id=model_id,
            view_key=view_key,
            action=action,
            defect_id=defect_id,
            note=note,
            reviewer=str(reviewer),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/convergence/feedback")
def post_v5_convergence_user_feedback(
    body: Dict[str, Any] = Body(...),
    current_user: CurrentUser = Depends(require_user),
):
    """Add a user-authored personal engineering modification suggestion to DEFECT_LEDGER."""
    conv_dir = _require_v4_lab_sandbox()
    model_id = _safe_id(str(body.get("model_id") or ""), "model_id")
    view_key = str(body.get("view_key") or "front").strip()
    severity = str(body.get("severity") or "P0").strip().upper()
    description = str(body.get("description") or "").strip()[:1200]
    if not description:
        raise HTTPException(status_code=400, detail="Feedback description is required")

    from tools.v5_convergence_workbench import add_user_feedback_defect

    reviewer = getattr(current_user, "display_name", None) or getattr(current_user, "email", None) or "engineer"
    try:
        rec = add_user_feedback_defect(
            conv_dir,
            model_id=model_id,
            view_key=view_key,
            severity=severity,
            description=description,
            reviewer=str(reviewer),
        )
        return {"ok": True, "defect": rec}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
