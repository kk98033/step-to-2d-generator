#!/usr/bin/env python3
"""V5.1 Autonomous Auditor-Driven Convergence Workbench.

Manages the closed-loop engineering drawing convergence pipeline inside the
isolated lab sandbox (`web_app/backend/data/exp_v4_sandbox/v5_1_convergence/`):
  - `init-ledger`: Seed `DEFECT_LEDGER.json`, Iteration-0 `SCOREBOARD_HISTORY.jsonl`,
    and `LIVE_STATUS.json` from the V5.0 14-category pixel-audited baseline.
  - `set-status`: Atomically update `LIVE_STATUS.json` so the live web monitor
    (`http://127.0.0.1:8004/convergence`) reflects current activity in real time.
  - `run-eval`: Run generality invariant gate + real default (`real_top1`)
    `prepare_cad_audit_packet.py` evaluation on selected model subsets, update live
    progress after each model, check zero-regression anchors, and append to
    `SCOREBOARD_HISTORY.jsonl`.
  - `mark-fixed`: Mark targeted defects as `FIXED_UNVERIFIED` after coding (cannot
    close them — only independent pixel audit via `update-ledger` can close!).
  - `update-ledger`: Merge fresh independent read-only `cad-drawing-auditor v2.0`
    verdict JSON into `DEFECT_LEDGER.json`, transition resolved defects to
    `PIXEL_VERIFIED_CLOSED`, flag any regressions as `REGRESSION_OPEN`, and emit
    a cluster-grouped `NEXT_DISPATCH_BRIEF.md`.

Public-repo safe: zero hardcoded local developer paths; all runtime files reside
in the gitignored sandbox directory.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SANDBOX_ROOT = REPO_ROOT / "web_app" / "backend" / "data" / "exp_v4_sandbox"
DEFAULT_CONVERGENCE_DIR = DEFAULT_SANDBOX_ROOT / "v5_1_convergence"
DEFAULT_BASELINE_DIR = DEFAULT_SANDBOX_ROOT / "v5_default_14cat_report"
DEFAULT_HIST_DB = DEFAULT_SANDBOX_ROOT / "v5_historical_tolerances.db"
DEFAULT_PERSONAL_DB = DEFAULT_SANDBOX_ROOT / "v4_personal_memory.db"

ANCHOR_MODEL_IDS = {
    "01_AXIAL_IMPELLER_1AC085000H",
    "03_SHAFT_2AC085010H",
    "04_CASING_RING_2AC084010H",
}

DEFAULT_SPRINT_ROADMAP: List[Dict[str, Any]] = [
    {"id": "C0", "title": "Sprint C0 · 閉環工作台、通用性閘門與即時監控看板", "status": "in_progress"},
    {"id": "C1", "title": "Sprint C1 · 通用 24 方向 SO(3) 視角立方體與極性求解器", "status": "pending"},
    {"id": "C2", "title": "Sprint C2 · 對齊座標系 3D 特徵提取器（基準鏈/長槽/內窗/管段）", "status": "pending"},
    {"id": "C3", "title": "Sprint C3 · 特殊視角渲染（ISO/AUXILIARY/雙剖面/平滑凸包 HLR）", "status": "pending"},
    {"id": "C4", "title": "Sprint C4 · 精準錨點配對、14-Gate 清零與工藝箭頭還原", "status": "pending"},
    {"id": "C5", "title": "Sprint C5 · 6 顆未見新進模型盲驗與最終驗收交付", "status": "pending"},
]

CLUSTER_LABELS: Dict[str, str] = {
    "VIEW_CUBE_SO3": "視角立方體錯軸／極性翻轉 (C1)",
    "FEATURE_EXTRACTOR_3D": "3D 特徵提取與對齊座標鏈 (C2)",
    "SPECIAL_VIEWS_HLR": "特殊視角 (ISO/AUX/雙剖面/HLR) (C3)",
    "ANCHORING_POLARITY_14GATE": "錨點配對、14-Gate 碰撞與工藝符號 (C4)",
    "UNMODELED_3D_DISCLOSED": "3D 未建模輔助/製程圖 (D 類揭露)",
}

_TAIPEI_TZ = timezone(timedelta(hours=8))


def _now_iso() -> str:
    return datetime.now(_TAIPEI_TZ).isoformat(timespec="seconds")


def _now_display() -> str:
    return datetime.now(_TAIPEI_TZ).strftime("%Y-%m-%d %H:%M:%S GMT+8")


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path, default: Any = None) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _git_short_head(repo_root: Path) -> Tuple[str, str]:
    commit = "unknown"
    branch = "unknown"
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=str(repo_root), text=True
        ).strip()
        branch = subprocess.check_output(
            ["git", "branch", "--show-current"], cwd=str(repo_root), text=True
        ).strip()
    except Exception:
        pass
    return commit, branch


def _resolve_audit_packet_script(repo_root: Path) -> Path:
    env_p = os.environ.get("CAD_AUDIT_PACKET_SCRIPT", "").strip()
    if env_p and Path(env_p).is_file():
        return Path(env_p).resolve()
    candidates = [
        repo_root / ".agents" / "skills" / "cad-drawing-auditor" / "scripts" / "prepare_cad_audit_packet.py",
        repo_root.parent / ".agents" / "skills" / "cad-drawing-auditor" / "scripts" / "prepare_cad_audit_packet.py",
    ]
    for c in candidates:
        if c.is_file():
            return c.resolve()
    raise FileNotFoundError("Cannot locate prepare_cad_audit_packet.py; set CAD_AUDIT_PACKET_SCRIPT.")


def _parse_defect_tags(text: str, view_status: str, view_root_cause: str) -> Tuple[str, str]:
    """Extract (severity, root_cause) from Auditor defect string like '[P0][A] ...'."""
    sev = "P1"
    m_sev = re.search(r"\[(P0|P1|P2|INFO)\]", text, re.IGNORECASE)
    if m_sev:
        sev = m_sev.group(1).upper()
    elif view_status == "UNMODELED_IN_3D":
        sev = "INFO"

    rc = str(view_root_cause or "B").upper()
    m_rc = re.search(r"\[([ABCD](?:/[ABCD])?)\]", text)
    if m_rc:
        rc = m_rc.group(1).upper()
    if view_status == "UNMODELED_IN_3D":
        rc = "D"
    return sev, rc


def _classify_defect_cluster(
    defect_text: str,
    view_key: str,
    view_status: str,
    root_cause: str,
) -> str:
    txt = str(defect_text or "")
    vk = str(view_key or "").lower()
    if view_status == "UNMODELED_IN_3D" or root_cause == "D" or "UNMODELED_IN_3D" in txt or "測試DIE" in txt or "製程前原管" in txt:
        return "UNMODELED_3D_DISCLOSED"
    # C1: View-cube orientation swap / 90°/180° flip (excluding 毛邊方向/開口方向 arrow callouts)
    if (
        any(k in txt for k in ("錯軸", "錯置", "90°", "180°", "視角翻轉", "翻轉", "顛倒", "互換", "正視與側視", "俯仰"))
        and not any(k in txt for k in ("毛邊方向", "開口方向", "箭頭方向"))
    ):
        return "VIEW_CUBE_SO3"
    # C3: Missing special views (ISO, AUXILIARY, secondary SECTION, HLR tangent dome contours, layout alignment)
    if (
        view_status == "MISSING"
        or any(k in vk for k in ("iso", "aux"))
        or any(k in txt for k in ("ISO", "等角", "輔助視圖", "AUXILIARY", "降級為未剖", "雙剖面", "第二剖面", "平滑凸包", "切線輪廓", "沖壓凸包", "第三角法對齊"))
    ):
        return "SPECIAL_VIEWS_HLR"
    # C4: Anchoring, 14-Gate collisions, leader/arrow polarity, process symbols, format prefixes
    if (
        any(k in txt for k in (
            "毛邊方向", "開口方向", "箭頭", "引線穿字", "lti", "dib", "dt=", "碰撞", "遮擋", "穿過",
            "錯特徵假命中", "錯錨", "誤錨", "誤指", "貫穿", "長引線", "過長引線", "基準三角",
            "Pitch=", "T=", "重複標註", "重疊", "螺紋引線", "M2", "漏繪", "丟失", "DROPPED"
        ))
        or root_cause == "C"
    ):
        return "ANCHORING_POLARITY_14GATE"
    # C2: Missing 3D extracted features (CPK datum chains, slots, cutouts, Z-steps, tube spans, tooth/ring)
    if root_cause.startswith("A") or any(k in txt for k in ("漏標", "未提取", "漏抽", "CPK", "長槽", "鏤空", "台階", "階差", "管段", "導熱膏", "孔鏈", "座標")):
        return "FEATURE_EXTRACTOR_3D"
    return "ANCHORING_POLARITY_14GATE"


def _make_defect_id(model_id: str, view_key: str, text: str) -> str:
    prefix = model_id.split("_")[0][:4].upper()
    vk = re.sub(r"[^A-Za-z0-9]+", "", view_key.upper())[:8] or "VIEW"
    sig = hashlib.sha1(f"{model_id}|{view_key}|{text}".encode("utf-8")).hexdigest()[:6].upper()
    return f"D-{prefix}-{vk}-{sig}"


def _normalize_text_signature(text: str) -> str:
    s = re.sub(r"\[(?:P\d|INFO|[ABCD/]+)\]", "", str(text or ""), flags=re.IGNORECASE)
    s = re.sub(r"\s+", "", s).lower()
    return s[:90]


def _compute_ledger_summary(defects: List[Dict[str, Any]], models: Dict[str, Any]) -> Dict[str, Any]:
    by_status: Dict[str, int] = {
        "OPEN": 0,
        "FIXED_UNVERIFIED": 0,
        "AUDITOR_VERIFIED": 0,
        "PIXEL_VERIFIED_CLOSED": 0,
        "USER_APPROVED": 0,
        "USER_REJECTED": 0,
        "REGRESSION_OPEN": 0,
        "UNMODELED_IN_3D": 0,
        "SUPERSEDED": 0,
    }
    by_severity_open: Dict[str, int] = {"P0": 0, "P1": 0, "P2": 0, "INFO": 0}
    by_cluster: Dict[str, Dict[str, Any]] = {
        k: {"label": v, "open": 0, "fixed_unverified": 0, "auditor_verified": 0, "closed": 0, "total": 0}
        for k, v in CLUSTER_LABELS.items()
    }
    user_feedback_open = 0
    for d in defects:
        st = str(d.get("status") or "OPEN")
        by_status[st] = by_status.get(st, 0) + 1
        cl = str(d.get("cluster") or "ANCHORING_POLARITY_14GATE")
        if cl not in by_cluster:
            by_cluster[cl] = {"label": cl, "open": 0, "fixed_unverified": 0, "auditor_verified": 0, "closed": 0, "total": 0}
        by_cluster[cl]["total"] += 1
        if st in ("OPEN", "REGRESSION_OPEN", "USER_REJECTED"):
            by_cluster[cl]["open"] += 1
            sev = str(d.get("severity") or "P1")
            by_severity_open[sev] = by_severity_open.get(sev, 0) + 1
            if d.get("source") == "USER_FEEDBACK" or st == "USER_REJECTED":
                user_feedback_open += 1
        elif st == "FIXED_UNVERIFIED":
            by_cluster[cl]["fixed_unverified"] += 1
        elif st in ("AUDITOR_VERIFIED", "PIXEL_VERIFIED_CLOSED"):
            by_cluster[cl]["auditor_verified"] += 1
            by_cluster[cl]["closed"] += 1
        elif st == "USER_APPROVED":
            by_cluster[cl]["closed"] += 1

    view_counts = {"PASS": 0, "WARN": 0, "FAIL": 0, "MISSING": 0, "UNMODELED_IN_3D": 0}
    views_awaiting_user = 0
    views_user_approved = 0
    for m in models.values():
        for v in m.get("views") or []:
            vs = str(v.get("status") or "WARN").upper()
            view_counts[vs] = view_counts.get(vs, 0) + 1
            us = (v.get("user_signoff") or {}).get("status")
            if us == "APPROVED":
                views_user_approved += 1
            elif vs == "PASS":
                views_awaiting_user += 1

    auditor_done = by_status["AUDITOR_VERIFIED"] + by_status["PIXEL_VERIFIED_CLOSED"]
    user_approved = by_status["USER_APPROVED"]
    open_like = by_status["OPEN"] + by_status["REGRESSION_OPEN"] + by_status["USER_REJECTED"]
    actionable_total = open_like + by_status["FIXED_UNVERIFIED"] + auditor_done + user_approved
    closed_pct = round(100.0 * (auditor_done + user_approved) / actionable_total, 1) if actionable_total > 0 else 100.0
    user_approved_pct = round(100.0 * user_approved / actionable_total, 1) if actionable_total > 0 else 0.0
    return {
        "models_total": len(models),
        "views_total": sum(view_counts.values()),
        "view_counts": view_counts,
        "views_awaiting_user": views_awaiting_user,
        "views_user_approved": views_user_approved,
        "awaiting_user_review_defects": auditor_done,
        "user_feedback_open_count": user_feedback_open,
        "actionable_defects_total": actionable_total,
        "closed_pct": closed_pct,
        "user_approved_pct": user_approved_pct,
        "by_status": by_status,
        "by_severity_open": by_severity_open,
        "by_cluster": by_cluster,
    }


def _find_model_view_image(model_dir: Path, view_key: str) -> Optional[str]:
    vdir = model_dir / "views"
    if not vdir.is_dir():
        return None
    vk = view_key.lower().strip()
    for cand in (
        vdir / f"pair_{vk}.png",
        vdir / f"pair_{vk}_MISSING.png",
        vdir / f"pair_{vk}_EXTRA.png",
    ):
        if cand.is_file():
            return str(cand.resolve())
    for p in sorted(vdir.glob("pair_*.png")):
        stem = p.stem.lower().replace("pair_", "").replace("_missing", "").replace("_extra", "")
        if stem == vk or vk.startswith(stem) or stem.startswith(vk):
            return str(p.resolve())
    return None


def update_live_status(
    conv_dir: Path,
    *,
    sprint: Optional[str] = None,
    iteration: Optional[int] = None,
    phase: Optional[str] = None,
    active_task: Optional[str] = None,
    progress_pct: Optional[int] = None,
    active_models: Optional[List[str]] = None,
    roadmap_updates: Optional[Dict[str, str]] = None,
    event_message: Optional[str] = None,
) -> Dict[str, Any]:
    status_path = conv_dir / "LIVE_STATUS.json"
    cur = _read_json(status_path, {}) or {}
    commit, branch = _git_short_head(REPO_ROOT)

    roadmap = cur.get("sprint_roadmap") or [dict(x) for x in DEFAULT_SPRINT_ROADMAP]
    if roadmap_updates:
        for item in roadmap:
            sid = item.get("id")
            if sid in roadmap_updates:
                item["status"] = roadmap_updates[sid]

    new_sprint = sprint if sprint is not None else cur.get("current_sprint", "Sprint C0")
    new_iter = iteration if iteration is not None else cur.get("current_iteration", 0)
    new_phase = phase if phase is not None else cur.get("phase", "IDLE")
    new_task = active_task if active_task is not None else cur.get("active_task", "待命中")
    new_prog = progress_pct if progress_pct is not None else cur.get("progress_pct", 0)
    new_models = active_models if active_models is not None else cur.get("active_models", [])

    events = list(cur.get("recent_events") or [])
    msg = event_message or new_task
    if msg:
        events.insert(0, {
            "ts": _now_display(),
            "sprint": new_sprint,
            "iteration": new_iter,
            "phase": new_phase,
            "message": msg,
        })
        events = events[:60]

    payload = {
        "current_sprint": new_sprint,
        "current_iteration": new_iter,
        "phase": new_phase,
        "active_task": new_task,
        "progress_pct": max(0, min(100, int(new_prog))),
        "active_models": new_models,
        "git_branch": branch,
        "git_commit": commit,
        "sprint_roadmap": roadmap,
        "recent_events": events,
        "updated_at": _now_iso(),
        "updated_display": _now_display(),
    }
    _atomic_write_json(status_path, payload)
    return payload


def _append_scoreboard(conv_dir: Path, entry: Dict[str, Any]) -> None:
    sb_path = conv_dir / "SCOREBOARD_HISTORY.jsonl"
    sb_path.parent.mkdir(parents=True, exist_ok=True)
    with sb_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _load_scoreboard_history(conv_dir: Path) -> List[Dict[str, Any]]:
    sb_path = conv_dir / "SCOREBOARD_HISTORY.jsonl"
    if not sb_path.is_file():
        return []
    rows: List[Dict[str, Any]] = []
    for line in sb_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    return rows


def _extract_model_metrics_from_packet(packet_path: Path) -> Dict[str, Any]:
    pkt = _read_json(packet_path, {}) or {}
    ret = pkt.get("retrieval") or {}
    rec = pkt.get("reconciliation_summary") or {}
    g14 = pkt.get("audit_9gate") or {}
    views = pkt.get("views") or {}
    return {
        "retrieval_diagnosis": ret.get("diagnosis") or "UNKNOWN",
        "gt_rank_label": ret.get("gt_rank_label") or "-",
        "top1_file": (ret.get("top_results") or [{}])[0].get("drawing_file", ""),
        "top1_sim": (ret.get("top_results") or [{}])[0].get("similarity", 0.0),
        "gt_total_dims": int(rec.get("gt_total_dims") or 0),
        "modelable_total_dims": int(rec.get("modelable_total_dims") or rec.get("gt_total_dims") or 0),
        "drawn_recall_pct": float(rec.get("drawn_recall_pct") or 0.0),
        "exact_view_recall_pct": float(rec.get("exact_view_recall_pct") or 0.0),
        "modelable_drawn_recall_pct": float(rec.get("modelable_drawn_recall_pct") or rec.get("drawn_recall_pct") or 0.0),
        "modelable_exact_view_recall_pct": float(rec.get("modelable_exact_view_recall_pct") or rec.get("exact_view_recall_pct") or 0.0),
        "gates_passed": bool(g14.get("passed")),
        "gates_passed_count": int(g14.get("gates_passed_count") or 0),
        "gates_total": int(g14.get("gates_total") or 14),
        "paper_scale_label": g14.get("paper_scale_label") or "-",
        "lti": int(g14.get("leader_text_hits") or 0),
        "dib": int(g14.get("dimensions_inside_body_count") or 0),
        "dt": int(g14.get("dimline_text_hit_count") or 0),
        "col": int(g14.get("collisions") or 0),
        "dxf_err": int(g14.get("audit_error_count") or 0),
        "missing_views": list(views.get("missing_views") or []),
        "extra_views": list(views.get("extra_views") or []),
    }


def _write_next_dispatch_brief(conv_dir: Path, ledger: Dict[str, Any]) -> Path:
    out_md = conv_dir / "NEXT_DISPATCH_BRIEF.md"
    summary = ledger.get("summary") or {}
    bs = summary.get("by_status") or {}
    lines: List[str] = [
        f"# V5.1 自主閉環下一輪派工簡報（更新：{ledger.get('updated_display')}）",
        "",
        f"- **總可行動缺陷**：`{summary.get('actionable_defects_total')}` · "
        f"**OPEN**：`{bs.get('OPEN', 0)}` · "
        f"**USER_REJECTED**：`{bs.get('USER_REJECTED', 0)}` · "
        f"**REGRESSION_OPEN**：`{bs.get('REGRESSION_OPEN', 0)}` · "
        f"**FIXED_UNVERIFIED**：`{bs.get('FIXED_UNVERIFIED', 0)}` · "
        f"**AUDITOR_VERIFIED(待使用者簽核)**：`{bs.get('AUDITOR_VERIFIED', 0) + bs.get('PIXEL_VERIFIED_CLOSED', 0)}` · "
        f"**USER_APPROVED**：`{bs.get('USER_APPROVED', 0)}` ({summary.get('closed_pct', 0)}%)",
        f"- **視圖分布**：`{summary.get('view_counts')}`",
        "",
    ]

    user_items = [
        d for d in (ledger.get("defects") or [])
        if d.get("status") in ("OPEN", "USER_REJECTED", "REGRESSION_OPEN")
        and (d.get("source") == "USER_FEEDBACK" or d.get("status") == "USER_REJECTED")
    ]
    if user_items:
        lines.append("## [最高優先級] 使用者個人修改建議與退回項目（必須以通用幾何原則優先修復）")
        lines.append("")
        for it in user_items:
            note_extra = f" | 退回理由: {it.get('user_note')}" if it.get("user_note") else ""
            lines.append(
                f"- `{it['defect_id']}` [{it['severity']}][{it['status']}] "
                f"`{it['model_id']}` / `{it['view_key']}` (`{it['cluster']}`): {it['description']}{note_extra}"
            )
        lines.append("")

    lines.extend([
        "## 按通用架構根因群組派工清單（禁止針對單一料號寫死特例）",
        "",
    ])

    by_cl: Dict[str, List[Dict[str, Any]]] = {}
    for d in ledger.get("defects") or []:
        if d.get("status") in ("OPEN", "REGRESSION_OPEN", "USER_REJECTED"):
            by_cl.setdefault(str(d.get("cluster") or "ANCHORING_POLARITY_14GATE"), []).append(d)

    for cl_key, cl_label in CLUSTER_LABELS.items():
        items = by_cl.get(cl_key) or []
        if not items:
            continue
        p0_cnt = sum(1 for x in items if x.get("severity") == "P0")
        lines.append(f"### `{cl_key}` — {cl_label}（OPEN={len(items)}｜P0={p0_cnt}）")
        lines.append("")
        for it in items:
            src_tag = "[USER]" if (it.get("source") == "USER_FEEDBACK" or it.get("status") == "USER_REJECTED") else ""
            lines.append(
                f"- `{it['defect_id']}` {src_tag}[{it['severity']}][{it['root_cause']}] "
                f"`{it['model_id']}` / `{it['view_key']}`: {it['description']}"
            )
        lines.append("")

    out_md.write_text("\n".join(lines), encoding="utf-8")
    return out_md


def record_user_review(
    conv_dir: Path,
    *,
    model_id: str,
    view_key: str,
    action: str,
    defect_id: Optional[str] = None,
    note: str = "",
    reviewer: str = "engineer",
) -> Dict[str, Any]:
    """Apply Human-in-the-Loop user approval or rejection onto DEFECT_LEDGER.json."""
    ledger_path = conv_dir / "DEFECT_LEDGER.json"
    ledger = _read_json(ledger_path)
    if not ledger:
        raise FileNotFoundError("DEFECT_LEDGER.json not found")
    models_map = ledger.get("models") or {}
    if model_id not in models_map:
        raise KeyError(f"Unknown model_id: {model_id}")

    m = models_map[model_id]
    defects: List[Dict[str, Any]] = ledger.get("defects") or []
    vk = str(view_key or "__FULL__").lower()
    now_disp = _now_display()
    note_clean = str(note or "").strip()
    changed = 0
    created_id: Optional[str] = None

    if action == "approve_defect":
        for d in defects:
            if d.get("defect_id") == defect_id:
                d["status"] = "USER_APPROVED"
                d["user_reviewer"] = reviewer
                d["user_reviewed_at"] = now_disp
                if note_clean:
                    d["user_note"] = note_clean
                changed += 1
                break
    elif action == "reject_defect":
        for d in defects:
            if d.get("defect_id") == defect_id:
                d["status"] = "USER_REJECTED"
                d["severity"] = "P0"
                d["user_reviewer"] = reviewer
                d["user_reviewed_at"] = now_disp
                if note_clean:
                    d["user_note"] = note_clean
                changed += 1
                break
    elif action == "approve_view":
        for vw in m.get("views") or []:
            if vk == "__full__" or str(vw.get("view_key") or "").lower() == vk:
                vw["user_signoff"] = {"status": "APPROVED", "by": reviewer, "at": now_disp, "note": note_clean}
        for d in defects:
            if d.get("model_id") == model_id and (vk == "__full__" or d.get("view_key") == vk):
                if d.get("status") in ("AUDITOR_VERIFIED", "PIXEL_VERIFIED_CLOSED"):
                    d["status"] = "USER_APPROVED"
                    d["user_reviewer"] = reviewer
                    d["user_reviewed_at"] = now_disp
                    if note_clean:
                        d["user_note"] = note_clean
                    changed += 1
    elif action == "reject_view":
        for vw in m.get("views") or []:
            if vk == "__full__" or str(vw.get("view_key") or "").lower() == vk:
                vw["user_signoff"] = {"status": "REJECTED", "by": reviewer, "at": now_disp, "note": note_clean}
        desc = note_clean or f"使用者退回視圖 {vk.upper()}，請重新檢查並修正"
        fb = add_user_feedback_defect(
            conv_dir,
            model_id=model_id,
            view_key="front" if vk == "__full__" else vk,
            severity="P0",
            description=desc,
            reviewer=reviewer,
            status_override="USER_REJECTED",
            _ledger_in=ledger,
        )
        created_id = fb["defect_id"]
        changed += 1
    else:
        raise ValueError(f"Unsupported review action: {action}")

    ledger["summary"] = _compute_ledger_summary(defects, models_map)
    ledger["updated_at"] = _now_iso()
    ledger["updated_display"] = now_disp
    _atomic_write_json(ledger_path, ledger)
    _write_next_dispatch_brief(conv_dir, ledger)

    # Append audit trail
    fb_log = conv_dir / "USER_FEEDBACK.jsonl"
    with fb_log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "ts": now_disp,
            "type": "REVIEW",
            "action": action,
            "model_id": model_id,
            "view_key": vk,
            "defect_id": defect_id or created_id,
            "note": note_clean,
            "reviewer": reviewer,
        }, ensure_ascii=False) + "\n")

    update_live_status(
        conv_dir,
        event_message=f"使用者簽核 [{action}] {model_id}/{vk.upper()}" + (f"：{note_clean[:80]}" if note_clean else ""),
    )
    return {"ok": True, "action": action, "changed": changed, "created_defect_id": created_id, "summary": ledger["summary"]}


def add_user_feedback_defect(
    conv_dir: Path,
    *,
    model_id: str,
    view_key: str,
    severity: str = "P0",
    description: str,
    reviewer: str = "engineer",
    status_override: str = "OPEN",
    _ledger_in: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Inject a user-authored modification suggestion directly into DEFECT_LEDGER.json."""
    ledger_path = conv_dir / "DEFECT_LEDGER.json"
    ledger = _ledger_in if _ledger_in is not None else _read_json(ledger_path)
    if not ledger:
        raise FileNotFoundError("DEFECT_LEDGER.json not found")
    models_map = ledger.get("models") or {}
    if model_id not in models_map:
        raise KeyError(f"Unknown model_id: {model_id}")

    desc_clean = str(description or "").strip()
    if not desc_clean:
        raise ValueError("Feedback description cannot be empty")
    sev = str(severity or "P0").upper()
    if sev not in ("P0", "P1", "P2"):
        sev = "P0"

    m = models_map[model_id]
    vk = str(view_key or "front").lower()
    if vk == "__full__":
        vk = "full"
    cur_iter = int(ledger.get("current_iteration") or 0)
    now_disp = _now_display()
    cl = _classify_defect_cluster(desc_clean, vk, "FAIL", "B")
    prefix = model_id.split("_")[0][:4].upper()
    sig_hex = hashlib.sha1(f"USER|{model_id}|{vk}|{desc_clean}|{time.time()}".encode("utf-8")).hexdigest()[:6].upper()
    did = f"U-{prefix}-{re.sub(r'[^A-Za-z0-9]+', '', vk.upper())[:6]}-{sig_hex}"

    rec = {
        "defect_id": did,
        "source": "USER_FEEDBACK",
        "model_id": model_id,
        "category": m.get("category") or model_id,
        "view_key": vk,
        "view_label": vk.upper(),
        "severity": sev,
        "root_cause": "USER",
        "cluster": cl,
        "description": f"[使用者建議] {desc_clean}",
        "signature": _normalize_text_signature(desc_clean),
        "status": status_override,
        "first_seen_iter": cur_iter,
        "last_seen_iter": cur_iter,
        "closed_iter": None,
        "closed_by": None,
        "user_reviewer": reviewer,
        "user_reviewed_at": now_disp,
        "user_note": desc_clean,
    }
    ledger.setdefault("defects", []).insert(0, rec)

    if _ledger_in is None:
        ledger["summary"] = _compute_ledger_summary(ledger["defects"], models_map)
        ledger["updated_at"] = _now_iso()
        ledger["updated_display"] = now_disp
        _atomic_write_json(ledger_path, ledger)
        _write_next_dispatch_brief(conv_dir, ledger)

        fb_log = conv_dir / "USER_FEEDBACK.jsonl"
        with fb_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "ts": now_disp,
                "type": "FEEDBACK",
                "defect_id": did,
                "model_id": model_id,
                "view_key": vk,
                "severity": sev,
                "cluster": cl,
                "description": desc_clean,
                "reviewer": reviewer,
            }, ensure_ascii=False) + "\n")

        update_live_status(
            conv_dir,
            event_message=f"收到使用者個人修改建議 [{did}][{sev}] {model_id}/{vk.upper()}：{desc_clean[:80]}",
        )
    return rec


