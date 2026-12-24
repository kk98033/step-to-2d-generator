"""Read bounded administrator-facing summaries from CAD operation audit files."""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import quote

from auto_2d_drawing.config import MODELS_DIR, OUTPUT_DIR


_OPERATION_ID = re.compile(r"^[A-Za-z0-9-]{8,80}$")

TELEMETRY_ACTIONS = frozenset({
    "V3_ANALYSE_COMPLETED",
    "V3_ANALYSE_FAILED",
    "V3_APPLY_COMPANY_COMPLETED",
    "V3_APPLY_COMPANY_FAILED",
    "V3_RENDER_COMPLETED",
    "V3_RENDER_FAILED",
    "V3_SAVE_REFERENCE_DB",
    "V3_E2E_TIMING",
    "FILE_DOWNLOAD",
})

TELEMETRY_METRIC_KEYS = (
    "queue_wait_ms",
    "analysis_ms",
    "retrieval_ms",
    "apply_ms",
    "render_ms",
    "total_server_ms",
    "e2e_visible_ms",
)

TELEMETRY_CSV_COLUMNS = (
    "timestamp",
    "user",
    "action",
    "model_id",
    "part_id",
    "cache_hit",
    "queue_wait_ms",
    "analysis_ms",
    "apply_ms",
    "render_ms",
    "total_server_ms",
    "e2e_visible_ms",
    "view_count",
    "dimension_count",
    "engine_version",
    "status",
    "error_reason",
    "retrieval_ms",
    "operation_id",
    "render_id",
)

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _audit_files(root: Path) -> Iterable[Path]:
    if not root.is_dir():
        return []
    return root.glob("*/_users/*/_annotation_audit/*/*.json")


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _find_operation_path(root: Path, operation_id: str) -> Optional[Path]:
    if not _OPERATION_ID.fullmatch(operation_id or ""):
        return None
    matches = list(root.glob(f"*/_users/*/_annotation_audit/*/*_{operation_id}.json"))
    return max(matches, key=lambda item: item.stat().st_mtime_ns) if matches else None


def _safe_diagnostic_path(root: Path, value: Any, extra_roots: Optional[Iterable[Path]] = None) -> Optional[Path]:
    if not value:
        return None
    allowed = [root.resolve(), *(Path(item).resolve() for item in (extra_roots or ()))]
    try:
        candidate = Path(str(value)).resolve()
    except OSError:
        return None
    for base in allowed:
        try:
            candidate.relative_to(base)
            return candidate if candidate.is_file() else None
        except ValueError:
            continue
    return None


def _read_gzip_json(path: Path) -> Dict[str, Any]:
    try:
        with gzip.open(path, "rt", encoding="utf-8") as source:
            payload = json.load(source)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _summary(path: Path, payload: Dict[str, Any]) -> Dict[str, Any]:
    request = payload.get("request") or {}
    execution = payload.get("execution") or {}
    failure = payload.get("failure") or {}
    engineer = payload.get("engineer") or {}
    records = request.get("feature_records") or []
    outputs = execution.get("output_files") or {}
    return {
        "operation_id": payload.get("operation_id") or path.stem.rsplit("_", 1)[-1],
        "status": payload.get("status") or "unknown",
        "message": payload.get("message") or "",
        "created_at": payload.get("created_at"),
        "started_at": payload.get("started_at"),
        "completed_at": payload.get("completed_at"),
        "updated_at": payload.get("updated_at"),
        "engineer": engineer,
        "request_metadata": payload.get("request_metadata") or {},
        "model_id": request.get("model_id"),
        "part_id": request.get("part_id"),
        "candidate_engine": request.get("candidate_engine"),
        "engine_version": request.get("engine_version") or (payload.get("reproduction") or {}).get("runtime", {}).get("engine_version"),
        "reference_drawing_file": request.get("reference_drawing_file") or (request.get("reference_drawing") or {}).get("drawing_file"),
        "include_half_section": bool(request.get("include_half_section")),
        "feature_record_count": len(records) if isinstance(records, list) else 0,
        "worker_pid": execution.get("worker_pid"),
        "worker_elapsed_seconds": execution.get("worker_elapsed_seconds"),
        "error_type": failure.get("error_type"),
        "error": failure.get("public_error") or failure.get("full_error"),
        "output_types": sorted(key for key, value in outputs.items() if value),
        "audit_size_bytes": path.stat().st_size,
    }


