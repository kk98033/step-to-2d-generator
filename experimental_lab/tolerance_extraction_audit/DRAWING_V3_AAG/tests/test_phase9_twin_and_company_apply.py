"""Phase 9: Whole-Model Twin Tolerance Boost, Cross-Family Anti-Contamination,
and Company Official Drawing 1-Click Apply Rules (end-to-end verified on Forcecon STEP models).
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from experimental_lab.tolerance_extraction_audit.DRAWING_V3_AAG.engine.v3_main import V3EngineService
from experimental_lab.tolerance_extraction_audit.DRAWING_V3_AAG.workbench_api.server import _builtin_models


def _model_path(mid: str) -> Path:
    for m in _builtin_models():
        if m["model_id"] == mid:
            return Path(m["path"])
    raise AssertionError(f"Built-in model not found: {mid}")


def test_twin_boost_and_zero_isolated_leaks() -> None:
    with tempfile.TemporaryDirectory() as td:
        svc = V3EngineService(Path(td))
        checks = [
            ("blade_al", "INJECTION_PLASTIC", "1AL0W5000H-R03", {"BEARING", "LAMINATION", "BUSHING"}),
            ("casing_ac", "STAMPING_METAL", "2AC084010H-R01", {"BEARING", "LAMINATION"}),
            ("shaft_ac", "GRINDING_SHAFT", "2AC085010H-R00", {"BEARING", "LAMINATION", "BUSHING"}),
        ]
        for mid, mat, expected_top, forbidden_fams in checks:
            p = _model_path(mid)
            an = svc.load_and_analyse(p)
            comp = [m for m in an["similar_drawings"] if m.get("source_type") == "COMPANY_HISTORICAL"]
            assert comp, f"{mid} should find similar company drawings"
            assert comp[0]["part_name"] == expected_top, f"{mid}: expected {expected_top}, got {comp[0]['part_name']}"
            assert comp[0]["can_apply_clone"] is True, f"{mid}: COMPANY_HISTORICAL must allow apply clone"

            rec = svc.recommend_tolerances(p, material_process=mat, company_source="v3_historical")
            assert rec["twin_drawings_considered"] >= 1
            twin_top1_cnt = 0
            for _iid, r in rec["recommendations"].items():
                refs = r.get("reference_cases") or []
                if refs and refs[0].get("is_similar_drawing_match"):
                    twin_top1_cnt += 1
                    assert "相似原圖" in refs[0]["customer_name"]
                for rc in refs:
                    assert rc.get("part_family", "") not in forbidden_fams, (
                        f"{mid} leaked forbidden specialty family {rc.get('part_family')}: {rc}"
                    )
                    if rc.get("is_cross_family"):
                        assert rc["score"] <= 0.70, f"Cross-family candidate must be capped <= 0.70: {rc}"
                        assert "跨家族參考" in rc["customer_name"]
            assert twin_top1_cnt >= 2, f"{mid} expected >=2 twin top-1 tolerance hits, got {twin_top1_cnt}"
            print(f"[PASS] {mid}: top={expected_top}, twin_top1={twin_top1_cnt}, 0 isolated leaks")


def test_company_drawing_apply_and_render_dxf_audit() -> None:
    with tempfile.TemporaryDirectory() as td:
        svc = V3EngineService(Path(td))

        # 1. Casing 本尊 2AC084010H-R01 -> 7/9 matched (4 explicit + 3 general: Ø32.8, R0.5, R0.8) + clean DXF render!
        p_cas = _model_path("casing_ac")
        mp_cas = svc.map_company_drawing_rules(p_cas, "2AC084010H-R01.dxf")
        assert mp_cas["matched_count"] >= 7, f"Expected >=7 full-rule matches on casing_ac, got {mp_cas['matched_count']}"
        assert any(not m["has_explicit_tol"] for m in mp_cas["matched_items"]), "Expected general-tol rules included"
        selections_cas = [
            {
                "intent_id": m["intent_id"],
                "view": m["view"],
                "side": m["side"],
                "fit_function": "AUTO",
                "tolerance_config": m["tolerance_config"],
            }
            for m in mp_cas["matched_items"]
        ]
        out_cas = Path(td) / "render_cas"
        res_cas = svc.render_and_optionally_archive(
            p_cas,
            selections_cas,
            out_cas,
            part_name="CASING_FROM_COMPANY_RULE",
            material_process="STAMPING_METAL",
            archive_to_personal=False,
        )
        assert res_cas["success"] and res_cas["audit"]["passed"], f"casing_ac render audit failed: {res_cas['audit']}"
        assert res_cas["audit"]["dimension_count"] >= 5
        assert res_cas["audit"]["audit_error_count"] == 0
        print(f"[PASS] casing_ac apply-company ({mp_cas['matched_count']} full rules) -> rendered {res_cas['audit']['dimension_count']} dims, audit PASSED")

        # 2. Shaft AL 本尊 2AL0W5010H-R01 must rank #1 and match all 9/9 rules (including 3.10, 2.70, 1.80, 1.50, 1.00, R0.20)!
        p_sal = _model_path("shaft_al")
        an_sal = svc.load_and_analyse(p_sal)
        comp_sal = [m for m in an_sal["similar_drawings"] if m.get("source_type") == "COMPANY_HISTORICAL"]
        assert comp_sal[0]["part_name"] == "2AL0W5010H-R01", f"shaft_al #1 should be 2AL0W5010H-R01, got {comp_sal[0]}"
        mp_sal = svc.map_company_drawing_rules(p_sal, "2AL0W5010H-R01.dxf")
        assert mp_sal["matched_count"] >= 9, f"Expected >=9 full-rule matches on shaft_al, got {mp_sal['matched_count']}"
        print(f"[PASS] shaft_al #1=2AL0W5010H-R01 ({comp_sal[0]['similarity']*100:.1f}%) -> {mp_sal['matched_count']}/9 full rules matched")

        # 3. Blade 1AL0W5000H-R03 -> >=11 matched + INJECTION_PLASTIC + clean DXF render!
        p_bl = _model_path("blade_al")
        mp_bl = svc.map_company_drawing_rules(p_bl, "1AL0W5000H-R03.dxf")
        assert mp_bl["matched_count"] >= 11, f"Expected >=11 full-rule matches on blade_al, got {mp_bl['matched_count']}"
        assert mp_bl["material_process_ui"] == "INJECTION_PLASTIC"
        selections_bl = [
            {
                "intent_id": m["intent_id"],
                "view": m["view"],
                "side": m["side"],
                "fit_function": "AUTO",
                "tolerance_config": m["tolerance_config"],
            }
            for m in mp_bl["matched_items"][:6]
        ]
        out_bl = Path(td) / "render_bl"
        res_bl = svc.render_and_optionally_archive(
            p_bl,
            selections_bl,
            out_bl,
            part_name="BLADE_FROM_COMPANY_RULE",
            material_process="INJECTION_PLASTIC",
            archive_to_personal=False,
        )
        assert res_bl["success"] and res_bl["audit"]["passed"], f"blade_al render audit failed: {res_bl['audit']}"
        assert res_bl["audit"]["dimension_count"] >= 6
        assert res_bl["audit"]["audit_error_count"] == 0
        print(f"[PASS] blade_al apply-company ({mp_bl['matched_count']} matched) -> rendered {res_bl['audit']['dimension_count']} dims, audit PASSED")


if __name__ == "__main__":
    test_twin_boost_and_zero_isolated_leaks()
    test_company_drawing_apply_and_render_dxf_audit()
    print("=== ALL PHASE 9 TESTS PASSED ===")