def cmd_init_ledger(args: argparse.Namespace) -> int:
    conv_dir = Path(args.convergence_dir).resolve()
    conv_dir.mkdir(parents=True, exist_ok=True)
    baseline_dir = Path(args.baseline_dir).resolve()
    manifest_path = Path(args.manifest).resolve() if args.manifest else (baseline_dir / "manifest_14.json")
    verdicts_path = Path(args.verdicts).resolve() if args.verdicts else (baseline_dir / "auditor_verdicts_14.json")

    manifest = _read_json(manifest_path, []) or []
    verdicts = _read_json(verdicts_path, {}) or {}
    if not manifest or not verdicts:
        print(f"[ERROR] Missing manifest ({manifest_path}) or verdicts ({verdicts_path})", file=sys.stderr)
        return 1

    commit, branch = _git_short_head(REPO_ROOT)
    models_map: Dict[str, Any] = {}
    defects: List[Dict[str, Any]] = []
    per_model_sb: Dict[str, Any] = {}

    for m in manifest:
        mid = str(m["id"])
        cat = str(m.get("category") or mid)
        is_blind = "BLIND" in mid.upper()
        is_anchor = mid in ANCHOR_MODEL_IDS
        v_obj = verdicts.get(mid) or {}
        mdir = baseline_dir / mid
        pkt_path = mdir / "audit_packet.json"
        metrics = _extract_model_metrics_from_packet(pkt_path) if pkt_path.is_file() else {}
        per_model_sb[mid] = metrics

        full_cmp = mdir / "00_full_gen_vs_gt.png"
        gt_full = mdir / "gt_full_vector.png"
        gen_full = mdir / "gen_full_300dpi.png"

        views_out: List[Dict[str, Any]] = []
        for vw in v_obj.get("views") or []:
            vk = str(vw.get("view_key") or "unknown").lower()
            vst = str(vw.get("status") or "WARN").upper()
            vrc = str(vw.get("root_cause") or "-")
            pair_img = _find_model_view_image(mdir, vk)

            view_defect_ids: List[str] = []
            for raw_def in vw.get("defects") or []:
                sev, rc = _parse_defect_tags(raw_def, vst, vrc)
                cl = _classify_defect_cluster(raw_def, vk, vst, rc)
                did = _make_defect_id(mid, vk, raw_def)
                st = "UNMODELED_IN_3D" if cl == "UNMODELED_3D_DISCLOSED" else "OPEN"
                defects.append({
                    "defect_id": did,
                    "model_id": mid,
                    "category": cat,
                    "view_key": vk,
                    "view_label": str(vw.get("view_label") or vk.upper()),
                    "severity": sev,
                    "root_cause": rc,
                    "cluster": cl,
                    "description": str(raw_def),
                    "signature": _normalize_text_signature(raw_def),
                    "status": st,
                    "first_seen_iter": 0,
                    "last_seen_iter": 0,
                    "closed_iter": None,
                    "closed_by": None,
                })
                view_defect_ids.append(did)

            views_out.append({
                "view_key": vk,
                "view_label": str(vw.get("view_label") or vk.upper()),
                "status": vst,
                "polarity_status": str(vw.get("polarity_status") or ""),
                "hits_label": str(vw.get("hits_label") or ""),
                "root_cause": vrc,
                "verdict_summary": str(vw.get("verdict_summary") or ""),
                "ok_points": list(vw.get("ok_points") or []),
                "defects": list(vw.get("defects") or []),
                "defect_ids": view_defect_ids,
                "baseline_pair_png": pair_img,
                "latest_pair_png": pair_img,
            })

        models_map[mid] = {
            "id": mid,
            "category": cat,
            "step": str(m.get("step") or ""),
            "gt_dxf": str(m.get("gt_dxf") or ""),
            "is_blind": is_blind,
            "is_anchor": is_anchor,
            "overall_verdict": str(v_obj.get("overall_verdict") or "FAIL").upper(),
            "pixel_recall_label": str(v_obj.get("pixel_recall_label") or ""),
            "executive_summary": str(v_obj.get("executive_summary") or ""),
            "metrics": metrics,
            "baseline_metrics": dict(metrics),
            "baseline_full_png": str(full_cmp.resolve()) if full_cmp.is_file() else None,
            "latest_full_png": str(full_cmp.resolve()) if full_cmp.is_file() else None,
            "gt_full_png": str(gt_full.resolve()) if gt_full.is_file() else None,
            "latest_gen_png": str(gen_full.resolve()) if gen_full.is_file() else None,
            "views": views_out,
        }

    summary = _compute_ledger_summary(defects, models_map)
    ledger = {
        "schema_version": "1.0",
        "baseline_commit": "eead83f",
        "active_branch": branch,
        "active_commit": commit,
        "baseline_dir": str(baseline_dir),
        "manifest_path": str(manifest_path),
        "current_iteration": 0,
        "updated_at": _now_iso(),
        "updated_display": _now_display(),
        "summary": summary,
        "models": models_map,
        "defects": defects,
    }
    _atomic_write_json(conv_dir / "DEFECT_LEDGER.json", ledger)
    _write_next_dispatch_brief(conv_dir, ledger)

    # Seed Iteration-0 baseline scoreboard (replace if re-initializing)
    sb_path = conv_dir / "SCOREBOARD_HISTORY.jsonl"
    db_models = [k for k, v in models_map.items() if not v["is_blind"]]
    top1_hits = sum(1 for k in db_models if per_model_sb.get(k, {}).get("retrieval_diagnosis") == "HIT_TOP1")
    recalls_full = [per_model_sb[k]["drawn_recall_pct"] for k in per_model_sb if per_model_sb[k].get("gt_total_dims", 0) > 0]
    recalls_mod = [per_model_sb[k]["modelable_drawn_recall_pct"] for k in per_model_sb if per_model_sb[k].get("modelable_total_dims", 0) > 0]
    g14_pass = sum(1 for k in per_model_sb if per_model_sb[k].get("gates_passed"))

    sb_entry = {
        "run_id": "iter_00_v5_0_baseline",
        "timestamp": _now_iso(),
        "display_time": _now_display(),
        "sprint": "V5.0 Baseline",
        "iteration": 0,
        "git_commit": "eead83f",
        "subset": "all14",
        "generality_gate_passed": True,
        "models_evaluated": len(models_map),
        "db_top1_hits": top1_hits,
        "db_total": len(db_models),
        "avg_full_recall_pct": round(sum(recalls_full) / max(len(recalls_full), 1), 1),
        "avg_modelable_recall_pct": round(sum(recalls_mod) / max(len(recalls_mod), 1), 1),
        "gates_14_pass_count": g14_pass,
        "gates_14_total_models": len(models_map),
        "open_defects_p0": summary["by_severity_open"].get("P0", 0),
        "open_defects_total": summary["by_status"]["OPEN"] + summary["by_status"]["REGRESSION_OPEN"],
        "closed_defects_total": summary["by_status"]["PIXEL_VERIFIED_CLOSED"],
        "regression_detected": False,
        "regression_details": [],
        "per_model": per_model_sb,
    }
    sb_path.write_text(json.dumps(sb_entry, ensure_ascii=False) + "\n", encoding="utf-8")

    update_live_status(
        conv_dir,
        sprint="Sprint C0",
        iteration=0,
        phase="INFRA_SETUP",
        active_task=f"已匯入 V5.0 基線帳本（14 類別 / {summary['views_total']} 視圖 / {summary['actionable_defects_total']} 筆可行動缺陷）",
        progress_pct=65,
        active_models=[],
        roadmap_updates={"C0": "in_progress"},
    )
    print(
        f"[INIT LEDGER OK] models={summary['models_total']} views={summary['views_total']} "
        f"actionable_defects={summary['actionable_defects_total']} (P0={summary['by_severity_open']['P0']}) "
        f"unmodeled_3d={summary['by_status']['UNMODELED_IN_3D']} -> {conv_dir / 'DEFECT_LEDGER.json'}"
    )
    return 0


