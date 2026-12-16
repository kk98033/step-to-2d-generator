"""Phase 7 Verification Tests: V3 Intelligent Historical 2D/3D Tolerance Extractor & SQLite DB."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import ezdxf

from experimental_lab.tolerance_extraction_audit.DRAWING_V3_AAG.engine.personalization_store import (
    V3PersonalizationStore,
)
from experimental_lab.tolerance_extraction_audit.DRAWING_V3_AAG.engine.tolerance_engine import (
    V3ToleranceEngine,
)
from experimental_lab.tolerance_extraction_audit.DRAWING_V3_AAG.historical_v3.dxf_parser_v3 import (
    DxfParserV3,
)
from experimental_lab.tolerance_extraction_audit.DRAWING_V3_AAG.historical_v3.geometry_2d_infer_v3 import (
    Geometry2DInferV3,
)
from experimental_lab.tolerance_extraction_audit.DRAWING_V3_AAG.historical_v3.schema_store import (
    HistoricalToleranceStoreV3,
)


def test_signed_dimtp_dimtm_and_cpk_reference_parsing():
    """Verify exact sign preservation for dual-negative, dual-positive, asym-zero, CPK, and reference dims."""
    with tempfile.TemporaryDirectory() as td:
        dxf_p = Path(td) / "synth_shaft.dxf"
        doc = ezdxf.new("R2010")
        msp = doc.modelspace()

        # Draw a simple 2D shaft side view (length 40, outer dia 10, journal dia 3, groove width 1.0)
        msp.add_lwpolyline([(0, -5), (40, -5), (40, 5), (0, 5)], close=True)
        # Title block
        msp.add_text("TITLE:", dxfattribs={"insert": (80, 10), "height": 2.5})
        msp.add_text("軸心", dxfattribs={"insert": (92, 9), "height": 2.5})
        msp.add_text("黃致淵", dxfattribs={"insert": (72, 9), "height": 2.5})
        msp.add_mtext("NOTES: 材料: SUS420J2 熱處理 HRC50", dxfattribs={"insert": (10, -25)})

        # 1. Dual-negative shaft journal Ø3.00 (-0.006 / -0.009) with CPK marker (E)
        d1 = msp.add_linear_dim(
            base=(-5, 0),
            p1=(0, -1.5),
            p2=(0, 1.5),
            angle=90,
            text="(E)%%C<>",
            override={"dimtol": 1, "dimtp": -0.006, "dimtm": 0.009},
        )
        d1.render()

        # 2. Dual-positive (+0.06 / +0.02)
        d2 = msp.add_linear_dim(
            base=(50, 0),
            p1=(40, -5),
            p2=(40, 5),
            angle=90,
            text="%%C<>",
            override={"dimtol": 1, "dimtp": 0.06, "dimtm": -0.02},
        )
        d2.render()

        # 3. Asymmetric zero (+0.10 / -0.00) -> dimtm=0.0 MUST stay 0.0 (not become -0.10!)
        d3 = msp.add_linear_dim(
            base=(20, 14),
            p1=(0, 5),
            p2=(40, 5),
            angle=0,
            override={"dimtol": 1, "dimtp": 0.10, "dimtm": 0.0},
        )
        d3.render()

        # 4. Narrow groove width 1.0 ±0.03
        d4 = msp.add_linear_dim(
            base=(10, -12),
            p1=(10, -5),
            p2=(11, -5),
            angle=0,
            override={"dimtol": 1, "dimtp": 0.03, "dimtm": 0.03},
        )
        d4.render()

        # 5. Reference dimension ( <> ) -> must be flagged is_reference=True
        d5 = msp.add_linear_dim(
            base=(20, -18),
            p1=(0, -5),
            p2=(20, -5),
            angle=0,
            text="(<>)",
            override={"dimtol": 1, "dimtp": 0.1, "dimtm": 0.1},
        )
        d5.render()

        doc.saveas(dxf_p)

        parser = DxfParserV3()
        doc2, ctx, dims = parser.parse_file(str(dxf_p))
        assert ctx.title_raw == "軸心", f"Expected 軸心, got {ctx.title_raw}"
        assert ctx.drawn_by == "黃致淵", f"Expected 黃致淵, got {ctx.drawn_by}"
        assert ctx.part_family == "SHAFT", f"Expected SHAFT, got {ctx.part_family}"
        assert ctx.material_process == "STEEL_TURNED", f"Expected STEEL_TURNED, got {ctx.material_process}"

        by_nom = {round(d.nominal_value, 2): d for d in dims}
        # Verify dual-negative
        j = by_nom[3.0]
        assert j.dimension_category == "DIAMETER"
        assert j.is_critical_cpk and j.cpk_marker == "E"
        assert not j.is_reference
        assert abs(j.upper_dev - (-0.006)) < 1e-6 and abs(j.lower_dev - (-0.009)) < 1e-6, (j.upper_dev, j.lower_dev)

        # Verify dual-positive
        od = by_nom[10.0]
        assert abs(od.upper_dev - 0.06) < 1e-6 and abs(od.lower_dev - 0.02) < 1e-6, (od.upper_dev, od.lower_dev)

        # Verify asym zero (dimtm == 0.0 bug fixed!)
        ol = by_nom[40.0]
        assert abs(ol.upper_dev - 0.10) < 1e-6 and abs(ol.lower_dev - 0.0) < 1e-6, (ol.upper_dev, ol.lower_dev)

        # Verify reference dimension
        ref = by_nom[20.0]
        assert ref.is_reference is True

        # Verify 2D Geometry inference works on LINEAR dimensions too!
        infer = Geometry2DInferV3(doc2.modelspace(), ctx)
        res_ol = infer.infer_dimension(ol)
        res_gr = infer.infer_dimension(by_nom[1.0])
        res_j = infer.infer_dimension(j)
        assert res_ol["feature_role"] == "overall_length", res_ol
        assert res_ol["confidence"] >= 0.85
        assert res_gr["feature_role"] == "retaining_ring_groove", res_gr
        assert res_j["feature_role"] == "shaft_journal", res_j
    print("[PASS] test_signed_dimtp_dimtm_and_cpk_reference_parsing")


def test_real_forcecon_dxf_context_and_2d_inference():
    """Verify Title Block, Material, and 2D inference on real Forcecon historical DXFs."""
    dxf_dir = Path(r"D:\School\力致\力致_ref\temp_dxf_cache_ref")
    sample = dxf_dir / "2AC083050H-R00.dxf"
    if not sample.exists():
        print("[SKIP] Real Forcecon DXF cache not present")
        return

    parser = DxfParserV3()
    doc, ctx, dims = parser.parse_file(str(sample))
    assert ctx.title_raw == "套筒", ctx.title_raw
    assert ctx.part_family == "BUSHING", ctx.part_family
    assert ctx.material_process == "BRASS_TURNED", ctx.material_process
    assert len(dims) >= 15

    infer = Geometry2DInferV3(doc.modelspace(), ctx)
    tol_dims = [d for d in dims if d.tol_mode != "NONE" and not d.is_reference]
    high_cnt = 0
    cpk_cnt = 0
    for d in tol_dims:
        r = infer.infer_dimension(d)
        if r["confidence"] >= 0.80:
            high_cnt += 1
        if d.is_critical_cpk:
            cpk_cnt += 1
    assert high_cnt >= len(tol_dims) * 0.70, f"Expected >=70% high-conf 2D inference, got {high_cnt}/{len(tol_dims)}"
    assert cpk_cnt >= 2, f"Expected Forcecon CPK markers detected, got {cpk_cnt}"
    print(f"[PASS] test_real_forcecon_dxf_context_and_2d_inference (high={high_cnt}/{len(tol_dims)}, cpk={cpk_cnt})")


def test_sqlite_store_and_tolerance_engine_integration():
    """Verify isolated SQLite historical DB powers V3ToleranceEngine while keeping personal Tier-1 priority."""
    with tempfile.TemporaryDirectory() as td:
        hist_db = Path(td) / "v3_hist.db"
        pers_db = Path(td) / "v3_pers.db"

        hstore = HistoricalToleranceStoreV3(hist_db)
        hstore.upsert_drawing({
            "drawing_file": "2AC083050H-R00.dxf",
            "part_family": "SHAFT",
            "title_raw": "軸心",
            "material_process": "STEEL_TURNED",
        })
        hstore.upsert_cases_batch([
            {
                "case_id": "v3h_test_1",
                "drawing_file": "2AC083050H-R00.dxf",
                "entity_handle": "AA1",
                "dim_type": "LINEAR",
                "dimension_category": "DIAMETER",
                "nominal_value": 3.0,
                "prefix": "Ø",
                "is_critical_cpk": True,
                "cpk_marker": "E",
                "tol_mode": "ASYMMETRIC",
                "upper_dev": -0.006,
                "lower_dev": -0.009,
                "tol_span": 0.003,
                "tol_source": "DXF_DIMTOL",
                "part_family": "SHAFT",
                "material_process": "STEEL_TURNED",
                "feature_role": "shaft_journal",
                "evidence_tier": "AUTO_2D_HIGH",
                "confidence": 0.91,
                "retrieval_eligible": True,
                "evidence": ["圖框品名=軸心", "力致關鍵尺寸標記 E"],
            }
        ])

        pstore = V3PersonalizationStore(pers_db)
        eng = V3ToleranceEngine(pstore, v3_historical_db_path=str(hist_db))

        intents = [
            {
                "intent_id": "cyl_1",
                "dim_type": "DIAMETER",
                "measurement_role": "SHAFT_DIAMETER",
                "nominal_value": 3.0,
                "verification": {"status": "AUTO_VERIFIED", "checks": []},
            }
        ]
        res = eng.recommend_for_intents(
            intents,
            part_family="SHAFT",
            material_process="GRINDING_SHAFT",
            company_source="v3_historical",
        )
        assert res["company_source_used"] == "v3_historical"
        assert res["company_eligible_case_count"] == 1
        rec = res["recommendations"]["cyl_1"]
        assert rec["decision_status"] == "EVIDENCE_SUPPORTED", rec
        assert rec["tolerance_config"]["upper_dev"] == -0.006
        assert rec["tolerance_config"]["lower_dev"] == -0.009
        assert rec["historical_clues"] == []
        assert rec["reference_cases"][0]["is_critical_cpk"] is True
        assert rec["reference_cases"][0]["evidence_tier"] == "AUTO_2D_HIGH"

        # Now add a personal same-customer rule -> MUST outrank the V3 historical DB!
        cust = pstore.create_customer("Customer_Alpha")
        pstore.archive_personal_case(
            customer_id=cust["customer_id"],
            part_name="MY_SHAFT_A",
            part_family="SHAFT",
            material_process="GRINDING_SHAFT",
            fit_function="BEARING_SLIDING",
            measurement_role="SHAFT_DIAMETER",
            dim_type="DIAMETER",
            nominal_value=3.0,
            tolerance_config={"mode": "CUSTOM_LIMITS", "upper_dev": -0.002, "lower_dev": -0.008},
        )
        res2 = eng.recommend_for_intents(
            intents,
            part_family="SHAFT",
            customer_id=cust["customer_id"],
            material_process="GRINDING_SHAFT",
            company_source="v3_historical",
        )
        rec2 = res2["recommendations"]["cyl_1"]
        assert rec2["tolerance_config"]["upper_dev"] == -0.002
        assert rec2["tier_level"] == "TIER_1_PERSONAL_EXACT"
    print("[PASS] test_sqlite_store_and_tolerance_engine_integration")


def test_4_tier_drawing_domain_gate():
    """Verify non-mechanical (labels/foam/wires/PCB), small hardware (screws/washers), and final assemblies are excluded."""
    from experimental_lab.tolerance_extraction_audit.DRAWING_V3_AAG.historical_v3.dxf_parser_v3 import (
        DrawingContextV3,
    )
    parser = DxfParserV3()
    expected = [
        ("軸心", "CORE_MECHANICAL", "SHAFT"),
        ("套筒", "CORE_MECHANICAL", "BUSHING"),
        ("壓環", "CORE_MECHANICAL", "BUSHING"),
        ("底座組合", "CORE_MECHANICAL", "CASING"),
        ("馬達外殼", "CORE_MECHANICAL", "CASING"),
        ("上蓋", "CORE_MECHANICAL", "COVER"),
        ("葉片組合", "CORE_MECHANICAL", "BLADE_IMPELLER"),
        ("含油軸承", "CORE_MECHANICAL", "BEARING"),
        ("矽鋼片", "CORE_MECHANICAL", "LAMINATION"),
        ("螺絲-自攻", "STANDARD_HARDWARE", "GENERAL"),
        ("扣環", "STANDARD_HARDWARE", "GENERAL"),
        ("彈簧", "STANDARD_HARDWARE", "GENERAL"),
        ("橡膠墊片", "STANDARD_HARDWARE", "GENERAL"),
        ("滾珠軸承", "STANDARD_HARDWARE", "GENERAL"),
        ("泡棉-棉貼片", "NON_MECHANICAL", "GENERAL"),
        ("條碼標籤", "NON_MECHANICAL", "GENERAL"),
        ("膠帶-醋酸", "NON_MECHANICAL", "GENERAL"),
        ("導線", "NON_MECHANICAL", "GENERAL"),
        ("PCB組合", "NON_MECHANICAL", "ASSEMBLY"),
        ("塑膠格盤", "NON_MECHANICAL", "GENERAL"),
        ("MQ磁石", "NON_MECHANICAL", "GENERAL"),
        ("風扇成品", "ASSEMBLY_MODULE", "ASSEMBLY"),
        ("定子組合(1)", "ASSEMBLY_MODULE", "ASSEMBLY"),
        ("磁鐵組合", "NON_MECHANICAL", "ASSEMBLY"),
    ]
    for title, exp_dom, exp_fam in expected:
        ctx = DrawingContextV3(drawing_file="test.dxf", dxf_path="test.dxf", title_raw=title)
        parser._classify_part_family(ctx, "", [title])
        parser._classify_drawing_domain(ctx)
        assert ctx.drawing_domain == exp_dom, f"Title {title!r}: expected domain {exp_dom}, got {ctx.drawing_domain} ({ctx.drawing_domain_reason})"
        assert ctx.part_family == exp_fam, f"Title {title!r}: expected family {exp_fam}, got {ctx.part_family}"
    print(f"[PASS] test_4_tier_drawing_domain_gate ({len(expected)}/{len(expected)} titles exact)")


if __name__ == "__main__":
    test_signed_dimtp_dimtm_and_cpk_reference_parsing()
    test_real_forcecon_dxf_context_and_2d_inference()
    test_4_tier_drawing_domain_gate()
    test_sqlite_store_and_tolerance_engine_integration()
    print("ALL PHASE 7 TESTS PASSED")
