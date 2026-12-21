"""Unit tests for Sprint C0: V5.1 autonomous convergence workbench, AST generality gate,
Hungarian CAD audit matcher, and live lab monitor endpoints.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import check_generality_invariants as gen_gate
from tools import v5_convergence_workbench as wb


def test_generality_gate_passes_on_live_engine():
    res = gen_gate.run_generality_audit(REPO_ROOT, check_legacy=True, legacy_base_ref="HEAD")
    assert res["passed"], f"Unexpected generality gate findings: {res['findings']}"
    assert res["files_scanned"] >= 20


def test_generality_gate_catches_hardcoded_part_and_ignores_docstrings(tmp_path: Path):
    good = tmp_path / "good_mod.py"
    good.write_text(
        '"""Example: verified against 1AC085000H and 2DM391070H."""\n'
        "def solve(x):\n"
        '    """Docstring mentioning D:\\\\School\\\\test is ignored."""\n'
        "    return x + 1\n",
        encoding="utf-8",
    )
    assert gen_gate.scan_python_file(good, tmp_path) == []

    bad_part = tmp_path / "bad_part.py"
    bad_part.write_text(
        'def hack(name):\n    if "1AC085000H" in name:\n        return [0, -12.05, 0]\n    return None\n',
        encoding="utf-8",
    )
    findings = gen_gate.scan_python_file(bad_part, tmp_path)
    rules = {f["rule"] for f in findings}
    assert "FORBIDDEN_PART_NUMBER" in rules
    assert "HARDCODED_3D_CENTER" in rules

    bad_path = tmp_path / "bad_path.py"
    bad_path.write_text('P = r"D:\\School\\secret\\test.dxf"\n', encoding="utf-8")
    assert any(f["rule"] == "HARDCODED_WORKSTATION_PATH" for f in gen_gate.scan_python_file(bad_path, tmp_path))


def test_workbench_ledger_clustering_and_pixel_close_lifecycle(tmp_path: Path):
    conv_dir = tmp_path / "conv"
    base_dir = tmp_path / "base"
    m1_dir = base_dir / "08_FIN_STACK_2DM391070H"
    (m1_dir / "views").mkdir(parents=True)
    (m1_dir / "00_full_gen_vs_gt.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (m1_dir / "views" / "pair_front.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    manifest = [
        {
            "id": "08_FIN_STACK_2DM391070H",
            "category": "8. Fin Stack",
            "step": "dummy.stp",
            "gt_dxf": "dummy.dxf",
        }
    ]
    (base_dir / "manifest_14.json").write_text(json.dumps(manifest), encoding="utf-8")
    (m1_dir / "audit_packet.json").write_text(
        json.dumps({
            "retrieval": {"diagnosis": "HIT_TOP1", "gt_rank_label": "Top-1", "top_results": [{"drawing_file": "a.dxf", "similarity": 0.9}]},
            "reconciliation_summary": {"gt_total_dims": 10, "modelable_total_dims": 10, "drawn_recall_pct": 50.0, "modelable_drawn_recall_pct": 50.0},
            "audit_9gate": {"passed": True, "gates_passed_count": 14, "gates_total": 14},
            "views": {"missing_views": ["iso"], "extra_views": []},
        }),
        encoding="utf-8",
    )
    verdicts_0 = {
        "08_FIN_STACK_2DM391070H": {
            "overall_verdict": "FAIL",
            "pixel_recall_label": "5/10",
            "executive_summary": "90 deg yaw swap",
            "views": [
                {
                    "view_key": "front",
                    "view_label": "FRONT VIEW",
                    "status": "FAIL",
                    "root_cause": "B",
                    "defects": ["[P0][B] FRONT 視角錯軸 90° Yaw，端面與寬面互換"],
                },
                {
                    "view_key": "iso",
                    "view_label": "ISO VIEW",
                    "status": "MISSING",
                    "root_cause": "C",
                    "defects": ["[P1][C] 漏畫 ISO 等角視圖"],
                },
            ],
        }
    }
    v0_path = base_dir / "auditor_verdicts_14.json"
    v0_path.write_text(json.dumps(verdicts_0, ensure_ascii=False), encoding="utf-8")

    rc = wb.main([
        "--convergence-dir", str(conv_dir),
        "init-ledger",
        "--baseline-dir", str(base_dir),
        "--manifest", str(base_dir / "manifest_14.json"),
        "--verdicts", str(v0_path),
    ])
    assert rc == 0
    ledger = json.loads((conv_dir / "DEFECT_LEDGER.json").read_text(encoding="utf-8"))
    clusters = {d["view_key"]: d["cluster"] for d in ledger["defects"]}
    assert clusters["front"] == "VIEW_CUBE_SO3"
    assert clusters["iso"] == "SPECIAL_VIEWS_HLR"
    assert ledger["summary"]["by_status"]["OPEN"] == 2

    # Transition VIEW_CUBE_SO3 to FIXED_UNVERIFIED (cannot close without auditor!)
    rc2 = wb.main(["--convergence-dir", str(conv_dir), "mark-fixed", "--cluster", "VIEW_CUBE_SO3"])
    assert rc2 == 0
    ledger2 = json.loads((conv_dir / "DEFECT_LEDGER.json").read_text(encoding="utf-8"))
    assert ledger2["summary"]["by_status"]["FIXED_UNVERIFIED"] == 1
    assert ledger2["summary"]["by_status"]["PIXEL_VERIFIED_CLOSED"] == 0

    # Independent pixel audit confirms FRONT is now PASS -> closes defect!
    v1_path = tmp_path / "verdicts_iter1.json"
    v1_path.write_text(
        json.dumps({
            "08_FIN_STACK_2DM391070H": {
                "overall_verdict": "WARN",
                "views": [
                    {"view_key": "front", "view_label": "FRONT VIEW", "status": "PASS", "root_cause": "-", "defects": []},
                    {"view_key": "iso", "view_label": "ISO VIEW", "status": "MISSING", "root_cause": "C", "defects": ["[P1][C] 漏畫 ISO 等角視圖"]},
                ],
            }
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    rc3 = wb.main([
        "--convergence-dir", str(conv_dir),
        "update-ledger",
        "--verdicts", str(v1_path),
        "--sprint", "Sprint C1",
        "--iter", "1",
    ])
    assert rc3 == 0
    ledger3 = json.loads((conv_dir / "DEFECT_LEDGER.json").read_text(encoding="utf-8"))
    assert ledger3["summary"]["by_status"]["AUDITOR_VERIFIED"] == 1
    assert ledger3["summary"]["by_status"]["OPEN"] == 1
    assert ledger3["summary"]["closed_pct"] == 50.0

    # Human-in-the-loop: user approves the AUDITOR_VERIFIED view AND injects a personal feedback item
    r_app = wb.record_user_review(conv_dir, model_id="08_FIN_STACK_2DM391070H", view_key="front", action="approve_view", note="OK!", reviewer="CCY")
    assert r_app["summary"]["by_status"]["USER_APPROVED"] == 1
    fb = wb.add_user_feedback_defect(conv_dir, model_id="08_FIN_STACK_2DM391070H", view_key="front", severity="P0", description="把 94.30 移到上方", reviewer="CCY")
    assert fb["defect_id"].startswith("U-")
    brief = (conv_dir / "NEXT_DISPATCH_BRIEF.md").read_text(encoding="utf-8")
    assert "使用者個人修改建議與退回項目" in brief
    assert "把 94.30 移到上方" in brief


def test_prepare_cad_audit_packet_hungarian_and_unmodeled_metrics():
    skill_scripts = REPO_ROOT.parent / ".agents" / "skills" / "cad-drawing-auditor" / "scripts"
    if not (skill_scripts / "prepare_cad_audit_packet.py").is_file():
        pytest.skip("cad-drawing-auditor skill scripts not adjacent to repo root")
    if str(skill_scripts) not in sys.path:
        sys.path.insert(0, str(skill_scripts))
    import prepare_cad_audit_packet as pcap  # type: ignore

    gt = [
        {"case_id": "1", "nominal_value": 6.0, "prefix": "Ø", "raw_text": "Ø6.00", "view_type": "front", "dimension_category": "DIAMETER"},
        {"case_id": "2", "nominal_value": 74.92, "prefix": "", "raw_text": "74.92", "view_type": "front", "dimension_category": "LINEAR"},
        {"case_id": "3", "nominal_value": 6.0, "prefix": "", "raw_text": "6.00", "view_type": "front", "dimension_category": "LINEAR"},
        {"case_id": "4", "nominal_value": 240.0, "prefix": "", "raw_text": "240.00", "view_type": "auxiliary", "dimension_category": "LINEAR"},
    ]
    drawn = [
        {"measurement": 6.0, "dim_kind": "LINEAR_H", "raw_text": "6.00", "view": "front", "cpk_token": "", "pattern_count": None, "source_entity": "DIMENSION"},
        {"measurement": 74.22, "dim_kind": "LINEAR_H", "raw_text": "74.22", "view": "front", "cpk_token": "", "pattern_count": None, "source_entity": "DIMENSION"},
    ]
    rec = pcap._reconcile_gt_dimensions(
        gt, [], [], drawn,
        drawing_notes=["UNMODELED_IN_3D: 輔助視圖（製程前原管）未在3D模型中建模"],
    )
    by_id = {r["case_id"]: r for r in rec["rows"]}
    assert by_id["1"]["status"] == "MISSING_NOT_EXTRACTED"  # Ø6.00 never matched LINEAR 6.00
    assert by_id["2"]["status"] == "MISSING_NOT_EXTRACTED"  # 74.92 never stolen by 74.22
    assert by_id["3"]["status"] == "MATCHED_AND_DRAWN"      # LINEAR 6.00 cleanly matched LINEAR 6.00
    assert by_id["4"]["status"] == "MISSING_UNMODELED_IN_3D"
    assert rec["modelable_total_dims"] == 3
    assert rec["modelable_drawn_recall_pct"] == 33.3


def test_convergence_api_gated_by_lab_mode(monkeypatch):
    from fastapi import HTTPException
    from web_app.backend import v4_lab_api

    monkeypatch.setenv("CAD_V4_LAB_MODE", "0")
    with pytest.raises(HTTPException) as ei:
        v4_lab_api._require_v4_lab_sandbox()
    assert ei.value.status_code == 404

    monkeypatch.setenv("CAD_V4_LAB_MODE", "1")
    p = v4_lab_api._require_v4_lab_sandbox()
    assert p.name == "v5_1_convergence"