def cmd_set_status(args: argparse.Namespace) -> int:
    conv_dir = Path(args.convergence_dir).resolve()
    roadmap_updates = json.loads(args.roadmap_json) if args.roadmap_json else None
    models = [x.strip() for x in args.models.split(",") if x.strip()] if args.models else None
    st = update_live_status(
        conv_dir,
        sprint=args.sprint,
        iteration=args.iter,
        phase=args.phase,
        active_task=args.task,
        progress_pct=args.progress,
        active_models=models,
        roadmap_updates=roadmap_updates,
        event_message=args.event or args.task,
    )
    print(f"[LIVE STATUS UPDATED] {st['current_sprint']} iter={st['current_iteration']} phase={st['phase']} ({st['progress_pct']}%)")
    return 0


def cmd_mark_fixed(args: argparse.Namespace) -> int:
    conv_dir = Path(args.convergence_dir).resolve()
    ledger_path = conv_dir / "DEFECT_LEDGER.json"
    ledger = _read_json(ledger_path)
    if not ledger:
        print("[ERROR] DEFECT_LEDGER.json not found. Run init-ledger first.", file=sys.stderr)
        return 1
    target_ids = {x.strip() for x in (args.defect_ids or "").split(",") if x.strip()}
    target_cluster = (args.cluster or "").strip()
    changed = 0
    for d in ledger.get("defects") or []:
        if d.get("status") not in ("OPEN", "REGRESSION_OPEN"):
            continue
        if (target_ids and d["defect_id"] in target_ids) or (target_cluster and d["cluster"] == target_cluster):
            d["status"] = "FIXED_UNVERIFIED"
            changed += 1
    ledger["summary"] = _compute_ledger_summary(ledger["defects"], ledger["models"])
    ledger["updated_at"] = _now_iso()
    ledger["updated_display"] = _now_display()
    _atomic_write_json(ledger_path, ledger)
    update_live_status(
        conv_dir,
        phase="VERIFYING",
        active_task=f"已標記 {changed} 筆缺陷為 FIXED_UNVERIFIED，等待獨立像素 Auditor 複審關單",
    )
    print(f"[MARK FIXED] transitioned={changed} defects to FIXED_UNVERIFIED (awaiting independent pixel audit)")
    return 0