def list_operation_logs(
    *,
    limit: int = 200,
    status: Optional[str] = None,
    query: Optional[str] = None,
    output_root: Optional[str] = None,
) -> List[Dict[str, Any]]:
    root = Path(output_root or OUTPUT_DIR).resolve()
    bounded_limit = max(1, min(int(limit), 500))
    requested_status = (status or "").strip().lower()
    requested_query = (query or "").strip().lower()
    candidates = []
    for path in _audit_files(root):
        try:
            candidates.append((path.stat().st_mtime_ns, path))
        except OSError:
            continue
    candidates.sort(key=lambda item: item[0], reverse=True)

    results: List[Dict[str, Any]] = []
    for _, path in candidates[:2000]:
        payload = _read_json(path)
        if not payload:
            continue
        item = _summary(path, payload)
        if requested_status and str(item["status"]).lower() != requested_status:
            continue
        if requested_query:
            searchable = " ".join(
                str(value or "")
                for value in (
                    item.get("operation_id"),
                    item.get("message"),
                    item.get("model_id"),
                    item.get("part_id"),
                    item.get("error_type"),
                    item.get("error"),
                    json.dumps(item.get("request_metadata") or {}, ensure_ascii=False),
                    (item.get("engineer") or {}).get("display_name"),
                    (item.get("engineer") or {}).get("email"),
                )
            ).lower()
            if requested_query not in searchable:
                continue
        results.append(item)
        if len(results) >= bounded_limit:
            break
    return results


def _compact_feature_record(record: Dict[str, Any]) -> Dict[str, Any]:
    return {
        key: record.get(key)
        for key in (
            "rule_id", "id", "category", "feature_type", "type", "enabled",
            "preferred_view", "views", "target_views", "side", "sides",
            "tolerance", "tolerance_config", "baseline", "offset",
        )
        if record.get(key) is not None
    }


def get_operation_log(operation_id: str, *, output_root: Optional[str] = None) -> Optional[Dict[str, Any]]:
    root = Path(output_root or OUTPUT_DIR).resolve()
    path = _find_operation_path(root, operation_id)
    if path is None:
        return None
    payload = _read_json(path)
    if not payload:
        return None

    request = dict(payload.get("request") or {})
    records = request.pop("feature_records", [])
    request["feature_record_count"] = len(records) if isinstance(records, list) else 0
    request["feature_records"] = [
        _compact_feature_record(record)
        for record in (records[:250] if isinstance(records, list) else [])
        if isinstance(record, dict)
    ]
    request["feature_records_truncated"] = isinstance(records, list) and len(records) > 250
    payload["request"] = request
    payload["audit_size_bytes"] = path.stat().st_size
    payload["model_binary_included"] = False
    return payload


