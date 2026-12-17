"""Phase 5A: Lightweight standalone FastAPI backend for V3 AAG Workbench (Port 8003).

Intentionally excludes queues, worker pools, auth/admin, stress tests, and trash
for fast, isolated testing while exposing all core V3 AAG, 3D Face Picking,
personalized tolerance, and 1:1 mm drawing capabilities.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

V3_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = V3_ROOT.parents[2]
for p in (REPO_ROOT, V3_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from engine.tolerance_engine import FIT_FUNCTIONS, MATERIAL_PROCESSES
from engine.v3_main import V3EngineService


RUNS_DIR = V3_ROOT / "runs" / "workbench"
UPLOADS_DIR = RUNS_DIR / "uploads"
RENDERS_DIR = RUNS_DIR / "renders"
REF_CACHE_DIR = RUNS_DIR / "ref_cache"
COMPANY_SVG_CACHE = REPO_ROOT / "auto_2d_drawing" / "tolerance" / "data" / "svg_cache"
COMPANY_DXF_DIR = Path(r"D:\School\力致\力致_ref\temp_dxf_cache_ref")
INGESTED_DXF_DIR = V3_ROOT / "runs" / "historical_v3" / "ingested_20260625_dxf"
HELDOUT_DXF_DIR = V3_ROOT / "runs" / "historical_v3" / "heldout_ground_truth_dxf"
HELDOUT_MANIFEST_PATH = V3_ROOT / "runs" / "historical_v3" / "heldout_generalization_manifest.json"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
RENDERS_DIR.mkdir(parents=True, exist_ok=True)
REF_CACHE_DIR.mkdir(parents=True, exist_ok=True)

service = V3EngineService(RUNS_DIR)

app = FastAPI(title="STEP-to-2D V3 AAG Workbench API", version="3.0.0-exp")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _builtin_models() -> list[dict[str, str]]:
    candidates = [
        ("shaft_al", "軸心 2AL0W5010H (風扇主力)", REPO_ROOT / "auto_2d_drawing/output/1AL0W5000H-R03_batch/_parts/2AL0W5010H-R01_1.stp"),
        ("shaft_ac", "軸心 2AC085010H (風扇主力)", REPO_ROOT / "auto_2d_drawing/output/BLADE_ASSY-1AC085000H-R01_37f6697b_batch/_parts/SHAFT-2AC085010H_1.stp"),
        ("casing_ac", "馬達外殼 2AC084010H (風扇主力)", REPO_ROOT / "auto_2d_drawing/output/BLADE_ASSY-1AC085000H-R01_37f6697b_batch/_parts/MOTOR_CASING-2AC084010H_1.stp"),
        ("blade_al", "扇葉單件 AL0W_BLADE_H (純塑膠葉輪)", REPO_ROOT / "auto_2d_drawing/output/1AL0W5000H-R03_batch/_parts/AL0W_BLADE_H-R01_1.stp"),
        ("blade_al_assy", "葉片組合 1AL0W5000H-R03 (含軸心鐵殼)", REPO_ROOT / "models/1AL0W5000H-R03.stp"),
        ("housing_ac08", "底座組合 1AC086000H-R03 (散熱外框)", REPO_ROOT / "models/Housing_Assy-1AC086000H_R03.stp"),
        ("housing_al0w", "底座組合 1AL0W6000H-R00 (散熱外框)", REPO_ROOT / "models/1AL0W6000H-R00.stp"),
        ("dish_fs0d", "沖壓底盤 DISH-2FS0D3010H (板金件)", REPO_ROOT / "models/DISH-2FS0D3010H_A01.stp"),
        ("cover_fs1d", "上蓋總成 COVER_ASSY_1FS1D8000H", REPO_ROOT / "models/COVER_ASSY_1FS1D8000H-R00.stp"),
    ]
    items: list[dict[str, Any]] = []
    for mid, label, path in candidates:
        if path.is_file():
            items.append({"model_id": mid, "name": label, "filename": path.name, "path": str(path), "source": "builtin", "is_heldout": False})
    # Append stratified unseen held-out generalization models (strictly excluded from historical DB!)
    if HELDOUT_MANIFEST_PATH.is_file():
        try:
            manifest = json.loads(HELDOUT_MANIFEST_PATH.read_text(encoding="utf-8"))
            for hm in manifest.get("heldout_models") or []:
                sp = Path(str(hm.get("step_path") or ""))
                if sp.is_file():
                    items.append({
                        "model_id": str(hm["model_id"]),
                        "name": str(hm["name"]),
                        "filename": sp.name,
                        "path": str(sp),
                        "source": "heldout",
                        "is_heldout": True,
                        "category": str(hm.get("category") or ""),
                        "part_code": str(hm.get("part_code") or ""),
                        "ground_truth_drawing_file": str(hm.get("ground_truth_drawing_file") or ""),
                        "ground_truth_dxf": str(hm.get("ground_truth_dxf") or ""),
                        "default_material_process": str(hm.get("material_process") or "UNSPECIFIED"),
                    })
        except Exception:
            pass
    for up in sorted(UPLOADS_DIR.glob("*.st*p"), key=lambda p: -p.stat().st_mtime):
        mid = "up_" + hashlib.sha1(up.name.encode("utf-8")).hexdigest()[:10]
        items.append({"model_id": mid, "name": up.stem, "filename": up.name, "path": str(up), "source": "uploaded", "is_heldout": False})
    return items


def _resolve_model(model_id: str) -> dict[str, str]:
    for item in _builtin_models():
        if item["model_id"] == model_id:
            return item
    raise HTTPException(status_code=404, detail=f"Model not found: {model_id}")


class MeasureFacesRequest(BaseModel):
    face_ids: list[str]


class RecommendRequest(BaseModel):
    profile_id: str = "default_engineer"
    customer_id: str | None = None
    material_process: str = "UNSPECIFIED"
    fit_functions: dict[str, str] = {}
    extra_intents: list[dict[str, Any]] = []
    include_company_cases: bool = True
    company_source: str = "auto"


class ApplyCompanyDrawingRequest(BaseModel):
    drawing_ref: str
    profile_id: str = "default_engineer"
    customer_id: str | None = None


class RenderRequest(BaseModel):
    part_name: str | None = None
    profile_id: str = "default_engineer"
    customer_id: str | None = None
    material_process: str = "UNSPECIFIED"
    drawing_notes: list[str] = []
    include_section: bool = False
    simplified_views: bool = False
    archive_to_personal: bool = True
    selections: list[dict[str, Any]]


class ProfileUpdateRequest(BaseModel):
    profile_id: str = "default_engineer"
    display_name: str | None = None
    tolerance_display_format: str | None = None
    default_material_process: str | None = None
    default_customer_id: str | None = None


class CreateCustomerRequest(BaseModel):
    profile_id: str = "default_engineer"
    name: str
    notes: str = ""


class PromoteClueRequest(BaseModel):
    profile_id: str = "default_engineer"
    customer_id: str | None = None
    part_name: str
    part_family: str
    material_process: str = "UNSPECIFIED"
    fit_function: str = "AUTO"
    measurement_role: str
    dim_type: str
    nominal_value: float
    tolerance_config: dict[str, Any]
    source_drawing: str = ""


@app.get("/api/v3/health")
def health():
    return {
        "status": "ok",
        "engine": "DRAWING_V3_AAG",
        "material_options": MATERIAL_PROCESSES,
        "fit_options": FIT_FUNCTIONS,
    }


@app.get("/api/v3/models")
def list_models():
    models = _builtin_models()
    return {"models": [{k: v for k, v in m.items() if k not in ("path", "ground_truth_dxf")} for m in models]}


@app.post("/api/v3/upload")
async def upload_step(file: UploadFile = File(...)):
    name = Path(file.filename or "uploaded.stp").name
    if not name.lower().endswith((".stp", ".step")):
        raise HTTPException(status_code=400, detail="僅支援 .stp / .step 檔案")
    target = UPLOADS_DIR / name
    with target.open("wb") as out:
        shutil.copyfileobj(file.file, out)
    # Evict stale cached shape/AAG if user overwrote an uploaded file with the same filename
    service._shape_cache.pop(str(target.resolve()), None)
    mid = "up_" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:10]
    return {"model_id": mid, "name": target.stem, "filename": name, "source": "uploaded"}


@app.get("/api/v3/models/{model_id}/analyse")
def analyse_model(model_id: str, profile_id: str = "default_engineer", customer_id: str | None = None):
    item = _resolve_model(model_id)
    try:
        report = service.load_and_analyse(Path(item["path"]), profile_id=profile_id, customer_id=customer_id or None)
        return {"model_id": model_id, "model_name": item["name"], **report}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/v3/models/{model_id}/mesh")
def get_model_mesh(model_id: str):
    item = _resolve_model(model_id)
    try:
        return service.get_face_mesh(Path(item["path"]))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/v3/models/{model_id}/measure-faces")
def measure_model_faces(model_id: str, req: MeasureFacesRequest):
    item = _resolve_model(model_id)
    try:
        intents = service.measure_picked_faces(Path(item["path"]), req.face_ids)
        return {"intents": intents}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/v3/models/{model_id}/recommend-tolerances")
def recommend_model_tolerances(model_id: str, req: RecommendRequest):
    item = _resolve_model(model_id)
    try:
        return service.recommend_tolerances(
            Path(item["path"]),
            extra_intents=req.extra_intents,
            profile_id=req.profile_id,
            customer_id=req.customer_id,
            material_process=req.material_process,
            fit_functions=req.fit_functions,
            include_company_cases=req.include_company_cases,
            company_source=req.company_source,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/v3/models/{model_id}/apply-company-drawing")
def apply_company_drawing(model_id: str, req: ApplyCompanyDrawingRequest):
    """Safely map a Forcecon official historical drawing's features & tolerances onto this 3D model."""
    item = _resolve_model(model_id)
    try:
        return service.map_company_drawing_rules(
            Path(item["path"]),
            req.drawing_ref,
            profile_id=req.profile_id,
            customer_id=req.customer_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/v3/historical-db/stats")
def get_historical_db_stats():
    """Return live stats of the isolated V3 Intelligent Historical SQLite corpus."""
    return service.tolerance.get_historical_db_stats()


@app.post("/api/v3/models/{model_id}/render")
def render_model(model_id: str, req: RenderRequest):
    item = _resolve_model(model_id)
    render_id = f"{model_id}_{uuid.uuid4().hex[:8]}"
    out_dir = RENDERS_DIR / render_id
    try:
        result = service.render_and_optionally_archive(
            Path(item["path"]),
            req.selections,
            out_dir,
            part_name=req.part_name or Path(item["filename"]).stem,
            profile_id=req.profile_id,
            customer_id=req.customer_id,
            material_process=req.material_process,
            drawing_notes=req.drawing_notes,
            include_section=req.include_section,
            simplified_views=req.simplified_views,
            archive_to_personal=req.archive_to_personal,
        )
        return {
            **result,
            "render_id": render_id,
            "urls": {
                "dxf": f"/api/v3/files/{render_id}/v3_multiview.dxf",
                "pdf": f"/api/v3/files/{render_id}/v3_multiview.pdf",
                "png": f"/api/v3/files/{render_id}/v3_multiview.png",
            },
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/v3/files/{render_id}/{filename}")
def download_render_file(render_id: str, filename: str):
    safe_name = Path(filename).name
    target = (RENDERS_DIR / render_id / safe_name).resolve()
    if not str(target).startswith(str(RENDERS_DIR.resolve())) or not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    # Open PDF/PNG/SVG inline in browser tabs; force download attachment only for CAD DXF files
    if safe_name.lower().endswith(".pdf"):
        return FileResponse(str(target), media_type="application/pdf")
    if safe_name.lower().endswith(".png"):
        return FileResponse(str(target), media_type="image/png")
    if safe_name.lower().endswith(".svg"):
        return FileResponse(str(target), media_type="image/svg+xml")
    return FileResponse(str(target), filename=safe_name)


def _find_historical_drawing_file(drawing_ref: str) -> tuple[Path | None, str]:
    """Locate a company historical reference SVG or DXF by model/drawing name or case_id."""
    raw = str(drawing_ref or "").strip()
    if not raw:
        return None, ""

    # If a company case_id was passed, resolve its exact drawing_file / dxf_path from FeatureCaseBase
    direct_dxf_path: Path | None = None
    for cc in service.tolerance._get_company_cases():
        if getattr(cc, "case_id", "") == raw:
            smeta = getattr(cc, "source_metadata", {}) or {}
            dp = smeta.get("dxf_path")
            if dp and Path(dp).is_file():
                direct_dxf_path = Path(dp)
            df = smeta.get("drawing_file") or getattr(cc, "evidence_source", "")
            if df:
                raw = str(df)
            break

    clean = Path(raw).stem
    candidates = [clean]
    # Also strip trailing OCC part-export suffix like "_1" (e.g. 2AL0W5010H-R01_1 -> 2AL0W5010H-R01)
    no_idx = re.sub(r"_\d+$", "", clean)
    if no_idx != clean:
        candidates.append(no_idx)
    if clean.upper().startswith("HIST") and "_" in clean:
        parts = clean.split("_")
        if len(parts) >= 2:
            candidates.insert(0, parts[1])
    # Extract embedded Forcecon part number like 2AC084010H or 2AC085010H from MOTOR_CASING-2AC084010H_1
    m_fc = re.search(r"([0-9][A-Z0-9]{6,11})", no_idx.upper())
    if m_fc and m_fc.group(1) not in candidates:
        candidates.append(m_fc.group(1))
    if "-" in no_idx:
        candidates.append(no_idx.rsplit("-", 1)[0])

    # 1. Check existing SVG cache first (instant)
    if COMPANY_SVG_CACHE.is_dir():
        for name in candidates:
            exact = COMPANY_SVG_CACHE / f"{name}.svg"
            if exact.is_file():
                return exact, "image/svg+xml"
            for hit in COMPANY_SVG_CACHE.glob(f"*{name}*.svg"):
                return hit, "image/svg+xml"

    # 2. Check direct dxf_path or Forcecon historical DXF folders (base 1,744 + newly ingested 20260625)
    dxf_hit = direct_dxf_path
    if dxf_hit is None:
        for dxf_dir in (INGESTED_DXF_DIR, COMPANY_DXF_DIR):
            if not dxf_dir.is_dir():
                continue
            for name in candidates:
                exact = dxf_dir / f"{name}.dxf"
                if exact.is_file():
                    dxf_hit = exact
                    break
                matches = list(dxf_dir.glob(f"*{name}*.dxf"))
                if matches:
                    dxf_hit = matches[0]
                    break
            if dxf_hit is not None:
                break
    if dxf_hit is not None and dxf_hit.is_file():
        return _render_dxf_to_cached_preview(dxf_hit)

    return None, ""


def _render_dxf_to_cached_preview(dxf_hit: Path) -> tuple[Path | None, str]:
    cached_svg = REF_CACHE_DIR / f"{dxf_hit.stem}.svg"
    if not cached_svg.is_file():
        try:
            import ezdxf
            from ezdxf.addons.drawing import Frontend, RenderContext
            from ezdxf.addons.drawing.config import BackgroundPolicy, Configuration
            from ezdxf.addons.drawing.layout import Margins, Page, Units
            from ezdxf.addons.drawing.svg import SVGBackend

            doc = ezdxf.readfile(str(dxf_hit))
            ctx = RenderContext(doc)
            backend = SVGBackend()
            cfg = Configuration(background_policy=BackgroundPolicy.CUSTOM, custom_bg_color="#121820")
            Frontend(ctx, backend, config=cfg).draw_layout(doc.modelspace())
            svg_str = backend.get_string(Page(0, 0, Units.mm, Margins.all(2)))
            cached_svg.write_text(svg_str, encoding="utf-8")
        except Exception:
            pass
    if cached_svg.is_file():
        return cached_svg, "image/svg+xml"
    cached_png = REF_CACHE_DIR / f"{dxf_hit.stem}.png"
    if not cached_png.is_file():
        import ezdxf
        from auto_2d_drawing.pdf_exporter import export_png
        doc = ezdxf.readfile(str(dxf_hit))
        export_png(doc, doc.modelspace(), str(cached_png), dark_bg=True)
    if cached_png.is_file():
        return cached_png, "image/png"
    return None, ""


def _find_latest_personal_render_png(drawing_ref: str) -> Path | None:
    """Locate the latest archived V3 rendered PNG for a personal drawing snapshot / part_name."""
    clean = Path(str(drawing_ref or "").strip()).stem.lower()
    if not clean or not RENDERS_DIR.is_dir():
        return None
    # Map part filename stem -> model_id prefix (e.g. AL0W_BLADE_H-R01_1 -> blade_al)
    matched_prefixes = [clean]
    for m in _builtin_models():
        fn_stem = Path(m["filename"]).stem.lower()
        mid = m["model_id"].lower()
        if clean == fn_stem or clean == mid or fn_stem.startswith(clean):
            if mid not in matched_prefixes:
                matched_prefixes.insert(0, mid)

    # Also check any archived personal cases with render_id for this part_name
    try:
        for pc in service.store.list_personal_cases():
            if Path(str(pc.get("part_name") or "")).stem.lower() == clean and pc.get("render_id"):
                p = RENDERS_DIR / Path(str(pc["render_id"])).name / "v3_multiview.png"
                if p.is_file():
                    return p
    except Exception:
        pass

    # Fallback: latest rendered folder matching {model_id}_*
    for pref in matched_prefixes:
        hits = sorted(
            (d / "v3_multiview.png" for d in RENDERS_DIR.glob(f"{pref}_*") if (d / "v3_multiview.png").is_file()),
            key=lambda p: -p.stat().st_mtime,
        )
        if hits:
            return hits[0]
    return None


@app.get("/api/v3/reference-drawing/{drawing_ref}")
def get_reference_drawing(drawing_ref: str, render_id: str | None = None, source: str = "auto"):
    """Serve either a personal archived V3 render PNG or a company historical reference drawing.

    `source` can be:
    - 'auto' (default): render_id PNG -> company historical SVG/DXF -> personal archived PNG fallback
    - 'personal': render_id PNG -> latest personal archived PNG -> company fallback
    - 'company': strictly company historical Forcecon SVG/DXF
    """
    src = (source or "auto").lower()

    if src in ("auto", "personal") and render_id:
        safe_rid = Path(render_id).name
        personal_png = (RENDERS_DIR / safe_rid / "v3_multiview.png").resolve()
        if str(personal_png).startswith(str(RENDERS_DIR.resolve())) and personal_png.is_file():
            return FileResponse(str(personal_png), media_type="image/png")

    if src == "personal":
        personal_fallback = _find_latest_personal_render_png(drawing_ref)
        if personal_fallback is not None and personal_fallback.is_file():
            return FileResponse(str(personal_fallback), media_type="image/png")

    found, media_type = _find_historical_drawing_file(drawing_ref)
    if found is not None and found.is_file():
        return FileResponse(str(found), media_type=media_type)

    if src != "company":
        personal_fallback = _find_latest_personal_render_png(drawing_ref)
        if personal_fallback is not None and personal_fallback.is_file():
            return FileResponse(str(personal_fallback), media_type="image/png")

    raise HTTPException(status_code=404, detail=f"找不到對應的歷史參考圖面：{drawing_ref}")


@app.get("/api/v3/heldout-ground-truth/{model_id}")
def get_heldout_ground_truth(model_id: str):
    """Serve the hidden Forcecon original drawing for an unseen held-out test model (visual Before/After only)."""
    model = _resolve_model(model_id)
    gt_dxf_str = str(model.get("ground_truth_dxf") or "")
    if not gt_dxf_str:
        raise HTTPException(status_code=404, detail="此模型非盲測保留模型，無隱藏本尊原圖")
    gt_dxf = Path(gt_dxf_str)
    if not gt_dxf.is_file():
        raise HTTPException(status_code=404, detail=f"盲測原圖檔案不存在：{gt_dxf.name}")
    found, media_type = _render_dxf_to_cached_preview(gt_dxf)
    if found is not None and found.is_file():
        return FileResponse(str(found), media_type=media_type)
    raise HTTPException(status_code=500, detail="盲測原圖轉檔預覽失敗")


@app.get("/api/v3/profile")
def get_profile(profile_id: str = "default_engineer"):
    return service.store.get_profile(profile_id)


@app.put("/api/v3/profile")
def update_profile(req: ProfileUpdateRequest):
    return service.store.update_profile(
        profile_id=req.profile_id,
        display_name=req.display_name,
        tolerance_display_format=req.tolerance_display_format,
        default_material_process=req.default_material_process,
        default_customer_id=req.default_customer_id,
    )


@app.get("/api/v3/customers")
def list_customers(profile_id: str = "default_engineer"):
    return {"customers": service.store.list_customers(profile_id)}


@app.post("/api/v3/customers")
def create_customer(req: CreateCustomerRequest):
    try:
        return service.store.create_customer(req.name, profile_id=req.profile_id, notes=req.notes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/v3/personal-cases")
def list_personal_cases(profile_id: str = "default_engineer", customer_id: str | None = None):
    return {"cases": service.store.list_personal_cases(profile_id=profile_id, customer_id=customer_id)}


@app.delete("/api/v3/personal-cases/{case_id}")
def delete_personal_case(case_id: str, profile_id: str = "default_engineer"):
    ok = service.store.delete_personal_case(case_id, profile_id=profile_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Case not found")
    return {"deleted": True, "case_id": case_id}


@app.post("/api/v3/promote-clue")
def promote_historical_clue(req: PromoteClueRequest):
    """Promote an unverified historical company clue (after engineer visual check) to a personal/customer GOLD case."""
    case = service.store.archive_personal_case(
        profile_id=req.profile_id,
        customer_id=req.customer_id,
        part_name=req.part_name,
        part_family=req.part_family,
        material_process=req.material_process,
        fit_function=req.fit_function,
        measurement_role=req.measurement_role,
        dim_type=req.dim_type,
        nominal_value=req.nominal_value,
        tolerance_config=req.tolerance_config,
        source_drawing=req.source_drawing or req.part_name,
    )
    return {"promoted": True, "case": case}


@app.get("/api/v3/demonstration-rules")
def list_demonstration_rules(profile_id: str = "default_engineer", customer_id: str | None = None):
    return {"rules": service.store.list_demonstration_rules(profile_id=profile_id, customer_id=customer_id or None)}


@app.delete("/api/v3/demonstration-rules/{rule_id}")
def delete_demonstration_rule(rule_id: str, profile_id: str = "default_engineer"):
    ok = service.store.delete_demonstration_rule(rule_id, profile_id=profile_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Rule not found")
    return {"deleted": True, "rule_id": rule_id}


# Serve built V3 UI if present so http://127.0.0.1:8003/ works as a single-command app
UI_DIST = V3_ROOT / "workbench_ui" / "dist"
if UI_DIST.is_dir():
    app.mount("/", StaticFiles(directory=str(UI_DIST), html=True), name="v3_ui")
