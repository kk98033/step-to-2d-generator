"""Run one CAD annotation operation in an isolated operating-system process.

This is a validation worker, not a production queue.  It deliberately imports
the CAD stack only inside the child process so a native-library crash cannot
terminate the web API process.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import time
import traceback
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
EXPERIMENTAL_MAIN = (
    REPO_ROOT
    / "experimental_lab"
    / "tolerance_extraction_audit"
    / "DRAWING_CURRENT_FINAL"
    / "experimental_main.py"
)
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def _project(step_path: Path):
    from auto_2d_drawing.step_reader import load_step
    from auto_2d_drawing.view_projector import ViewProjector

    shape = load_step(str(step_path))
    if shape is None or shape.IsNull():
        raise RuntimeError(
            f"STEP 無可轉換幾何（OpenCASCADE TransferRoots=0）：{step_path.name}。"
            "請改選原始模型或重新產生此拆件檔。"
        )
    views = ViewProjector().project_all_views(
        shape,
        view_names=["front", "top", "right", "left"],
    )
    return shape, views


def _load_shape(step_path: Path):
    from auto_2d_drawing.step_reader import load_step

    shape = load_step(str(step_path))
    if shape is None or shape.IsNull():
        raise RuntimeError(
            f"STEP 無可轉換幾何（OpenCASCADE TransferRoots=0）：{step_path.name}。"
            "請改選原始模型或重新產生此拆件檔。"
        )
    return shape


def _load_experimental_main_module():
    """Load the versioned experimental entrypoint only inside this worker."""
    if not EXPERIMENTAL_MAIN.is_file():
        raise FileNotFoundError(f"Experimental drawing entrypoint not found: {EXPERIMENTAL_MAIN}")
    spec = importlib.util.spec_from_file_location(
        "drawing_current_final_experimental_main",
        EXPERIMENTAL_MAIN,
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load experimental drawing entrypoint: {EXPERIMENTAL_MAIN}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_experimental_shadow_analysis(
    job: dict[str, Any],
    step_path: Path,
    started: float,
) -> dict[str, Any]:
    """Run analysis-only Experimental Main and persist its versioned report."""
    output_dir = Path(job["output_dir"]).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "drawing_engine_report.json"
    module = _load_experimental_main_module()
    report = module.analyse_step(step_path)
    if report.get("mode") != "ANALYSIS_ONLY":
        raise RuntimeError("Experimental shadow analysis unexpectedly requested drawing output")
    if not str(report.get("method") or "").startswith("DRAWING_EXPERIMENTAL_MAIN_"):
        raise RuntimeError("Experimental shadow analysis returned an unknown method")
    _write_json(report_path, report)
    return {
        "status": "ok",
        "action": "experimental_shadow_analysis",
        "pid": os.getpid(),
        "elapsed_seconds": time.perf_counter() - started,
        "report_path": str(report_path),
        "method": report["method"],
        "schema_version": report.get("schema_version"),
        "active_detectors": report.get("active_detectors") or [],
        "unified_intent_count": int(
            (report.get("dimension_intents") or {}).get("unified_intent_count") or 0
        ),
        "full_drawing_render_ready": bool(report.get("full_drawing_render_ready")),
    }


def _run_experimental_candidates(
    step_path: Path,
    started: float,
) -> dict[str, Any]:
    """Adapt analysis-only results for the smart-annotation candidate UI."""
    from auto_2d_drawing.smart_extractors.experimental_candidate_adapter import (
        ENGINE_ID,
        CANDIDATE_SCHEMA_VERSION,
        build_experimental_candidate_rules,
        candidate_summary,
    )
    from auto_2d_drawing.smart_extractors.experimental_feature_bridge import (
        bridge_experimental_candidate_rules,
    )

    module = _load_experimental_main_module()
    report = module.analyse_step(step_path)
    rules = build_experimental_candidate_rules(report)
    rules, feature_bridge = bridge_experimental_candidate_rules(
        _load_shape(step_path),
        rules,
        part_hint=str(step_path.stem),
    )
    summary = candidate_summary(rules)
    summary["feature_bridge"] = feature_bridge
    return {
        "status": "ok",
        "action": "experimental_candidates",
        "pid": os.getpid(),
        "elapsed_seconds": time.perf_counter() - started,
        "candidate_engine": ENGINE_ID,
        "candidate_schema_version": CANDIDATE_SCHEMA_VERSION,
        "analysis_method": report.get("method"),
        "rules": rules,
        "rule_count": len(rules),
        "summary": summary,
        "feature_bridge": feature_bridge,
    }


def _run_experimental_render(
    job: dict[str, Any],
    step_path: Path,
    started: float,
) -> dict[str, Any]:
    """Render engineer-selected Experimental Main candidates as separate views."""
    from auto_2d_drawing.smart_extractors.experimental_candidate_adapter import (
        ENGINE_ID,
        build_experimental_candidate_rules,
        build_experimental_selection_config,
    )

    module = _load_experimental_main_module()
    analysis = module.analyse_step(step_path)
    authoritative_rules = build_experimental_candidate_rules(analysis)
    selection_config = build_experimental_selection_config(
        authoritative_rules,
        list(job.get("feature_records") or []),
        part_hint=str(job.get("part_id") or step_path.stem),
        include_half_section=bool(job.get("include_half_section")),
    )
    selection_summary = selection_config["selection_summary"]
    if selection_summary["rejected"]:
        raise ValueError(
            "Experimental selection validation failed: "
            + json.dumps(selection_summary["rejected"], ensure_ascii=False)
        )

    output_dir = Path(job["output_dir"]).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    drawing_report = module.render_minimal_multiview_drawing(
        step_path,
        selection_config["selections"],
        output_dir,
        part_hint=selection_config["part_hint"],
        include_half_section=selection_config["include_half_section"],
        relational_selections=selection_config["relational_selections"],
        pattern_angle_selections=selection_config["pattern_angle_selections"],
        radial_band_angle_selections=selection_config["radial_band_angle_selections"],
        annular_selections=selection_config["annular_selections"],
        rectangular_hole_selections=selection_config["rectangular_hole_selections"],
        shaft_dimension_selections=selection_config["shaft_dimension_selections"],
        thickness_selections=selection_config["thickness_selections"],
    )
    render_status = "completed" if drawing_report.get("success") else "error"
    render_warnings: dict[str, Any] = {}
    if not drawing_report.get("success"):
        drawings_for_audit = list(drawing_report.get("orthographic_drawings") or [])
        if drawing_report.get("combined_multiview_drawing"):
            drawings_for_audit.append(drawing_report["combined_multiview_drawing"])
        if drawing_report.get("half_section_drawing"):
            drawings_for_audit.append(drawing_report["half_section_drawing"])
        partial_allowed = bool(
            int(drawing_report.get("configured_selection_count") or 0) > 0
            and bool((drawing_report.get("radial_band_angle_placement") or {}).get("collision_avoidance_passed", True))
            and all(int(item.get("audit_error_count") or 0) == 0 for item in drawings_for_audit)
            and all(bool(item.get("full_span_diameter_contract_passed", True)) for item in drawings_for_audit)
        )
        render_status = "partial_success" if partial_allowed else "error"
        render_warnings = {
            "rejected_feature_selections": drawing_report.get("rejected_feature_selections") or [],
            "rejected_radial_band_angle_selections": drawing_report.get("rejected_radial_band_angle_selections") or [],
            "rejected_annular_selections": drawing_report.get("rejected_annular_selections") or [],
            "rejected_specialized_selections": drawing_report.get("rejected_specialized_selections") or [],
        }
        diagnostic_dir = Path(str(job.get("diagnostic_dir") or output_dir)).resolve()
        failure_audit_path = diagnostic_dir / "experimental_renderer_failure_audit.json"
        _write_json(
            failure_audit_path,
            {
                "schema_version": 1,
                "status": render_status,
                "stage": "experimental_renderer_audit",
                "operation_id": job.get("operation_id"),
                "step_path": str(step_path),
                "part_id": str(job.get("part_id") or step_path.stem),
                "include_half_section": selection_config["include_half_section"],
                "selection_summary": selection_summary,
                "submitted_feature_records": list(job.get("feature_records") or []),
                "selection_config": selection_config,
                "drawing_report": drawing_report,
            },
        )
        if not partial_allowed:
            raise RuntimeError(
                "Experimental renderer audit failed: "
                + json.dumps({
                    **render_warnings,
                    "radial_band_angle_placement": drawing_report.get("radial_band_angle_placement"),
                }, ensure_ascii=False)
            )

    drawings = list(drawing_report.get("orthographic_drawings") or [])
    primary_view = "multiview"
    primary = drawing_report.get("combined_multiview_drawing")
    if primary is None:
        raise RuntimeError("Experimental renderer returned no combined multiview drawing")
    files = dict(primary.get("files") or {})
    for name in ("dxf", "pdf", "png"):
        path = Path(str(files.get(name) or ""))
        if not path.is_file() or path.stat().st_size <= 0:
            raise RuntimeError(f"Experimental render missing {name} combined output")

    return {
        "status": "ok",
        "action": "experimental_render",
        "pid": os.getpid(),
        "elapsed_seconds": time.perf_counter() - started,
        "candidate_engine": ENGINE_ID,
        "analysis_method": analysis.get("method"),
        "selection_summary": selection_summary,
        "drawing_report": drawing_report,
        "render_status": render_status,
        "render_warnings": render_warnings,
        "primary_view": primary_view,
        "primary_files": files,
        "multiview_drawings": drawings,
        "combined_multiview_drawing": primary,
        "half_section_drawing": drawing_report.get("half_section_drawing"),
        "report_path": str((output_dir / "minimal_multiview_report.json").resolve()),
    }


def _current_process_peak_rss_bytes() -> int:
    """Measure peak resident/working-set memory of this isolated CAD worker subprocess."""
    try:
        if os.name != "nt":
            import resource

            ru = resource.getrusage(resource.RUSAGE_SELF)
            # On Linux ru_maxrss is in KiB; on macOS it is bytes
            return int(ru.ru_maxrss * 1024) if sys.platform.startswith("linux") else int(ru.ru_maxrss)
        import ctypes

        class _PMC(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_uint32), ("PageFaultCount", ctypes.c_uint32),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        pmc = _PMC()
        pmc.cb = ctypes.sizeof(_PMC)
        hproc = ctypes.windll.kernel32.GetCurrentProcess()
        if ctypes.windll.psapi.GetProcessMemoryInfo(hproc, ctypes.byref(pmc), pmc.cb):
            return int(pmc.PeakWorkingSetSize)
    except Exception:
        pass
    return 0


def _get_v3_stress_service(work_dir: Path):
    """Create an isolated V3EngineService for stress testing (never writes to live engineer DB)."""
    from drawing_v3_aag import DEFAULT_V3_HIST_DB, V3EngineService

    work_dir.mkdir(parents=True, exist_ok=True)
    hist_candidates = [
        Path(p) for p in (
            os.environ.get("CAD_V4_HISTORICAL_DB", "").strip(),
            os.environ.get("CAD_V3_HISTORICAL_DB", "").strip(),
        ) if p
    ] + [
        DEFAULT_V3_HIST_DB,
        REPO_ROOT / "web_app" / "backend" / "data" / "v3_historical" / "v5_historical_tolerances.db",
        REPO_ROOT / "web_app" / "backend" / "data" / "v3_historical_tolerances.db",
    ]
    hist_db = next((p for p in hist_candidates if p.is_file()), None)
    personal_db = work_dir / "_stress_personal_isolated.db"
    return V3EngineService(
        runs_dir=work_dir,
        personal_db_path=personal_db,
        historical_db_path=hist_db,
    )


def _run_v3_aag_candidates(job: dict[str, Any], step_path: Path, started: float) -> dict[str, Any]:
    output_dir = Path(job.get("output_dir") or step_path.parent).resolve()
    svc = _get_v3_stress_service(output_dir)
    analysis = svc.load_and_analyse(step_path, profile_id="__stress_probe__")
    intents = list(analysis.get("intents") or [])
    if not intents:
        raise RuntimeError(f"V3 AAG analysis returned no dimension intents for {step_path.name}")
    rec_payload = svc.recommend_tolerances(step_path, profile_id="__stress_probe__")
    rec_map = rec_payload.get("recommendations") or {}

    preferred = [
        it for it in intents
        if it.get("default_selected") or (it.get("selection_reason") or {}).get("auto_selected")
    ]
    chosen = (preferred or intents)[:12]
    selections: list[dict[str, Any]] = []
    for it in chosen:
        iid = str(it["intent_id"])
        rec = rec_map.get(iid) or {}
        selections.append({
            "intent_id": iid,
            "rule_id": iid,
            "view": it.get("preferred_view"),
            "side": it.get("default_side"),
            "fit_function": "AUTO",
            "tolerance_config": rec.get("tolerance_config"),
            "enabled": True,
        })
    return {
        "status": "ok",
        "action": "v3_aag_candidates",
        "pid": os.getpid(),
        "elapsed_seconds": time.perf_counter() - started,
        "candidate_engine": "v3_aag",
        "part_family": (analysis.get("classification") or {}).get("part_family"),
        "rules": selections,
        "rule_count": len(selections),
    }


def _run_v3_aag_analysis(job: dict[str, Any], step_path: Path, started: float) -> dict[str, Any]:
    output_dir = Path(job["output_dir"]).resolve()
    svc = _get_v3_stress_service(output_dir)
    analysis = svc.load_and_analyse(step_path, profile_id="__stress_probe__")
    mesh = svc.get_face_mesh(step_path)
    rec = svc.recommend_tolerances(step_path, profile_id="__stress_probe__")
    intents = analysis.get("intents") or []
    if not intents or int(mesh.get("triangle_count") or 0) <= 0:
        raise RuntimeError(f"V3 AAG analysis produced empty geometry/intents for {step_path.name}")
    return {
        "status": "ok",
        "action": "v3_aag_analysis",
        "pid": os.getpid(),
        "elapsed_seconds": time.perf_counter() - started,
        "candidate_engine": "v3_aag",
        "intent_count": len(intents),
        "triangle_count": int(mesh.get("triangle_count") or 0),
        "recommended_count": len(rec.get("recommendations") or {}),
        "peak_rss_bytes": _current_process_peak_rss_bytes(),
    }


def _run_v3_aag_render(job: dict[str, Any], step_path: Path, started: float) -> dict[str, Any]:
    output_dir = Path(job["output_dir"]).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    svc = _get_v3_stress_service(output_dir)
    selections = list(job.get("selections") or job.get("feature_records") or [])
    if not selections:
        prep = _run_v3_aag_candidates({"output_dir": str(output_dir)}, step_path, started)
        selections = list(prep.get("rules") or [])
    render_res = svc.render_and_optionally_archive(
        step_path,
        selections,
        output_dir,
        part_name=str(job.get("part_id") or step_path.stem),
        profile_id="__stress_probe__",
        archive_to_personal=False,
    )
    paths = {
        "dxf": output_dir / "v3_multiview.dxf",
        "dxf_modelspace": output_dir / "v3_multiview_modelspace.dxf",
        "svg": output_dir / "v3_multiview.svg",
        "pdf": output_dir / "v3_multiview.pdf",
        "png": output_dir / "v3_multiview.png",
    }
    files = {
        name: {
            "path": str(path),
            "exists": path.is_file(),
            "bytes": path.stat().st_size if path.is_file() else 0,
        }
        for name, path in paths.items()
    }
    required_missing = [
        name for name in ("dxf", "svg", "pdf", "png")
        if not files[name]["exists"] or files[name]["bytes"] <= 0
    ]
    aud_errors = int(((render_res.get("audit") or {}).get("dxf_audit_errors")) or 0)
    if required_missing or aud_errors > 0:
        raise RuntimeError(
            f"V3 AAG render invalid (missing={required_missing}, dxf_audit_errors={aud_errors})"
        )
    return {
        "status": "ok",
        "action": "v3_aag_render",
        "pid": os.getpid(),
        "elapsed_seconds": time.perf_counter() - started,
        "candidate_engine": "v3_aag",
        "files": files,
        "paper_scale": render_res.get("paper_scale"),
        "audit": render_res.get("audit"),
        "peak_rss_bytes": _current_process_peak_rss_bytes(),
    }


def run_job(job: dict[str, Any]) -> dict[str, Any]:
    started = time.perf_counter()
    step_path = Path(job["step_path"]).resolve()
    if not step_path.is_file():
        raise FileNotFoundError(f"STEP file not found: {step_path}")

    action = job.get("action", "render")
    if action == "native_case_payloads":
        import hashlib
        from auto_2d_drawing.tolerance.native_case_contract import build_native_cases
        digest = hashlib.sha256()
        with step_path.open('rb') as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b''): digest.update(chunk)
        if digest.hexdigest() != job['source_sha256']:
            raise ValueError('來源 STEP 已變更，請重新產圖後加入案例庫')
        report = _load_experimental_main_module().analyse_step(step_path)
        payloads = build_native_cases(report, job['records'], owner_id=job['owner_id'],
            source_sha256=job['source_sha256'], artifact_id=job['artifact_id'],
            model_id=job['model_id'], part_id=job['part_id'], operation_id=job.get('operation_id'))
        return {'status': 'ok', 'cases': payloads, 'pid': os.getpid()}
    if action == "experimental_tolerance":
        from auto_2d_drawing.tolerance.case_base import FeatureCaseBase
        from auto_2d_drawing.tolerance.native_case_contract import merge_compatible_cases
        from experimental_lab.tolerance_extraction_audit.TOLERANCE_V1_EXPERIMENT.engine import recommend_step
        company = FeatureCaseBase().cases if job.get('case_source', 'COMPANY') in {'COMPANY', 'BOTH'} else []
        scoped = merge_compatible_cases(company, job.get('extra_cases') or []) if 'case_source' in job else None
        result = recommend_step(
            step_path, part_type=str(job.get("part_type") or "GENERAL"),
            case_base=scoped,
            product_family=job.get("product_family"),
            allowed_case_ids=set(job["allowed_case_ids"]) if job.get("allowed_case_ids") is not None else None,
            requested_ids=job.get("requested_ids"),
        )
        if scoped is not None:
            result['case_source'] = job['case_source']
            result['personal_history_policy'] = 'EXPLICIT_CURATED_CASES_ONLY'
        return {**result, "pid": os.getpid(), "elapsed_seconds": time.perf_counter() - started}
    if action == "v3_aag_candidates":
        return _run_v3_aag_candidates(job, step_path, started)
    if action == "v3_aag_analysis":
        return _run_v3_aag_analysis(job, step_path, started)
    if action == "v3_aag_render":
        return _run_v3_aag_render(job, step_path, started)
    if action == "experimental_shadow_analysis":
        return _run_experimental_shadow_analysis(job, step_path, started)
    if action == "experimental_candidates":
        return _run_experimental_candidates(step_path, started)
    if action == "experimental_render":
        return _run_experimental_render(job, step_path, started)
    if action == "analysis":
        from auto_2d_drawing.batch_generate import batch_generate

        output_dir = Path(job["output_dir"]).resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        assembly_info = {
            "_assembly": {
                "name": "壓力測試模型",
                "drawing_no": step_path.stem,
                "revision": "R00",
                "material": "---",
                "model_code": "---",
            }
        }
        batch_generate(str(step_path), str(output_dir), assembly_info)
        generated_files = sum(1 for item in output_dir.rglob("*") if item.is_file())
        return {
            "status": "ok", "action": action, "pid": os.getpid(),
            "elapsed_seconds": time.perf_counter() - started,
            "generated_files": generated_files,
        }

    from auto_2d_drawing.smart_annotation_engine import SmartAnnotationEngine

    shape, view_data = _project(step_path)
    engine = SmartAnnotationEngine()

    if action == "candidates":
        rules = engine.get_candidate_rules(
            shape,
            view_data,
            part_hint=job.get("part_id") or step_path.stem,
        )
        return {
            "status": "ok",
            "action": action,
            "pid": os.getpid(),
            "elapsed_seconds": time.perf_counter() - started,
            "rules": rules,
            "rule_count": len(rules),
        }

    if action != "render":
        raise ValueError(f"Unsupported worker action: {action}")

    output_dir = Path(job["output_dir"]).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    output_stem = job.get("output_stem") or "annotation"
    paths = {
        "dxf": output_dir / f"{output_stem}.dxf",
        "pdf": output_dir / f"{output_stem}.pdf",
        "png": output_dir / f"{output_stem}.png",
        "svg": output_dir / f"{output_stem}.svg",
    }
    render_result = engine.render_custom_drawing(
        dxf_path=str(paths["dxf"]),
        pdf_path=str(paths["pdf"]),
        png_path=str(paths["png"]),
        feature_records=job.get("feature_records") or [],
        view_data=view_data,
        title_info=job.get("title_info") or {},
    )
    files = {
        name: {
            "path": str(path),
            "exists": path.is_file(),
            "bytes": path.stat().st_size if path.is_file() else 0,
        }
        for name, path in paths.items()
    }
    missing = [name for name, info in files.items() if not info["exists"] or info["bytes"] <= 0]
    if missing:
        raise RuntimeError(f"Render completed without valid outputs: {', '.join(missing)}")
    return {
        "status": "ok",
        "action": action,
        "pid": os.getpid(),
        "elapsed_seconds": time.perf_counter() - started,
        "files": files,
        "engine_result": render_result,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job", required=True, type=Path)
    parser.add_argument("--result", required=True, type=Path)
    args = parser.parse_args()

    started = time.perf_counter()
    try:
        job = json.loads(args.job.read_text(encoding="utf-8"))
        result = run_job(job)
        _write_json(args.result, result)
        return 0
    except BaseException as exc:
        result = {
            "status": "error",
            "pid": os.getpid(),
            "elapsed_seconds": time.perf_counter() - started,
            "error_type": type(exc).__name__,
            "error": str(exc),
            "traceback": traceback.format_exc(),
        }
        _write_json(args.result, result)
        print(result["traceback"], file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