def load_operation_replay_source(
    operation_id: str,
    *,
    output_root: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Load internal replay material while constraining diagnostics to OUTPUT_DIR."""
    root = Path(output_root or OUTPUT_DIR).resolve()
    audit_path = _find_operation_path(root, operation_id)
    if audit_path is None:
        return None
    audit = _read_json(audit_path)
    if not audit:
        return None
    execution = audit.get("execution") or {}
    diagnostics = execution.get("diagnostic_files") or {}
    snapshot_path = _safe_diagnostic_path(root, diagnostics.get("replay_snapshot"))
    snapshot = _read_gzip_json(snapshot_path) if snapshot_path else {}
    worker_request = snapshot.get("worker_request") if isinstance(snapshot.get("worker_request"), dict) else None
    if worker_request is None:
        worker_path = _safe_diagnostic_path(root, diagnostics.get("worker_request"))
        worker_request = _read_json(worker_path) if worker_path else {}
    return {
        "audit_path": audit_path,
        "audit": audit,
        "snapshot": snapshot,
        "worker_request": worker_request or {},
    }


def get_operation_reproduction(
    operation_id: str,
    *,
    output_root: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    root = Path(output_root or OUTPUT_DIR).resolve()
    source = load_operation_replay_source(operation_id, output_root=str(root))
    if not source:
        return None
    audit = source["audit"]
    snapshot = source["snapshot"]
    worker_request = source["worker_request"]
    request = audit.get("request") or {}
    model_id = str(request.get("model_id") or "")
    part_id = str(request.get("part_id") or worker_request.get("part_id") or "")
    records = worker_request.get("feature_records")
    if not isinstance(records, list):
        records = request.get("feature_records") if isinstance(request.get("feature_records"), list) else []
    enabled_count = sum(bool(record.get("enabled")) for record in records if isinstance(record, dict))
    stl_path = root / model_id / "_parts" / f"{part_id}.stl"
    model_preview_url = (
        f"/api/files/{quote(model_id, safe='')}/_parts/{quote(part_id, safe='')}.stl"
        if stl_path.is_file()
        else None
    )
    reproduction = audit.get("reproduction") or {}
    execution = audit.get("execution") or {}
    model_fingerprint = snapshot.get("model") or reproduction.get("model") or {}
    runtime = snapshot.get("runtime") or reproduction.get("runtime") or {}
    step_path = _safe_diagnostic_path(
        root,
        worker_request.get("step_path") or (worker_request.get("v3_params") or {}).get("stp_path"),
        extra_roots=[Path(MODELS_DIR)],
    )
    if step_path and not model_fingerprint:
        stat = step_path.stat()
        model_fingerprint = {
            "sha256": _sha256(step_path),
            "size_bytes": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "fingerprint_derived_from_current_file": True,
        }
    candidate_engine = request.get("candidate_engine") or worker_request.get("candidate_engine") or "legacy_smart"
    ref_drawing = (
        request.get("reference_drawing")
        or worker_request.get("reference_drawing")
        or (
            {
                "drawing_file": request.get("reference_drawing_file"),
                "preview_url": f"/api/v3/reference-drawing/{quote(str(request.get('reference_drawing_file')), safe='')}",
            }
            if request.get("reference_drawing_file")
            else None
        )
    )
    v3_context = (
        {
            "engine_version": request.get("engine_version") or runtime.get("engine_version"),
            "material_process": request.get("material_process"),
            "render_theme": request.get("render_theme") or "dark",
            "enabled_views": request.get("enabled_views") or [],
            "rendered_views": execution.get("rendered_views") or [],
            "paper_scale_label": execution.get("paper_scale_label") or "",
            "gates_passed_count": execution.get("gates_passed_count"),
            "gates_total": execution.get("gates_total"),
            "dimension_count": execution.get("dimension_count") or len(records),
            "customer_id": request.get("customer_id"),
            "reference_drawing_file": (ref_drawing or {}).get("drawing_file") or request.get("reference_drawing_file"),
        }
        if candidate_engine == "v3_aag"
        else None
    )
    replay_available = bool(
        model_id
        and part_id
        and step_path
        and (
            (candidate_engine == "v3_aag" and isinstance(worker_request.get("v3_params"), dict))
            or bool(worker_request)
        )
    )
    return {
        "operation_id": operation_id,
        "status": audit.get("status"),
        "message": audit.get("message"),
        "created_at": audit.get("created_at"),
        "completed_at": audit.get("completed_at"),
        "engineer": audit.get("engineer") or {},
        "model": {
            "model_id": model_id,
            "part_id": part_id,
            "part_name": request.get("part_name") or part_id,
            "preview_url": model_preview_url,
            **model_fingerprint,
        },
        "request": {
            "candidate_engine": candidate_engine,
            "include_half_section": bool(request.get("include_half_section") or worker_request.get("include_half_section")),
            "part_category": request.get("part_category"),
            "product_family": request.get("product_family"),
            "title_info": worker_request.get("title_info") or request.get("title_info") or {},
            "storage_tag_ids": request.get("storage_tag_ids") or [],
            "request_hash": request.get("request_hash"),
            "feature_record_count": len(records),
            "enabled_feature_record_count": enabled_count,
            "feature_records": records,
        },
        "reference_drawing": ref_drawing,
        "v3_context": v3_context,
        "runtime": runtime,
        "events": audit.get("events") or [],
        "failure": audit.get("failure"),
        "output_files": execution.get("output_files") or {},
        "source_operation_id": reproduction.get("source_operation_id"),
        "replay_available": replay_available,
        "model_binary_included": False,
    }


# ---------------------------------------------------------------------------
# V5.9 End-to-End Operation & Performance Telemetry Audit Aggregation & Export
# ---------------------------------------------------------------------------


def _as_nonneg_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num < 0:
        return None
    return round(num, 2)


def _as_nonneg_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = int(value)
    except (TypeError, ValueError):
        return None
    return num if num >= 0 else None


def _percentile(values: List[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    idx = (max(0.0, min(100.0, float(pct))) / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return round(ordered[lo], 2)
    interp = ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo)
    return round(interp, 2)


def _metric_stats(values: List[float]) -> Dict[str, Any]:
    if not values:
        return {
            "count": 0,
            "p50_ms": None,
            "p95_ms": None,
            "max_ms": None,
            "avg_ms": None,
        }
    return {
        "count": len(values),
        "p50_ms": _percentile(values, 50.0),
        "p95_ms": _percentile(values, 95.0),
        "max_ms": round(max(values), 2),
        "avg_ms": round(sum(values) / len(values), 2),
    }


def _is_telemetry_event(event: Dict[str, Any]) -> bool:
    action = str(event.get("action") or "")
    if action in TELEMETRY_ACTIONS:
        return True
    details = event.get("details")
    if isinstance(details, dict):
        return any(details.get(key) is not None for key in TELEMETRY_METRIC_KEYS)
    return False


def _normalize_telemetry_row(event: Dict[str, Any]) -> Dict[str, Any]:
    details = event.get("details") if isinstance(event.get("details"), dict) else {}
    req = details.get("request") if isinstance(details.get("request"), dict) else {}
    action = str(event.get("action") or "")

    queue_wait_ms = _as_nonneg_float(details.get("queue_wait_ms"))
    analysis_ms = _as_nonneg_float(details.get("analysis_ms"))
    retrieval_ms = _as_nonneg_float(details.get("retrieval_ms"))
    apply_ms = _as_nonneg_float(details.get("apply_ms"))
    render_ms = _as_nonneg_float(details.get("render_ms"))
    total_server_ms = _as_nonneg_float(details.get("total_server_ms"))
    if total_server_ms is None and action == "FILE_DOWNLOAD":
        total_server_ms = _as_nonneg_float(details.get("duration_ms"))
    e2e_visible_ms = _as_nonneg_float(details.get("e2e_visible_ms"))
    image_load_ms = _as_nonneg_float(details.get("image_load_ms"))
    total_client_ms = _as_nonneg_float(details.get("total_client_ms"))

    raw_cache_hit = details.get("cache_hit")
    cache_hit: Optional[bool] = raw_cache_hit if isinstance(raw_cache_hit, bool) else None

    error_reason = str(
        details.get("error_or_abort_reason")
        or details.get("error_reason")
        or details.get("error")
        or ""
    ).strip()

    status_code = details.get("status_code")
    raw_status = str(details.get("status") or "").strip().lower()
    raw_result = str(details.get("result") or "").strip().upper()
    is_error = (
        action.endswith("_FAILED")
        or raw_status in {"failed", "error", "cancelled", "timeout"}
        or raw_result == "FAILURE"
        or bool(error_reason)
        or (isinstance(status_code, (int, float)) and int(status_code) >= 400)
    )
    if raw_status:
        status_label = raw_status
    elif is_error:
        status_label = "failed"
    else:
        status_label = "completed"

    user_label = (
        str(
            event.get("actor_display_name")
            or req.get("actor_display_name")
            or event.get("actor_email")
            or req.get("actor_email")
            or event.get("actor_user_id")
            or "system"
        ).strip()
        or "system"
    )

    dim_count = _as_nonneg_int(details.get("dimension_count"))
    if dim_count is None:
        dim_count = _as_nonneg_int(details.get("intent_count"))

    effective_candidates = [
        val
        for val in (e2e_visible_ms, total_server_ms, render_ms, analysis_ms, apply_ms, retrieval_ms)
        if val is not None
    ]
    effective_ms = max(effective_candidates) if effective_candidates else None

    return {
        "id": str(event.get("id") or ""),
        "timestamp": str(event.get("created_at") or ""),
        "user": user_label,
        "actor_email": str(event.get("actor_email") or req.get("actor_email") or ""),
        "action": action,
        "event_type": str(details.get("event_type") or ""),
        "operation_id": str(details.get("operation_id") or ""),
        "render_id": str(details.get("render_id") or ""),
        "model_id": str(details.get("model_id") or ""),
        "part_id": str(details.get("part_id") or ""),
        "cache_hit": cache_hit,
        "queue_wait_ms": queue_wait_ms,
        "analysis_ms": analysis_ms,
        "retrieval_ms": retrieval_ms,
        "apply_ms": apply_ms,
        "render_ms": render_ms,
        "total_server_ms": total_server_ms,
        "e2e_visible_ms": e2e_visible_ms,
        "image_load_ms": image_load_ms,
        "total_client_ms": total_client_ms,
        "effective_ms": effective_ms,
        "view_count": _as_nonneg_int(details.get("view_count")),
        "dimension_count": dim_count,
        "intent_count": _as_nonneg_int(details.get("intent_count")),
        "face_count": _as_nonneg_int(details.get("face_count")),
        "reference_source_mode": str(details.get("reference_source_mode") or ""),
        "matched_drawing": str(details.get("matched_drawing") or ""),
        "engine_version": str(details.get("engine_version") or ""),
        "status": status_label,
        "is_error": is_error,
        "error_reason": error_reason,
    }


def sanitize_csv_cell(value: Any) -> str:
    """Escape spreadsheet formula prefixes (=, +, -, @, tab, CR) to prevent CSV injection."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return ""
        return str(value)
    text = str(value).replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    if not text:
        return ""
    stripped = text.lstrip(" \t")
    if text[0] in _CSV_FORMULA_PREFIXES or (stripped and stripped[0] in ("=", "+", "-", "@")):
        return f"'{text}"
    return text


def summarize_telemetry_events(
    events: Iterable[Dict[str, Any]],
    *,
    days: int = 7,
    slow_limit: int = 15,
) -> Dict[str, Any]:
    """Compute P50/P95/Max latency stats, cache hit rate, per-action counts, and slowest operations."""
    bounded_days = max(1, min(int(days), 365))
    normalized = [_normalize_telemetry_row(ev) for ev in events if isinstance(ev, dict) and _is_telemetry_event(ev)]

    metric_buckets: Dict[str, List[float]] = {key: [] for key in TELEMETRY_METRIC_KEYS}
    action_groups: Dict[str, Dict[str, Any]] = {}
    error_count = 0
    cache_hit_count = 0
    cache_eligible_count = 0

    for row in normalized:
        act = row["action"]
        is_e2e_client_row = act == "V3_E2E_TIMING"
        if row["is_error"]:
            error_count += 1
        # Avoid double-counting server-side cache_hit & stage latencies from client V3_E2E_TIMING echo rows
        if (not is_e2e_client_row) and row["cache_hit"] is not None:
            cache_eligible_count += 1
            if row["cache_hit"]:
                cache_hit_count += 1

        for key in TELEMETRY_METRIC_KEYS:
            if is_e2e_client_row and key != "e2e_visible_ms":
                continue
            val = row.get(key)
            if val is not None:
                metric_buckets[key].append(val)

        grp = action_groups.get(act)
        if grp is None:
            grp = {
                "action": act,
                "count": 0,
                "error_count": 0,
                "cache_hit_count": 0,
                "cache_eligible_count": 0,
                "_latencies": [],
            }
            action_groups[act] = grp
        grp["count"] += 1
        if row["is_error"]:
            grp["error_count"] += 1
        if row["cache_hit"] is not None:
            grp["cache_eligible_count"] += 1
            if row["cache_hit"]:
                grp["cache_hit_count"] += 1
        primary_ms = row["e2e_visible_ms"] if act == "V3_E2E_TIMING" else (row["total_server_ms"] if row["total_server_ms"] is not None else row["effective_ms"])
        if primary_ms is not None:
            grp["_latencies"].append(primary_ms)

    by_action: List[Dict[str, Any]] = []
    for grp in sorted(action_groups.values(), key=lambda item: (-item["count"], item["action"])):
        latencies = grp.pop("_latencies")
        stats = _metric_stats(latencies)
        elig = grp["cache_eligible_count"]
        by_action.append({
            **grp,
            "cache_hit_rate": round(grp["cache_hit_count"] / elig, 4) if elig else None,
            "p50_ms": stats["p50_ms"],
            "p95_ms": stats["p95_ms"],
            "max_ms": stats["max_ms"],
            "avg_ms": stats["avg_ms"],
        })

    timed_rows = [row for row in normalized if row["effective_ms"] is not None]
    timed_rows.sort(key=lambda item: (item["effective_ms"] or 0.0, item["timestamp"]), reverse=True)
    slow_ops = [
        {k: v for k, v in row.items() if k != "is_error"}
        for row in timed_rows[: max(1, min(int(slow_limit), 100))]
    ]

    total_events = len(normalized)
    return {
        "status": "ok",
        "days": bounded_days,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_events": total_events,
        "error_count": error_count,
        "error_rate": round(error_count / total_events, 4) if total_events else 0.0,
        "cache_hit_count": cache_hit_count,
        "cache_eligible_count": cache_eligible_count,
        "cache_hit_rate": round(cache_hit_count / cache_eligible_count, 4) if cache_eligible_count else 0.0,
        "metrics": {key: _metric_stats(metric_buckets[key]) for key in TELEMETRY_METRIC_KEYS},
        "by_action": by_action,
        "slow_operations": slow_ops,
    }


def export_telemetry_csv(events: Iterable[Dict[str, Any]]) -> str:
    """Serialize timed telemetry/audit events to a UTF-8-SIG formula-safe CSV string."""
    output = StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(TELEMETRY_CSV_COLUMNS)
    for ev in events:
        if not isinstance(ev, dict) or not _is_telemetry_event(ev):
            continue
        row = _normalize_telemetry_row(ev)
        writer.writerow([sanitize_csv_cell(row.get(col)) for col in TELEMETRY_CSV_COLUMNS])
    return "\ufeff" + output.getvalue()


def fetch_telemetry_events(
    store: Any,
    *,
    days: int = 7,
    limit: int = 50_000,
) -> List[Dict[str, Any]]:
    """Query timed telemetry/audit events from IdentityStore within the last `days` days."""
    from sqlalchemy import select
    from web_app.backend.identity_store import audit_events, users

    bounded_days = max(1, min(int(days), 365))
    bounded_limit = max(1, min(int(limit), 100_000))
    cutoff = datetime.now(timezone.utc) - timedelta(days=bounded_days)

    stmt = (
        select(
            audit_events,
            users.c.display_name.label("actor_display_name"),
            users.c.email.label("actor_email"),
        )
        .select_from(audit_events.outerjoin(users, audit_events.c.actor_user_id == users.c.id))
        .where(audit_events.c.created_at >= cutoff)
        .order_by(audit_events.c.created_at.desc())
        .limit(bounded_limit)
    )
    with store.engine.connect() as conn:
        rows = conn.execute(stmt).all()

    results: List[Dict[str, Any]] = []
    for row in rows:
        item = dict(row._mapping)
        raw_json = item.pop("details_json", "{}")
        try:
            parsed = json.loads(raw_json) if raw_json else {}
        except (TypeError, json.JSONDecodeError):
            parsed = {}
        item["details"] = parsed if isinstance(parsed, dict) else {}
        created = item.get("created_at")
        if isinstance(created, datetime):
            item["created_at"] = (
                created.replace(tzinfo=timezone.utc) if created.tzinfo is None else created
            ).isoformat()
        if _is_telemetry_event(item):
            results.append(item)
    return results


def get_telemetry_summary(store: Any, *, days: int = 7) -> Dict[str, Any]:
    events = fetch_telemetry_events(store, days=days)
    return summarize_telemetry_events(events, days=days)


def build_telemetry_csv(store: Any, *, days: int = 7) -> str:
    events = fetch_telemetry_events(store, days=days)
    return export_telemetry_csv(events)