def cmd_run_eval(args: argparse.Namespace) -> int:
    conv_dir = Path(args.convergence_dir).resolve()
    ledger_path = conv_dir / "DEFECT_LEDGER.json"
    ledger = _read_json(ledger_path)
    if not ledger:
        print("[ERROR] DEFECT_LEDGER.json not found. Run init-ledger first.", file=sys.stderr)
        return 1

    # 1. Mandatory generality AST invariant gate before running eval
    gen_cmd = [sys.executable, str(REPO_ROOT / "tools" / "check_generality_invariants.py"), "--json"]
    gen_proc = subprocess.run(gen_cmd, cwd=str(REPO_ROOT), capture_output=True, text=True)
    gen_passed = gen_proc.returncode == 0
    if not gen_passed and not args.allow_generality_fail:
        print("[BLOCKED] Generality invariant gate FAILED! Fix hardcoded logic before eval:", file=sys.stderr)
        print(gen_proc.stdout, file=sys.stderr)
        update_live_status(
            conv_dir,
            sprint=args.sprint,
            iteration=args.iter,
            phase="CODING",
            active_task="通用性 AST 防寫死閘門未通過，已攔截本次評估",
        )
        return 2

    all_models = ledger.get("models") or {}
    if args.models:
        target_ids = [x.strip() for x in args.models.split(",") if x.strip() in all_models]
    elif args.subset == "anchors":
        target_ids = [mid for mid in all_models if mid in ANCHOR_MODEL_IDS]
    elif args.subset == "blind3":
        target_ids = [mid for mid, m in all_models.items() if m.get("is_blind")]
    elif args.subset == "dev":
        target_ids = [mid for mid, m in all_models.items() if not m.get("is_blind")]
    else:
        target_ids = list(all_models.keys())

    if not target_ids:
        print("[ERROR] No matching target models to evaluate.", file=sys.stderr)
        return 1

    run_id = f"iter_{args.iter:02d}_{re.sub(r'[^A-Za-z0-9]+', '_', args.sprint).strip('_').lower()}_{int(time.time())}"
    run_dir = conv_dir / "iter_runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    audit_script = _resolve_audit_packet_script(REPO_ROOT)

    hist_db = Path(args.db_path).resolve() if args.db_path else DEFAULT_HIST_DB
    personal_db = Path(args.personal_db_path).resolve() if args.personal_db_path else DEFAULT_PERSONAL_DB

    update_live_status(
        conv_dir,
        sprint=args.sprint,
        iteration=args.iter,
        phase="EVALUATING",
        active_task=f"啟動 {args.mode} 預設模式評估：{len(target_ids)} 顆模型 ({args.subset})",
        progress_pct=5,
        active_models=target_ids,
    )

    per_model_new: Dict[str, Any] = {}
    for idx, mid in enumerate(target_ids, 1):
        m = all_models[mid]
        pct = int(round(10 + 80.0 * (idx - 1) / max(len(target_ids), 1)))
        update_live_status(
            conv_dir,
            sprint=args.sprint,
            iteration=args.iter,
            phase="EVALUATING",
            active_task=f"[{idx}/{len(target_ids)}] 正在產圖與 14-Gate 對帳：{mid}",
            progress_pct=pct,
            active_models=[mid],
        )
        m_out = run_dir / mid
        cmd = [
            sys.executable,
            str(audit_script),
            "--repo-root", str(REPO_ROOT),
            "--step", m["step"],
            "--gt-dxf", m["gt_dxf"],
            "--db-path", str(hist_db),
            "--personal-db-path", str(personal_db),
            "--out-dir", str(m_out),
            "--model-id", mid,
            "--mode", args.mode,
            "--dpi", str(args.dpi),
        ]
        proc = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True)
        pkt_path = m_out / "audit_packet.json"
        if proc.returncode != 0 or not pkt_path.is_file():
            per_model_new[mid] = {"error": (proc.stderr or proc.stdout or "packet_failed")[-500:]}
            continue
        metrics = _extract_model_metrics_from_packet(pkt_path)
        per_model_new[mid] = metrics

        # Refresh latest image pointers in ledger so live UI immediately shows the newest renders!
        m["metrics"] = metrics
        full_p = m_out / "00_full_gen_vs_gt.png"
        gen_p = m_out / "gen_full_300dpi.png"
        if full_p.is_file():
            m["latest_full_png"] = str(full_p.resolve())
        if gen_p.is_file():
            m["latest_gen_png"] = str(gen_p.resolve())
        for vw in m.get("views") or []:
            np = _find_model_view_image(m_out, vw["view_key"])
            if np:
                vw["latest_pair_png"] = np
        _atomic_write_json(ledger_path, ledger)

    # Compute regression check against previous scoreboard snapshot
    history = _load_scoreboard_history(conv_dir)
    prev_per_model = (history[-1].get("per_model") or {}) if history else {}
    regressions: List[str] = []
    for mid, cur_m in per_model_new.items():
        if cur_m.get("error"):
            regressions.append(f"{mid}: EVAL_ERROR ({cur_m['error'][:120]})")
            continue
        prev_m = prev_per_model.get(mid)
        if not prev_m:
            continue
        if prev_m.get("retrieval_diagnosis") == "HIT_TOP1" and cur_m.get("retrieval_diagnosis") != "HIT_TOP1":
            regressions.append(f"{mid}: Top-1 retrieval regressed ({prev_m.get('retrieval_diagnosis')} -> {cur_m.get('retrieval_diagnosis')})")
        if mid in ANCHOR_MODEL_IDS:
            if prev_m.get("gates_passed") and not cur_m.get("gates_passed"):
                regressions.append(f"{mid} [ANCHOR]: 14-Gate regressed PASS -> FAIL")
            if float(cur_m.get("modelable_drawn_recall_pct", 0.0)) + 2.0 < float(prev_m.get("modelable_drawn_recall_pct", 0.0)):
                regressions.append(
                    f"{mid} [ANCHOR]: modelable recall regressed "
                    f"{prev_m.get('modelable_drawn_recall_pct')}% -> {cur_m.get('modelable_drawn_recall_pct')}%"
                )

    # Merge into full per_model view (carry forward untouched models from previous snapshot)
    merged_pm = dict(prev_per_model)
    merged_pm.update(per_model_new)
    db_models = [k for k, v in all_models.items() if not v.get("is_blind")]
    top1_hits = sum(1 for k in db_models if merged_pm.get(k, {}).get("retrieval_diagnosis") == "HIT_TOP1")
    recalls_full = [merged_pm[k]["drawn_recall_pct"] for k in merged_pm if merged_pm[k].get("gt_total_dims", 0) > 0]
    recalls_mod = [merged_pm[k]["modelable_drawn_recall_pct"] for k in merged_pm if merged_pm[k].get("modelable_total_dims", 0) > 0]
    g14_pass = sum(1 for k in merged_pm if merged_pm[k].get("gates_passed"))

    commit, branch = _git_short_head(REPO_ROOT)
    summary = ledger.get("summary") or {}
    sb_entry = {
        "run_id": run_id,
        "run_dir": str(run_dir),
        "timestamp": _now_iso(),
        "display_time": _now_display(),
        "sprint": args.sprint,
        "iteration": args.iter,
        "git_commit": commit,
        "subset": args.subset,
        "generality_gate_passed": gen_passed,
        "models_evaluated": len(target_ids),
        "db_top1_hits": top1_hits,
        "db_total": len(db_models),
        "avg_full_recall_pct": round(sum(recalls_full) / max(len(recalls_full), 1), 1),
        "avg_modelable_recall_pct": round(sum(recalls_mod) / max(len(recalls_mod), 1), 1),
        "gates_14_pass_count": g14_pass,
        "gates_14_total_models": len(all_models),
        "open_defects_p0": summary.get("by_severity_open", {}).get("P0", 0),
        "open_defects_total": summary.get("by_status", {}).get("OPEN", 0) + summary.get("by_status", {}).get("REGRESSION_OPEN", 0),
        "closed_defects_total": summary.get("by_status", {}).get("PIXEL_VERIFIED_CLOSED", 0),
        "regression_detected": len(regressions) > 0,
        "regression_details": regressions,
        "per_model": merged_pm,
    }
    _append_scoreboard(conv_dir, sb_entry)
    _atomic_write_json(run_dir / "eval_summary.json", sb_entry)

    ledger["current_iteration"] = args.iter
    ledger["active_branch"] = branch
    ledger["active_commit"] = commit
    ledger["updated_at"] = _now_iso()
    ledger["updated_display"] = _now_display()
    _atomic_write_json(ledger_path, ledger)

    update_live_status(
        conv_dir,
        sprint=args.sprint,
        iteration=args.iter,
        phase="AUDITING" if not regressions else "CODING",
        active_task=(
            f"評估完成 ({run_id})：模型={len(target_ids)} · 3D可建模均召回={sb_entry['avg_modelable_recall_pct']}% · "
            f"14-Gate={g14_pass}/{len(all_models)} · 回歸={len(regressions)}"
        ),
        progress_pct=100,
        active_models=[],
    )
    print(
        f"[EVAL COMPLETE] {run_id} | top1={top1_hits}/{len(db_models)} | "
        f"modelable_recall={sb_entry['avg_modelable_recall_pct']}% | 14gate={g14_pass}/{len(all_models)} | "
        f"regressions={len(regressions)}"
    )
    if regressions:
        for r in regressions:
            print(f"  [REGRESSION] {r}")
        return 3
    return 0


def cmd_update_ledger(args: argparse.Namespace) -> int:
    conv_dir = Path(args.convergence_dir).resolve()
    ledger_path = conv_dir / "DEFECT_LEDGER.json"
    ledger = _read_json(ledger_path)
    if not ledger:
        print("[ERROR] DEFECT_LEDGER.json not found.", file=sys.stderr)
        return 1
    new_verdicts = _read_json(Path(args.verdicts).resolve())
    if not new_verdicts:
        print(f"[ERROR] Cannot read verdicts JSON: {args.verdicts}", file=sys.stderr)
        return 1

    run_dir = Path(args.run_dir).resolve() if args.run_dir else None
    defects: List[Dict[str, Any]] = ledger.get("defects") or []
    models_map: Dict[str, Any] = ledger.get("models") or {}

    closed_cnt = 0
    reopened_cnt = 0
    new_reg_cnt = 0

    for mid, v_obj in new_verdicts.items():
        if mid not in models_map:
            continue
        m = models_map[mid]
        m["overall_verdict"] = str(v_obj.get("overall_verdict") or m["overall_verdict"]).upper()
        if v_obj.get("pixel_recall_label"):
            m["pixel_recall_label"] = str(v_obj["pixel_recall_label"])
        if v_obj.get("executive_summary"):
            m["executive_summary"] = str(v_obj["executive_summary"])

        mdir = (run_dir / mid) if run_dir else None
        if mdir and (mdir / "00_full_gen_vs_gt.png").is_file():
            m["latest_full_png"] = str((mdir / "00_full_gen_vs_gt.png").resolve())

        prev_views_by_key = {str(v["view_key"]).lower(): v for v in m.get("views") or []}
        updated_views: List[Dict[str, Any]] = []

        audited_view_keys: set[str] = set()
        for vw in v_obj.get("views") or []:
            vk = str(vw.get("view_key") or "unknown").lower()
            audited_view_keys.add(vk)
            vst = str(vw.get("status") or "WARN").upper()
            vrc = str(vw.get("root_cause") or "-")
            prev_vw = prev_views_by_key.get(vk) or {}
            latest_pair = _find_model_view_image(mdir, vk) if mdir else prev_vw.get("latest_pair_png")

            new_sigs: Dict[str, str] = {}
            for raw_def in vw.get("defects") or []:
                new_sigs[_normalize_text_signature(raw_def)] = str(raw_def)

            # Explicit per-user-feedback verification map (optional: {defect_id: "VERIFIED_FIXED" | "STILL_OPEN"})
            uf_checks: Dict[str, str] = {}
            for ck_src in (v_obj.get("user_feedback_checks"), vw.get("user_feedback_checks")):
                if isinstance(ck_src, dict):
                    for k_id, k_st in ck_src.items():
                        uf_checks[str(k_id)] = str(k_st).upper()

            # Reconcile existing defects for (mid, vk)
            existing_for_view = [d for d in defects if d["model_id"] == mid and d["view_key"] == vk]
            matched_new_sigs: set[str] = set()
            for d in existing_for_view:
                if d["status"] in ("UNMODELED_IN_3D", "USER_APPROVED", "SUPERSEDED"):
                    continue
                is_user_item = (
                    d.get("source") == "USER_FEEDBACK"
                    or d.get("root_cause") == "USER"
                    or str(d.get("defect_id") or "").startswith("U-")
                )
                if is_user_item:
                    # NEVER auto-close user-authored feedback via string matching!
                    # Only advance to AUDITOR_VERIFIED (awaiting user sign-off) when Auditor explicitly checked its ID.
                    chk = uf_checks.get(str(d.get("defect_id") or ""))
                    if chk == "VERIFIED_FIXED":
                        if d["status"] in ("OPEN", "FIXED_UNVERIFIED", "REGRESSION_OPEN", "USER_REJECTED"):
                            d["status"] = "AUDITOR_VERIFIED"
                            d["closed_iter"] = args.iter
                            d["closed_by"] = f"cad-drawing-auditor-v2@iter_{args.iter:02d}"
                            closed_cnt += 1
                    elif chk == "STILL_OPEN":
                        d["last_seen_iter"] = args.iter
                        if d["status"] in ("AUDITOR_VERIFIED", "PIXEL_VERIFIED_CLOSED"):
                            d["status"] = "REGRESSION_OPEN"
                            reopened_cnt += 1
                    continue

                sig = d.get("signature") or _normalize_text_signature(d.get("description", ""))
                still_present = (vst != "PASS") and any(
                    sig[:32] in ns or ns[:32] in sig for ns in new_sigs.keys()
                )
                if still_present:
                    for ns in new_sigs.keys():
                        if sig[:32] in ns or ns[:32] in sig:
                            matched_new_sigs.add(ns)
                            break
                    d["last_seen_iter"] = args.iter
                    if d["status"] in ("AUDITOR_VERIFIED", "PIXEL_VERIFIED_CLOSED"):
                        d["status"] = "REGRESSION_OPEN"
                        reopened_cnt += 1
                    elif d["status"] == "FIXED_UNVERIFIED":
                        d["status"] = "OPEN"
                else:
                    if d["status"] in ("OPEN", "FIXED_UNVERIFIED", "REGRESSION_OPEN", "USER_REJECTED"):
                        if vst == "PASS" or not new_sigs:
                            d["status"] = "AUDITOR_VERIFIED"
                            d["closed_iter"] = args.iter
                            d["closed_by"] = f"cad-drawing-auditor-v2@iter_{args.iter:02d}"
                            closed_cnt += 1
                        else:
                            # View still FAIL/WARN and Auditor rephrased defects: mark superseded, NOT closed!
                            d["status"] = "SUPERSEDED"
                            d["closed_iter"] = args.iter
                            d["closed_by"] = f"superseded@iter_{args.iter:02d}"

            # Add newly discovered defects
            view_dids: List[str] = [d["defect_id"] for d in existing_for_view if d["status"] != "PIXEL_VERIFIED_CLOSED"]
            for ns, raw_def in new_sigs.items():
                if ns in matched_new_sigs:
                    continue
                sev, rc = _parse_defect_tags(raw_def, vst, vrc)
                cl = _classify_defect_cluster(raw_def, vk, vst, rc)
                did = _make_defect_id(mid, vk, raw_def)
                st = (
                    "UNMODELED_IN_3D"
                    if cl == "UNMODELED_3D_DISCLOSED"
                    else ("REGRESSION_OPEN" if prev_vw.get("status") == "PASS" else "OPEN")
                )
                if st == "REGRESSION_OPEN":
                    new_reg_cnt += 1
                defects.append({
                    "defect_id": did,
                    "model_id": mid,
                    "category": m["category"],
                    "view_key": vk,
                    "view_label": str(vw.get("view_label") or vk.upper()),
                    "severity": sev,
                    "root_cause": rc,
                    "cluster": cl,
                    "description": raw_def,
                    "signature": ns,
                    "status": st,
                    "first_seen_iter": args.iter,
                    "last_seen_iter": args.iter,
                    "closed_iter": None,
                    "closed_by": None,
                })
                view_dids.append(did)

            updated_views.append({
                "view_key": vk,
                "view_label": str(vw.get("view_label") or prev_vw.get("view_label") or vk.upper()),
                "status": vst,
                "polarity_status": str(vw.get("polarity_status") or ""),
                "hits_label": str(vw.get("hits_label") or ""),
                "root_cause": vrc,
                "verdict_summary": str(vw.get("verdict_summary") or ""),
                "ok_points": list(vw.get("ok_points") or []),
                "defects": list(vw.get("defects") or []),
                "defect_ids": view_dids,
                "baseline_pair_png": prev_vw.get("baseline_pair_png"),
                "latest_pair_png": latest_pair,
            })

        # Keep untouched views if partial view audit
        for vk, prev_vw in prev_views_by_key.items():
            if vk not in audited_view_keys:
                updated_views.append(prev_vw)
        m["views"] = updated_views

    commit, branch = _git_short_head(REPO_ROOT)
    ledger["defects"] = defects
    ledger["models"] = models_map
    ledger["current_iteration"] = args.iter
    ledger["active_commit"] = commit
    ledger["active_branch"] = branch
    ledger["updated_at"] = _now_iso()
    ledger["updated_display"] = _now_display()
    ledger["summary"] = _compute_ledger_summary(defects, models_map)
    _atomic_write_json(ledger_path, ledger)
    brief_path = _write_next_dispatch_brief(conv_dir, ledger)

    update_live_status(
        conv_dir,
        sprint=args.sprint,
        iteration=args.iter,
        phase="CHECKPOINT_READY",
        active_task=(
            f"獨立像素 Auditor 複審入帳：關單={closed_cnt} · 重開/新回歸={reopened_cnt + new_reg_cnt} · "
            f"總進度={ledger['summary']['closed_pct']}%"
        ),
        progress_pct=100,
    )
    print(
        f"[LEDGER UPDATED] iter={args.iter} closed={closed_cnt} reopened={reopened_cnt} "
        f"new_regressions={new_reg_cnt} total_closed_pct={ledger['summary']['closed_pct']}% "
        f"brief={brief_path}"
    )
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="V5.1 Autonomous Auditor Convergence Workbench")
    ap.add_argument("--convergence-dir", default=str(DEFAULT_CONVERGENCE_DIR))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init-ledger", help="Initialize DEFECT_LEDGER.json from V5.0 baseline")
    p_init.add_argument("--baseline-dir", default=str(DEFAULT_BASELINE_DIR))
    p_init.add_argument("--manifest", default="")
    p_init.add_argument("--verdicts", default="")
    p_init.set_defaults(func=cmd_init_ledger)

    p_st = sub.add_parser("set-status", help="Update LIVE_STATUS.json for real-time web monitor")
    p_st.add_argument("--sprint", default=None)
    p_st.add_argument("--iter", type=int, default=None)
    p_st.add_argument("--phase", default=None)
    p_st.add_argument("--task", required=True)
    p_st.add_argument("--event", default=None)
    p_st.add_argument("--progress", type=int, default=None)
    p_st.add_argument("--models", default=None)
    p_st.add_argument("--roadmap-json", default=None)
    p_st.set_defaults(func=cmd_set_status)

    p_mf = sub.add_parser("mark-fixed", help="Transition OPEN defects to FIXED_UNVERIFIED")
    p_mf.add_argument("--defect-ids", default="")
    p_mf.add_argument("--cluster", default="")
    p_mf.set_defaults(func=cmd_mark_fixed)

    p_ev = sub.add_parser("run-eval", help="Run generality gate + real_top1 eval + regression check")
    p_ev.add_argument("--subset", choices=("all14", "anchors", "dev", "blind3", "custom"), default="all14")
    p_ev.add_argument("--models", default="")
    p_ev.add_argument("--sprint", required=True)
    p_ev.add_argument("--iter", type=int, required=True)
    p_ev.add_argument("--mode", choices=("real_top1", "oracle_gt"), default="real_top1")
    p_ev.add_argument("--db-path", default="")
    p_ev.add_argument("--personal-db-path", default="")
    p_ev.add_argument("--dpi", type=int, default=300)
    p_ev.add_argument("--allow-generality-fail", action="store_true")
    p_ev.set_defaults(func=cmd_run_eval)

    p_up = sub.add_parser("update-ledger", help="Merge fresh independent cad-drawing-auditor v2.0 verdicts")
    p_up.add_argument("--verdicts", required=True)
    p_up.add_argument("--sprint", required=True)
    p_up.add_argument("--iter", type=int, required=True)
    p_up.add_argument("--run-dir", default="")
    p_up.set_defaults(func=cmd_update_ledger)

    args = ap.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
