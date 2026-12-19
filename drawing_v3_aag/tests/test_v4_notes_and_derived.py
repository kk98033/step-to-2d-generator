"""Milestone M4-Backend Comprehensive Tests:
- Strict 4-Tier Evidence-Backed Engineering Notes Engine
- Parent-Child BOM + 4-Status Derived Materials & Companion Pack Engine
- Verified 1:1 mm Parametric 2D Sheet Generator (Positive + Negative Tamper Tests)
- V4 Lab FastAPI Router (`/api/v4/*`) Integration & Backward Compatibility

Uses strictly synthetic dummy part numbers, company names, and spec IDs.
Zero runtime imports from `experimental_lab`.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

import ezdxf
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from drawing_v3_aag.engine.derived_materials_engine import (
    HISTORICAL_REFERENCE_WARNING,
    STATUS_CONFIRMED_APPLICABLE,
    STATUS_GENERATED_VERIFIED,
    STATUS_HISTORICAL_REFERENCE,
    STATUS_RECOMMENDED_UNCONFIRMED,
    build_companion_download_zip,
    export_derived_bom_csv,
    resolve_derived_materials,
)
from drawing_v3_aag.engine.engineering_notes_engine import (
    L1_FORBIDDEN_CATEGORIES,
    TIER_L1,
    TIER_L2,
    TIER_L3,
    TIER_L4,
    VERIFIED_MATERIAL_DENSITIES_G_CM3,
    filter_confirmed_notes_for_drawing,
    generate_structured_engineering_notes,
    load_notes_corpus_stats,
)
from drawing_v3_aag.engine.parametric_2d_sheet_generator import (
    STATUS_VERIFICATION_FAILED,
    _wrap_cjk_line,
    generate_parametric_2d_sheet,
    verify_parametric_2d_sheet_dxf,
)
from drawing_v3_aag.historical_v3.bom_store import BomAndNotesStoreV4


def _build_synthetic_corpus_stats(*, rohs_global_cov: float = 0.95) -> dict:
    """Build synthetic multi-family corpus statistics matching `notes_corpus_stats.json` schema."""
    return {
        "schema_version": "v4.notes_corpus_stats.1.0",
        "sanitized": True,
        "blind_holdout_excluded": True,
        "global": {
            "total_drawings": 500,
            "drawings_with_notes": 490,
            "categories": {
                "ROHS_COMPLIANCE": {
                    "drawing_count": int(500 * rohs_global_cov),
                    "coverage_over_all_drawings": rohs_global_cov,
                },
                "GENERAL_TOLERANCE": {
                    "drawing_count": 430,
                    "coverage_over_all_drawings": 0.86,
                },
                # Intentionally very high global coverage for CPK to verify L1 governance blocks it!
                "CPK_FAI_CRITICAL": {
                    "drawing_count": 470,
                    "coverage_over_all_drawings": 0.94,
                },
                "DEBURR_SHARP_EDGE": {
                    "drawing_count": 440,
                    "coverage_over_all_drawings": 0.88,
                },
                "BALANCING_DYNAMIC": {
                    "drawing_count": 40,
                    "coverage_over_all_drawings": 0.08,
                },
            },
        },
        "by_part_family": {
            fam: {
                "total_drawings": 50,
                "categories": {
                    "ROHS_COMPLIANCE": {"drawing_count": int(50 * rohs_global_cov), "coverage_over_all_drawings": rohs_global_cov},
                    "GENERAL_TOLERANCE": {"drawing_count": 44, "coverage_over_all_drawings": 0.88},
                    "CPK_FAI_CRITICAL": {"drawing_count": 48, "coverage_over_all_drawings": 0.96},
                    "DEBURR_SHARP_EDGE": {"drawing_count": 45, "coverage_over_all_drawings": 0.90},
                },
            }
            for fam in ("BLADE_IMPELLER", "SHAFT", "BRACKET", "CASING", "HEATSINK")
        },
        "by_part_family_x_material_process": {
            "BLADE_IMPELLER|PLASTIC_INJECTION": {
                "total_drawings": 30,
                "categories": {
                    "ROHS_COMPLIANCE": {"drawing_count": 30, "coverage_over_all_drawings": 1.0},
                    "BALANCING_DYNAMIC": {"drawing_count": 29, "coverage_over_all_drawings": 0.9667},
                    "DRAFT_MOLD_INJECTION": {"drawing_count": 30, "coverage_over_all_drawings": 1.0},
                    "CPK_FAI_CRITICAL": {"drawing_count": 28, "coverage_over_all_drawings": 0.9333},
                    "DEBURR_SHARP_EDGE": {"drawing_count": 12, "coverage_over_all_drawings": 0.40},
                },
                "top_templates": [
                    {
                        "note_category": "BALANCING_DYNAMIC",
                        "canonical_text": "須符合ISO1940平衡質量等級G6.3之規範",
                        "drawing_count": 29,
                        "coverage_over_all_drawings": 0.9667,
                    }
                ],
            },
            "SHAFT|STEEL_TURNED": {
                "total_drawings": 20,
                "categories": {
                    "ROHS_COMPLIANCE": {"drawing_count": 20, "coverage_over_all_drawings": 1.0},
                    "HEAT_TREATMENT_HARDNESS": {"drawing_count": 19, "coverage_over_all_drawings": 0.95},
                    "SURFACE_FINISH_TREATMENT": {"drawing_count": 18, "coverage_over_all_drawings": 0.90},
                    "DEBURR_SHARP_EDGE": {"drawing_count": 18, "coverage_over_all_drawings": 0.90},
                    "CPK_FAI_CRITICAL": {"drawing_count": 19, "coverage_over_all_drawings": 0.95},
                    "BALANCING_DYNAMIC": {"drawing_count": 8, "coverage_over_all_drawings": 0.40},
                },
                "top_templates": [
                    {
                        "note_category": "OTHER_ENGINEERING_NOTE",
                        "canonical_text": "鹽水噴霧試驗8小時以上",
                        "drawing_count": 17,
                        "coverage_over_all_drawings": 0.85,
                    }
                ],
            },
            "BRACKET|SHEET_METAL": {
                "total_drawings": 40,
                "categories": {
                    "ROHS_COMPLIANCE": {"drawing_count": 40, "coverage_over_all_drawings": 1.0},
                    "DEBURR_SHARP_EDGE": {"drawing_count": 38, "coverage_over_all_drawings": 0.95},
                    "HEAT_TREATMENT_HARDNESS": {"drawing_count": 30, "coverage_over_all_drawings": 0.75},
                    "CPK_FAI_CRITICAL": {"drawing_count": 36, "coverage_over_all_drawings": 0.90},
                    "BALANCING_DYNAMIC": {"drawing_count": 15, "coverage_over_all_drawings": 0.375},
                    "DRAFT_MOLD_INJECTION": {"drawing_count": 15, "coverage_over_all_drawings": 0.375},
                },
                "top_templates": [
                    {
                        "note_category": "DEBURR_SHARP_EDGE",
                        "canonical_text": "毛邊要小於0.05.",
                        "drawing_count": 34,
                        "coverage_over_all_drawings": 0.85,
                    }
                ],
            },
        },
    }


def _seed_synthetic_v4_db(db_path: Path) -> BomAndNotesStoreV4:
    """Create an isolated temporary SQLite DB with parent-child BOMs, substitutes, links, notes, and a blind hold-out BOM."""
    store = BomAndNotesStoreV4(db_path)

    # Seed drawings table for bom_drawing_links foreign key
    with store._connect() as conn:
        drawings_seed = [
            ("2DEMO5010X-R01.dxf", "", "2DEMO5010X", "BLADE_IMPELLER", "PLASTIC_INJECTION", "CORE_MECHANICAL"),
            ("2DEMO5020X-R01.dxf", "", "2DEMO5020X", "CASING", "PLASTIC_INJECTION", "CORE_MECHANICAL"),
            ("2HIST6010X-R00.dxf", "", "2HIST6010X", "BLADE_IMPELLER", "PLASTIC_INJECTION", "CORE_MECHANICAL"),
            ("2HIST6020X-R00.dxf", "", "2HIST6020X", "CASING", "PLASTIC_INJECTION", "CORE_MECHANICAL"),
            ("2DEMO5088X-R00.dxf", "", "2DEMO5088X", "SHAFT", "STEEL_TURNED", "CORE_MECHANICAL"),
        ]
        for df, dxfp, pno, fam, mproc, dom in drawings_seed:
            conn.execute(
                """
                INSERT OR REPLACE INTO drawings (
                    drawing_file, dxf_path, part_number, part_family, material_process,
                    drawing_domain, batch_id, scheme_id, admin_disabled
                ) VALUES (?, ?, ?, ?, ?, ?, 'TEST_SEED', 'COMPANY_MAIN', 0)
                """,
                (df, dxfp, pno, fam, mproc, dom),
            )

    # Seed reference drawing notes containing legacy part numbers, internal spec ID, concrete weight, UL mark
    store.upsert_drawing_notes(
        "2DEMO5010X-R01.dxf",
        [
            {"item_index": 1, "clean_text": "須符合RoHS2.0環保規範"},
            {"item_index": 2, "clean_text": "埋入射出軸心料號: 2DEMO5088X-R00，拔出強度須大於 15kgf"},
            {"item_index": 3, "clean_text": "實際重量: 28.50g"},
            {"item_index": 4, "clean_text": "材料: ACME-RESIN99 黑色，符合 UL 94V-0 並依 SPEC-001 檢驗"},
            {"item_index": 5, "clean_text": "模穴編號與生產日期碼刻字位置依核准樣品"},
        ],
        batch_id="TEST_SEED",
    )

    bom_records = [
        # 1. Active non-blind parent-child BOM for synthetic product 1DEMO5000X (R01)
        {
            "id": "BOM_DEMO_ACTIVE",
            "filename": "1DEMO5000X-R01.xlsx",
            "product_no": "1DEMO5000X",
            "revision": "R01",
            "family": "FAN",
            "case": "DEMO-axial-fan",
            "old": False,
            "sheets": [
                {
                    "sheet": "BOM",
                    "title": "Synthetic Fan Assembly",
                    "customer": "ACME",
                    "sections": [
                        {
                            "label": "成品/半成品",
                            "rows": [
                                {
                                    "item": "D1",
                                    "assembly": "C1+A1(A2)+B1+E1+F1",
                                    "part_no": "1DEMO5000X",
                                    "rev3d": "R01",
                                    "rev2d": "R01",
                                    "name": "風扇總成",
                                    "spec": "60x60x15mm",
                                    "qty": "1",
                                    "note": "",
                                },
                                {
                                    "item": "C1",
                                    "assembly": "",
                                    "part_no": "2DEMO5010X",
                                    "rev3d": "R01",
                                    "rev2d": "R01",
                                    "name": "葉輪",
                                    "spec": "PBT+30%GF",
                                    "qty": "1",
                                    "note": "",
                                },
                                {
                                    "item": "A1",
                                    "assembly": "",
                                    "part_no": "2DEMO5020X",
                                    "rev3d": "R01",
                                    "rev2d": "R01",
                                    "name": "外框殼體",
                                    "spec": "PBT+30%GF",
                                    "qty": "1",
                                    "note": "",
                                },
                                {
                                    "item": "A2",
                                    "assembly": "",
                                    "part_no": "2DEMO5021X",
                                    "rev3d": "R01",
                                    "rev2d": "R01",
                                    "name": "外框殼體(替代料)",
                                    "spec": "LCP+30%GF",
                                    "qty": "1",
                                    "note": "A1替代料",
                                },
                            ],
                        },
                        {
                            "label": "材料",
                            "rows": [
                                {
                                    "item": "B1",
                                    "assembly": "",
                                    "part_no": "6S0000001X",
                                    "rev3d": "",
                                    "rev2d": "R00",
                                    "name": "泡棉-緩衝墊",
                                    "spec": "60Lx40Wx1.5t(含背膠)",
                                    "qty": "2",
                                    "note": "",
                                },
                                {
                                    "item": "E1",
                                    "assembly": "",
                                    "part_no": "8L0000001X",
                                    "rev3d": "",
                                    "rev2d": "R00",
                                    "name": "規格標籤",
                                    "spec": "30*15mm PET 含安規標籤內容",
                                    "qty": "1",
                                    "note": "",
                                },
                            ],
                        },
                        {
                            "label": "包裝",
                            "rows": [
                                {
                                    "item": "F1",
                                    "assembly": "",
                                    "part_no": "9S0000001X",
                                    "rev3d": "",
                                    "rev2d": "",
                                    "name": "吸塑托盤",
                                    "spec": "300x200mm Tray",
                                    "qty": "1/20",
                                    "note": "單位:pcs",
                                },
                            ],
                        },
                    ],
                }
            ],
        },
        # 2. Historical similar product BOM (1HIST6000X)
        {
            "id": "BOM_HIST_SIMILAR",
            "filename": "1HIST6000X-R00.xlsx",
            "product_no": "1HIST6000X",
            "revision": "R00",
            "family": "FAN",
            "case": "HIST-axial-fan",
            "old": False,
            "sheets": [
                {
                    "sheet": "BOM",
                    "sections": [
                        {
                            "label": "成品/半成品",
                            "rows": [
                                {
                                    "item": "D1",
                                    "assembly": "C1+A1",
                                    "part_no": "1HIST6000X",
                                    "rev3d": "R00",
                                    "rev2d": "R00",
                                    "name": "歷史參考風扇",
                                    "spec": "60x60x15mm",
                                    "qty": "1",
                                    "note": "",
                                },
                                {
                                    "item": "C1",
                                    "assembly": "",
                                    "part_no": "2HIST6010X",
                                    "rev3d": "R00",
                                    "rev2d": "R00",
                                    "name": "歷史葉輪",
                                    "spec": "PBT+30%GF",
                                    "qty": "1",
                                    "note": "",
                                },
                                {
                                    "item": "A1",
                                    "assembly": "",
                                    "part_no": "2HIST6020X",
                                    "rev3d": "R00",
                                    "rev2d": "R00",
                                    "name": "歷史外框",
                                    "spec": "PBT+30%GF",
                                    "qty": "1",
                                    "note": "",
                                },
                            ],
                        }
                    ],
                }
            ],
        },
        # 3. Blind hold-out BOM (MUST NEVER leak when include_blind=False!)
        {
            "id": "BOM_BLIND_SECRET",
            "filename": "1BLND9000X-R01.xlsx",
            "product_no": "1BLND9000X",
            "revision": "R01",
            "family": "FAN",
            "case": "BLND-holdout",
            "old": False,
            "sheets": [
                {
                    "sheet": "BOM",
                    "sections": [
                        {
                            "label": "成品/半成品",
                            "rows": [
                                {
                                    "item": "D1",
                                    "assembly": "C1+A1",
                                    "part_no": "1BLND9000X",
                                    "rev3d": "R01",
                                    "rev2d": "R01",
                                    "name": "盲測總成",
                                    "spec": "70x70x15mm",
                                    "qty": "1",
                                    "note": "",
                                },
                                {
                                    "item": "C1",
                                    "assembly": "",
                                    "part_no": "2BLND9010X",
                                    "rev3d": "R01",
                                    "rev2d": "R01",
                                    "name": "盲測葉輪",
                                    "spec": "PBT+30%GF",
                                    "qty": "1",
                                    "note": "",
                                },
                                {
                                    "item": "A1",
                                    "assembly": "",
                                    "part_no": "2BLND9020X",
                                    "rev3d": "R01",
                                    "rev2d": "R01",
                                    "name": "盲測外框",
                                    "spec": "PBT+30%GF",
                                    "qty": "1",
                                    "note": "",
                                },
                            ],
                        }
                    ],
                }
            ],
        },
    ]

    store.ingest_bom_records(
        bom_records,
        batch_id="TEST_BOM_BATCH",
        blind_product_codes={"BLND"},
        link_to_drawings=True,
    )
    return store


class TestV4EngineeringNotesEngine(unittest.TestCase):
    def test_l1_strict_governance_and_forbidden_categories(self):
        stats = _build_synthetic_corpus_stats(rohs_global_cov=0.95)
        box = BRepPrimAPI_MakeBox(20.0, 10.0, 5.0).Shape()

        # Even though CPK (94%) and DEBURR (88%) are >80% across 5 families in synthetic stats,
        # they MUST NEVER be classified as L1!
        res = generate_structured_engineering_notes(
            shape=box,
            analysis={"classification": {"part_family": "BLADE_IMPELLER"}, "intents": []},
            material_process="PLASTIC_INJECTION",
            material_grade="PBT+30%GF",
            corpus_stats_override=stats,
        )
        l1_cats = {n["category"] for n in res["tiers"][TIER_L1]}
        self.assertIn("ROHS_COMPLIANCE", l1_cats)
        self.assertIn("GENERAL_TOLERANCE", l1_cats)
        self.assertEqual(l1_cats & L1_FORBIDDEN_CATEGORIES, set())

        # Empirical threshold gate: if RoHS drops to 60% (<80%), it must NOT be L1!
        low_stats = _build_synthetic_corpus_stats(rohs_global_cov=0.60)
        res_low = generate_structured_engineering_notes(
            shape=box,
            analysis={"classification": {"part_family": "BLADE_IMPELLER"}, "intents": []},
            material_process="PLASTIC_INJECTION",
            material_grade="PBT+30%GF",
            corpus_stats_override=low_stats,
        )
        l1_low_cats = {n["category"] for n in res_low["tiers"][TIER_L1]}
        self.assertNotIn("ROHS_COMPLIANCE", l1_low_cats)

    def test_l2_process_and_geometry_applicability_predicates(self):
        stats = _build_synthetic_corpus_stats()
        box_imp = BRepPrimAPI_MakeBox(50.0, 50.0, 12.0).Shape()
        box_sheet = BRepPrimAPI_MakeBox(80.0, 40.0, 1.5).Shape()
        box_shaft = BRepPrimAPI_MakeBox(4.0, 4.0, 25.0).Shape()

        # 1. Rotational plastic impeller: gets BALANCING_DYNAMIC + DRAFT_MOLD_INJECTION (L2, unconfirmed!)
        #    Must NOT get hardness, salt-spray, sheet-metal burr, or CPK (no tight tolerance!)
        imp = generate_structured_engineering_notes(
            shape=box_imp,
            analysis={"classification": {"part_family": "BLADE_IMPELLER"}, "intents": []},
            material_process="PLASTIC_INJECTION",
            material_grade="PBT+30%GF",
            corpus_stats_override=stats,
        )
        imp_l2_cats = {n["category"] for n in imp["tiers"][TIER_L2]}
        self.assertIn("BALANCING_DYNAMIC", imp_l2_cats)
        self.assertIn("DRAFT_MOLD_INJECTION", imp_l2_cats)
        self.assertNotIn("HEAT_TREATMENT_HARDNESS", imp_l2_cats)
        self.assertNotIn("DEBURR_SHARP_EDGE", imp_l2_cats)
        self.assertNotIn("CPK_FAI_CRITICAL", imp_l2_cats)
        for n in imp["tiers"][TIER_L2]:
            self.assertEqual(n["confirmation_status"], "NEEDS_ENGINEER_CONFIRMATION")
            self.assertFalse(n["default_include_on_drawing"])

        # 2. Turned steel shaft WITH tight ISO fit tolerance: gets HARDNESS, SALT_SPRAY, DEBURR, CPK as L2;
        #    Must NOT get BALANCING_DYNAMIC or DRAFT_MOLD_INJECTION!
        shaft = generate_structured_engineering_notes(
            shape=box_shaft,
            analysis={
                "classification": {"part_family": "SHAFT"},
                "intents": [
                    {"intent_id": "od1", "tolerance_config": {"mode": "CUSTOM_LIMITS", "upper_dev": -0.004, "lower_dev": -0.008}},
                ],
            },
            material_process="STEEL_TURNED",
            material_grade="SUS420J2",
            corpus_stats_override=stats,
        )
        shaft_l2_cats = {n["category"] for n in shaft["tiers"][TIER_L2]}
        self.assertIn("HEAT_TREATMENT_HARDNESS", shaft_l2_cats)
        self.assertIn("SURFACE_FINISH_TREATMENT", shaft_l2_cats)
        self.assertIn("CPK_FAI_CRITICAL", shaft_l2_cats)
        self.assertNotIn("BALANCING_DYNAMIC", shaft_l2_cats)
        self.assertNotIn("DRAFT_MOLD_INJECTION", shaft_l2_cats)

        # 3. Thin stamped sheet metal bracket: gets <0.05mm sheet-metal burr as L2, NOT balancing/injection!
        brk = generate_structured_engineering_notes(
            shape=box_sheet,
            analysis={"classification": {"part_family": "BRACKET"}, "intents": []},
            material_process="SHEET_METAL",
            material_grade="SECC",
            corpus_stats_override=stats,
        )
        brk_l2_cats = {n["category"] for n in brk["tiers"][TIER_L2]}
        self.assertIn("DEBURR_SHARP_EDGE", brk_l2_cats)
        self.assertNotIn("BALANCING_DYNAMIC", brk_l2_cats)
        self.assertNotIn("DRAFT_MOLD_INJECTION", brk_l2_cats)
        burr_note = [n for n in brk["tiers"][TIER_L2] if n["category"] == "DEBURR_SHARP_EDGE"][0]
        self.assertIn("0.05", burr_note["text"])

    def test_l3_mass_guardrail_unknown_vs_verified_materials(self):
        # Exact 20 x 10 x 5 mm = 1000 mm^3 = 1.000 cm^3
        box = BRepPrimAPI_MakeBox(20.0, 10.0, 5.0).Shape()
        stats = _build_synthetic_corpus_stats()

        # Unknown / unspecified / unmapped material MUST NEVER output concrete weight!
        for bad_mat in (None, "", "UNKNOWN", "UNSPECIFIED", "MYSTERY_POLYMER_999"):
            res = generate_structured_engineering_notes(
                shape=box,
                material_grade=bad_mat,
                corpus_stats_override=stats,
            )
            l3_cats = {n["category"] for n in res["tiers"][TIER_L3]}
            self.assertIn("GEOMETRY_ENVELOPE_3D", l3_cats)
            self.assertIn("GEOMETRY_VOLUME_3D", l3_cats)
            self.assertNotIn("MASS_ESTIMATE_3D", l3_cats)
            self.assertIsNone(res["mass_estimate"]["estimated_mass_g"])
            l4_mass = [n for n in res["tiers"][TIER_L4] if n["category"] == "MASS_UNVERIFIED_MATERIAL"]
            self.assertEqual(len(l4_mass), 1)
            self.assertIn("材質未確認", l4_mass[0]["text"])
            self.assertEqual(l4_mass[0]["confirmation_status"], "PENDING_ENGINEER_REVIEW")

        # Verified PBT+30%GF (1.52 g/cm^3) -> 1.000 cm^3 * 1.52 = 1.52 g in L3!
        res_pbt = generate_structured_engineering_notes(
            shape=box,
            material_grade="PBT+30%GF",
            corpus_stats_override=stats,
        )
        self.assertAlmostEqual(res_pbt["mass_estimate"]["estimated_mass_g"], VERIFIED_MATERIAL_DENSITIES_G_CM3["PBT+30%GF"], places=2)
        l3_mass_pbt = [n for n in res_pbt["tiers"][TIER_L3] if n["category"] == "MASS_ESTIMATE_3D"]
        self.assertEqual(len(l3_mass_pbt), 1)
        self.assertIn("1.52 g", l3_mass_pbt[0]["text"])
        self.assertIn("3D估算", l3_mass_pbt[0]["text"])

        # Verified SUS420J2 (7.75 g/cm^3) -> 7.75 g in L3!
        res_sus = generate_structured_engineering_notes(
            shape=box,
            material_grade="SUS420J2",
            corpus_stats_override=stats,
        )
        self.assertAlmostEqual(res_sus["mass_estimate"]["estimated_mass_g"], 7.75, places=2)
        l3_mass_sus = [n for n in res_sus["tiers"][TIER_L3] if n["category"] == "MASS_ESTIMATE_3D"]
        self.assertIn("7.75 g", l3_mass_sus[0]["text"])

    def test_l4_reference_sanitization_and_filter_confirmed_notes(self):
        with tempfile.TemporaryDirectory(prefix="v4_notes_db_") as td:
            db_path = Path(td) / "v4_test.db"
            _seed_synthetic_v4_db(db_path)
            box = BRepPrimAPI_MakeBox(20.0, 10.0, 5.0).Shape()
            stats = _build_synthetic_corpus_stats()

            res = generate_structured_engineering_notes(
                shape=box,
                analysis={"classification": {"part_family": "BLADE_IMPELLER"}, "intents": []},
                reference_drawing_file="2DEMO5010X-R01.dxf",
                material_process="PLASTIC_INJECTION",
                material_grade="PBT+30%GF",
                historical_db_path=db_path,
                corpus_stats_override=stats,
            )

            l4_texts = "\n".join(n["text"] for n in res["tiers"][TIER_L4])
            self.assertGreaterEqual(len(res["tiers"][TIER_L4]), 3)
            # Verify legacy part numbers, internal spec IDs, concrete legacy weights, and UL marks are sanitized!
            self.assertNotIn("2DEMO5088X", l4_texts)
            self.assertNotIn("SPEC-001", l4_texts)
            self.assertNotIn("28.50g", l4_texts)
            self.assertNotIn("15kgf", l4_texts)
            self.assertNotIn("UL", l4_texts)
            self.assertIn("[請確認", l4_texts)

            # Default drawing filter MUST include ONLY L1 + L3 (0 unconfirmed L2/L4!)
            default_lines = filter_confirmed_notes_for_drawing(res)
            l1_l3_texts = {n["text"] for n in res["tiers"][TIER_L1] + res["tiers"][TIER_L3]}
            l2_l4_texts = {n["text"] for n in res["tiers"][TIER_L2] + res["tiers"][TIER_L4]}
            self.assertEqual(set(default_lines), l1_l3_texts)
            self.assertEqual(set(default_lines) & l2_l4_texts, set())

            # Explicitly confirm ONE L2 note -> appears on drawing while other L2/L4 remain blocked
            bal_note = [n for n in res["tiers"][TIER_L2] if n["category"] == "BALANCING_DYNAMIC"][0]
            confirmed_lines = filter_confirmed_notes_for_drawing(res, confirmed_ids=[bal_note["note_id"]])
            self.assertIn(bal_note["text"], confirmed_lines)
            for l4n in res["tiers"][TIER_L4]:
                self.assertNotIn(l4n["text"], confirmed_lines)

    def test_real_sandbox_corpus_stats_governance_smoke(self):
        real_stats = load_notes_corpus_stats()
        if real_stats is None:
            self.skipTest("V4 sandbox notes_corpus_stats.json not present")
        box = BRepPrimAPI_MakeBox(50.0, 50.0, 12.0).Shape()
        res = generate_structured_engineering_notes(
            shape=box,
            analysis={"classification": {"part_family": "BLADE_IMPELLER"}, "intents": []},
            material_process="PLASTIC_INJECTION",
            material_grade="PBT+30%GF",
            corpus_stats_override=real_stats,
        )
        l1_cats = {n["category"] for n in res["tiers"][TIER_L1]}
        self.assertIn("ROHS_COMPLIANCE", l1_cats)
        self.assertEqual(l1_cats & L1_FORBIDDEN_CATEGORIES, set())
        l2_cats = {n["category"] for n in res["tiers"][TIER_L2]}
        self.assertIn("BALANCING_DYNAMIC", l2_cats)

    def test_l4_sanitizer_cjk_adjacent_ul94_resin_percent_email_path(self):
        stats = _build_synthetic_corpus_stats()
        box = BRepPrimAPI_MakeBox(20.0, 10.0, 5.0).Shape()
        res = generate_structured_engineering_notes(
            shape=box,
            material_grade="PBT+30%GF",
            corpus_stats_override=stats,
            reference_notes_override=[
                "須符合UL認證與CE標誌",
                "表面印製UL94V-0",
                "材質: PBT+30%GF",
                "聯絡 owner@acme.example 或參考 X:\\work\\secret\\spec.dxf",
            ],
        )
        l4_texts = [n["text"] for n in res["tiers"][TIER_L4]]
        joined = "\n".join(l4_texts)

        # 1. CJK-adjacent UL & CE sanitized cleanly
        self.assertNotRegex(joined, r"(?<![A-Za-z0-9])(?:UL|CE)(?![A-Za-z0-9])")
        self.assertIn("須符合[請確認安規標誌]認證與[請確認安規標誌]標誌", joined)

        # 2. UL94V-0 sanitized as flammability rating (NOT mangled as 94 Volts!)
        self.assertIn("表面印製[請確認防火等級]", joined)
        self.assertNotIn("94V", joined)
        self.assertNotIn("[請確認測試規格值]-0", joined)

        # 3. Glass-fiber % resin grade sanitized completely with zero dangling "%GF"
        self.assertNotIn("%GF", joined)
        self.assertNotIn("PBT+30", joined)
        self.assertIn("材料: [請確認新件指定材質牌號]", joined)

        # 4. Email & local Windows path redacted with placeholders
        self.assertNotIn("owner@acme.example", joined)
        self.assertNotIn("X:\\work\\secret", joined)
        self.assertIn("[請確認聯絡資訊]", joined)
        self.assertIn("[請確認檔案路徑]", joined)


class TestV4DerivedMaterialsEngine(unittest.TestCase):
    def test_parent_child_bom_4_statuses_substitutes_and_blind_isolation(self):
        with tempfile.TemporaryDirectory(prefix="v4_bom_test_") as td:
            db_path = Path(td) / "v4_bom.db"
            _seed_synthetic_v4_db(db_path)

            # 1. Exact part_no + revision match on 2DEMO5010X-R01 + similar drawing 2HIST6010X-R00.dxf
            res = resolve_derived_materials(
                part_no="2DEMO5010X",
                revision="R01",
                reference_drawing_file="2DEMO5010X-R01.dxf",
                similar_drawings=[{"drawing_file": "2HIST6010X-R00.dxf"}],
                present_3d_part_nos=["2DEMO5010X"],
                part_bbox_mm=[60.0, 60.0, 15.0],
                historical_db_path=db_path,
                include_blind=False,
            )

            by_pno = {it["part_no_norm"]: it for it in res["items"]}

            # Loaded 3D part 2DEMO5010X MUST be skipped (already present in 3D)
            self.assertNotIn("2DEMO5010X", by_pno)
            self.assertTrue(any(s["part_no_norm"] == "2DEMO5010X" for s in res["skipped_present_3d"]))

            # Sibling mechanical part A1 (2DEMO5020X) in exact parent-child BOM -> CONFIRMED_APPLICABLE!
            self.assertIn("2DEMO5020X", by_pno)
            self.assertEqual(by_pno["2DEMO5020X"]["status"], STATUS_CONFIRMED_APPLICABLE)
            self.assertEqual(by_pno["2DEMO5020X"]["parent_item_code"], "D1")
            self.assertEqual(by_pno["2DEMO5020X"]["parent_part_no"], "1DEMO5000X")
            self.assertTrue(len(by_pno["2DEMO5020X"]["companion_drawings"]) >= 1)
            # Raw server filesystem path MUST NOT be exposed; safe preview_url is exposed instead
            for cd in by_pno["2DEMO5020X"]["companion_drawings"]:
                self.assertNotIn("resolved_dxf_path", cd)
                self.assertIn("preview_url", cd)

            # Substitute A2 (2DEMO5021X) -> RECOMMENDED_UNCONFIRMED with substitute metadata!
            self.assertIn("2DEMO5021X", by_pno)
            self.assertEqual(by_pno["2DEMO5021X"]["status"], STATUS_RECOMMENDED_UNCONFIRMED)
            self.assertTrue(by_pno["2DEMO5021X"]["is_substitute"])
            self.assertEqual(by_pno["2DEMO5021X"]["substitute_group"], "A1")

            # Foam pad B1 (6S0000001X) -> RECOMMENDED_UNCONFIRMED + parametric 2D hint 60x40x1.5!
            foam = by_pno["6S0000001X"]
            self.assertEqual(foam["status"], STATUS_RECOMMENDED_UNCONFIRMED)
            self.assertTrue(foam["supports_parametric_2d"])
            self.assertEqual(foam["parametric_2d_hint"]["shape_type"], "RECTANGLE")
            self.assertAlmostEqual(foam["parametric_2d_hint"]["length_mm"], 60.0, places=2)
            self.assertAlmostEqual(foam["parametric_2d_hint"]["width_mm"], 40.0, places=2)
            self.assertAlmostEqual(foam["parametric_2d_hint"]["thickness_mm"], 1.5, places=2)
            self.assertGreater(len(foam["unknown_parameters_requiring_confirmation"]), 0)

            # Label E1 (8L0000001X) -> RECOMMENDED_UNCONFIRMED + LABEL_OUTLINE with ZERO unconfirmed markings!
            lbl = by_pno["8L0000001X"]
            self.assertEqual(lbl["status"], STATUS_RECOMMENDED_UNCONFIRMED)
            self.assertTrue(lbl["supports_parametric_2d"])
            self.assertEqual(lbl["parametric_2d_hint"]["shape_type"], "LABEL_OUTLINE")
            self.assertFalse(lbl["parametric_2d_hint"]["engineer_confirmed_markings"])
            self.assertIsNone(lbl["parametric_2d_hint"]["label_text_fields"])

            # Packaging F1 (9S0000001X) -> RECOMMENDED_UNCONFIRMED with fractional qty 1/20 = 0.05!
            pkg = by_pno["9S0000001X"]
            self.assertEqual(pkg["status"], STATUS_RECOMMENDED_UNCONFIRMED)
            self.assertAlmostEqual(pkg["qty"], 0.05, places=4)

            # Similar BOM item 2HIST6020X -> STRICTLY HISTORICAL_REFERENCE with mandatory warning!
            self.assertIn("2HIST6020X", by_pno)
            self.assertEqual(by_pno["2HIST6020X"]["status"], STATUS_HISTORICAL_REFERENCE)
            self.assertEqual(by_pno["2HIST6020X"]["applicability_warning"], HISTORICAL_REFERENCE_WARNING)

            # Note-referenced embedded shaft 2DEMO5088X -> HISTORICAL_REFERENCE!
            self.assertIn("2DEMO5088X", by_pno)
            self.assertEqual(by_pno["2DEMO5088X"]["status"], STATUS_HISTORICAL_REFERENCE)

            # 2. Revision mismatch MUST downgrade CONFIRMED_APPLICABLE -> HISTORICAL_REFERENCE!
            res_mismatch = resolve_derived_materials(
                part_no="2DEMO5010X",
                revision="R09",
                historical_db_path=db_path,
                include_blind=False,
            )
            by_pno_mm = {it["part_no_norm"]: it for it in res_mismatch["items"]}
            self.assertEqual(by_pno_mm["2DEMO5020X"]["status"], STATUS_HISTORICAL_REFERENCE)

            # 3. Strict Blind Hold-Out Isolation: 2BLND9010X returns 0 items when include_blind=False!
            res_blind_blocked = resolve_derived_materials(
                part_no="2BLND9010X",
                revision="R01",
                historical_db_path=db_path,
                include_blind=False,
            )
            self.assertEqual(len(res_blind_blocked["items"]), 0)
            self.assertTrue(res_blind_blocked["governance"]["blind_holdout_isolated"])

            # Explicitly enabling include_blind=True resolves the hold-out BOM for offline evaluation only
            res_blind_eval = resolve_derived_materials(
                part_no="2BLND9010X",
                revision="R01",
                historical_db_path=db_path,
                include_blind=True,
            )
            self.assertTrue(any(it["part_no_norm"] == "2BLND9020X" for it in res_blind_eval["items"]))

            # 4. CSV Export + Companion Pack ZIP directory isolation
            csv_str = export_derived_bom_csv(res["items"])
            self.assertIn("CONFIRMED_APPLICABLE", csv_str)
            self.assertIn("HISTORICAL_REFERENCE", csv_str)
            self.assertIn("RECOMMENDED_UNCONFIRMED", csv_str)

            gen_file = Path(td) / "verified_pad.dxf"
            gen_file.write_text("0\nEOF\n", encoding="utf-8")
            unver_file = Path(td) / "failed_pad.dxf"
            unver_file.write_text("0\nEOF\n", encoding="utf-8")
            ref_file = Path(td) / "2HIST6020X-R00.dxf"
            ref_file.write_text("0\nEOF\n", encoding="utf-8")

            zip_path = build_companion_download_zip(
                res["items"],
                generated_files=[
                    {"path": gen_file, "status": STATUS_GENERATED_VERIFIED},
                    {"path": unver_file, "status": STATUS_VERIFICATION_FAILED},
                ],
                historical_reference_files=[ref_file],
                out_zip_path=Path(td) / "pack.zip",
            )
            with zipfile.ZipFile(zip_path, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("derived_bom.csv", names)
                self.assertIn("manifest.json", names)
                self.assertIn("generated_verified/verified_pad.dxf", names)
                self.assertNotIn("generated_verified/failed_pad.dxf", names)
                self.assertIn("historical_reference/2HIST6020X-R00.dxf", names)
                self.assertIn("historical_reference/README_REFERENCE_ONLY.txt", names)


class TestV4Parametric2DSheetGenerator(unittest.TestCase):
    def test_rectangle_annular_label_and_negative_tamper_verification(self):
        with tempfile.TemporaryDirectory(prefix="v4_2d_sheets_") as td:
            tdir = Path(td)

            # 1. RECTANGLE with rounded corners and 4 mounting holes
            rect_spec = {
                "shape_type": "RECTANGLE",
                "part_name": "緩衝泡棉墊片",
                "length_mm": 64.0,
                "width_mm": 42.0,
                "corner_radius_mm": 3.0,
                "thickness_mm": 1.5,
                "material": "黑色導電泡棉",
                "holes": [
                    (8.0, 8.0, 4.2),
                    (56.0, 8.0, 4.2),
                    (56.0, 34.0, 4.2),
                    (8.0, 34.0, 4.2),
                ],
            }
            rect_res = generate_parametric_2d_sheet(rect_spec, tdir / "rect", stem="foam_pad", render_visuals=True)
            self.assertEqual(rect_res["status"], STATUS_GENERATED_VERIFIED, rect_res["verification"])
            self.assertTrue(rect_res["passed"])
            self.assertEqual(rect_res["verification"]["checks"]["dxf_audit"]["errors"], 0)
            self.assertEqual(rect_res["verification"]["checks"]["dxf_audit"]["fixes"], 0)
            self.assertTrue(Path(rect_res["svg_path"]).is_file())
            self.assertTrue(Path(rect_res["png_path"]).is_file())
            self.assertGreater(Path(rect_res["png_path"]).stat().st_size, 5000)
            self.assertGreater(len(rect_res["unknown_parameters_requiring_confirmation"]), 0)

            # 2. ANNULAR_RING with OD=60, ID=24 and 4 bolt-circle holes on PCD=42
            ring_spec = {
                "shape_type": "ANNULAR_RING",
                "part_name": "麥拉絕緣墊圈",
                "outer_diameter_mm": 60.0,
                "inner_diameter_mm": 24.0,
                "thickness_mm": 0.25,
                "bolt_circle_holes": {
                    "pcd_mm": 42.0,
                    "count": 4,
                    "hole_diameter_mm": 4.0,
                    "start_angle_deg": 45.0,
                },
            }
            ring_res = generate_parametric_2d_sheet(ring_spec, tdir / "ring", stem="mylar_ring", render_visuals=False)
            self.assertEqual(ring_res["status"], STATUS_GENERATED_VERIFIED, ring_res["verification"])
            self.assertEqual(ring_res["verification"]["measured_summary"]["holes_count"], 4)

            # 3. LABEL_OUTLINE strict safety guard (even if caller passes unconfirmed legacy part_no / UL!)
            lbl_spec = {
                "shape_type": "LABEL_OUTLINE",
                "part_name": "產品規格標籤 8L0000001X UL",
                "length_mm": 40.0,
                "width_mm": 22.0,
                "corner_radius_mm": 2.0,
                "material": "黑色霧面 PET 標籤",
                "engineer_confirmed_markings": False,
                "label_text_fields": {
                    "part_no_text": "1DEMO5000X-R01",
                    "barcode_text": "BARCODE:1234567890",
                    "safety_marks": "UL CE UKCA",
                },
            }
            lbl_res = generate_parametric_2d_sheet(lbl_spec, tdir / "label", stem="safe_label", render_visuals=True)
            self.assertEqual(lbl_res["status"], STATUS_GENERATED_VERIFIED, lbl_res["verification"])
            doc_lbl = ezdxf.readfile(lbl_res["dxf_path"])
            all_lbl_txt = "\n".join(
                (e.plain_text() if e.dxftype() == "MTEXT" else e.dxf.text)
                for e in doc_lbl.modelspace()
                if e.dxftype() in ("TEXT", "MTEXT")
            )
            self.assertIn("[待工程師確認料號]", all_lbl_txt)
            self.assertIn("[待確認條碼區]", all_lbl_txt)
            self.assertNotIn("1DEMO5000X", all_lbl_txt)
            self.assertNotIn("8L0000001X", all_lbl_txt)
            self.assertNotIn("BARCODE:1234567890", all_lbl_txt)

            # 4. NEGATIVE TAMPER TESTS: verify `verify_parametric_2d_sheet_dxf` catches defects!
            # 4a. Tamper hole coordinate (+0.25mm)
            tamper_hole_pos = tdir / "tamper_hole_pos.dxf"
            d1 = ezdxf.readfile(rect_res["dxf_path"])
            c0 = [e for e in d1.modelspace().query("CIRCLE") if e.dxf.layer == "VISIBLE"][0]
            c0.dxf.center = (c0.dxf.center.x + 0.25, c0.dxf.center.y, 0.0)
            d1.saveas(str(tamper_hole_pos))
            v1 = verify_parametric_2d_sheet_dxf(tamper_hole_pos, rect_spec)
            self.assertFalse(v1["passed"])
            self.assertEqual(v1["status"], STATUS_VERIFICATION_FAILED)
            self.assertFalse(v1["checks"]["holes_verified"]["passed"])

            # 4b. Tamper hole diameter (+0.30mm)
            tamper_hole_dia = tdir / "tamper_hole_dia.dxf"
            d2 = ezdxf.readfile(rect_res["dxf_path"])
            c2 = [e for e in d2.modelspace().query("CIRCLE") if e.dxf.layer == "VISIBLE"][0]
            c2.dxf.radius = float(c2.dxf.radius) + 0.15
            d2.saveas(str(tamper_hole_dia))
            v2 = verify_parametric_2d_sheet_dxf(tamper_hole_dia, rect_spec)
            self.assertFalse(v2["passed"])
            self.assertFalse(v2["checks"]["holes_verified"]["passed"])

            # 4c. Tamper outer contour closure (unclose LWPOLYLINE)
            tamper_unclosed = tdir / "tamper_unclosed.dxf"
            d3 = ezdxf.readfile(rect_res["dxf_path"])
            p3 = [e for e in d3.modelspace().query("LWPOLYLINE") if e.dxf.layer == "VISIBLE"][0]
            p3.closed = False
            d3.saveas(str(tamper_unclosed))
            v3 = verify_parametric_2d_sheet_dxf(tamper_unclosed, rect_spec)
            self.assertFalse(v3["passed"])
            self.assertFalse(v3["checks"]["outer_contour_closed_and_dimensions"]["passed"])

            # 4d. Tamper outer dimension (scale contour beyond 0.01mm tolerance)
            tamper_dim = tdir / "tamper_dim.dxf"
            d4 = ezdxf.readfile(rect_res["dxf_path"])
            p4 = [e for e in d4.modelspace().query("LWPOLYLINE") if e.dxf.layer == "VISIBLE"][0]
            p4.scale_uniform(1.02)
            d4.saveas(str(tamper_dim))
            v4 = verify_parametric_2d_sheet_dxf(tamper_dim, rect_spec)
            self.assertFalse(v4["passed"])
            self.assertFalse(v4["checks"]["outer_contour_closed_and_dimensions"]["passed"])

            # 4e. Tamper label by injecting unconfirmed legacy part_no + UL mark
            tamper_mark = tdir / "tamper_mark.dxf"
            d5 = ezdxf.readfile(lbl_res["dxf_path"])
            d5.modelspace().add_text("1DEMO5000X UL", dxfattribs={"layer": "MARKING_PLACEHOLDER", "height": 2.0})
            d5.saveas(str(tamper_mark))
            v5 = verify_parametric_2d_sheet_dxf(tamper_mark, lbl_spec)
            self.assertFalse(v5["passed"])
            self.assertFalse(v5["checks"]["marking_safety_guard"]["passed"])

    def test_cjk_line_wrap_avoids_leading_punctuation(self):
        wrapped = _wrap_cjk_line("4. 待工程師確認項目: 厚度公差 (例如 ±0.10 mm)、離型紙捲向 / 撕手方向、背膠剝離強度。", 30.0)
        self.assertGreaterEqual(len(wrapped), 2)
        for line in wrapped[1:]:
            self.assertFalse(
                line.startswith(("、", "。", "，", "；", "：", ")")),
                f"Wrapped continuation line must not start with closing/enumeration punctuation: {line!r}",
            )


class TestV4LabFastApiIntegration(unittest.TestCase):
    def test_v4_routes_registered_and_end_to_end(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from web_app.backend import server as backend_server
        from web_app.backend.account_api import require_user
        from web_app.backend.identity_store import CurrentUser
        from web_app.backend.v4_lab_api import router as v4_router

        # Verify server.py mounted /api/v4/* while keeping /api/v3/* backward compatible
        registered_paths = {getattr(r, "path", "") for r in backend_server.app.routes}
        self.assertIn("/api/v4/lab-info", registered_paths)
        self.assertIn("/api/v4/generate-notes", registered_paths)
        self.assertIn("/api/v4/derived-materials", registered_paths)
        self.assertIn("/api/v4/derived-materials/generate-2d", registered_paths)
        self.assertIn("/api/v4/derived-materials/download-pack", registered_paths)
        self.assertIn("/api/v3/analyse", registered_paths)
        self.assertIn("/api/v3/render", registered_paths)

        # Standalone FastAPI TestClient scoped to isolated temp DB & output root
        with tempfile.TemporaryDirectory(prefix="v4_api_test_") as td:
            tdir = Path(td)
            db_path = tdir / "v4_api_sandbox.db"
            stats_path = tdir / "notes_stats.json"
            _seed_synthetic_v4_db(db_path)
            stats_path.write_text(json.dumps(_build_synthetic_corpus_stats()), encoding="utf-8")

            dummy_user = CurrentUser(
                id="usr_test_v4",
                email="engineer@acme.example",
                username="engineer",
                display_name="Test Engineer",
                role="ENGINEER",
                is_active=True,
                must_change_password=False,
            )

            app = FastAPI()
            app.include_router(v4_router)
            app.dependency_overrides[require_user] = lambda: dummy_user

            import os
            from web_app.backend import v4_lab_api

            old_db = os.environ.get("CAD_V4_HISTORICAL_DB")
            old_stats = os.environ.get("CAD_V4_NOTES_STATS")
            old_out_fn = v4_lab_api._v4_output_root
            os.environ["CAD_V4_HISTORICAL_DB"] = str(db_path)
            os.environ["CAD_V4_NOTES_STATS"] = str(stats_path)
            v4_lab_api._v4_output_root = lambda: tdir / "out"
            try:
                client = TestClient(app)

                # 1. GET /api/v4/lab-info
                r_info = client.get("/api/v4/lab-info")
                self.assertEqual(r_info.status_code, 200)
                info = r_info.json()
                self.assertEqual(info["engine_edition"], "V4_LAB")
                self.assertTrue(info["sandbox_isolated"])
                self.assertEqual(info["bom_count"], 3)
                self.assertEqual(info["bom_non_blind_count"], 2)

                # 2. POST /api/v4/generate-notes
                r_notes = client.post(
                    "/api/v4/generate-notes",
                    json={
                        "part_family": "BLADE_IMPELLER",
                        "material_process": "PLASTIC_INJECTION",
                        "material_grade": "UNKNOWN",
                        "reference_drawing_file": "2DEMO5010X-R01.dxf",
                        "analysis_override": {
                            "classification": {"part_family": "BLADE_IMPELLER"},
                            "aag_summary": {"bbox_size": [60.0, 60.0, 15.0], "volume_mm3": 12000.0},
                            "intents": [],
                        },
                    },
                )
                self.assertEqual(r_notes.status_code, 200)
                ndata = r_notes.json()
                self.assertTrue(ndata["governance"]["unconfirmed_mass_blocked"])
                self.assertIsNone(ndata["mass_estimate"]["estimated_mass_g"])
                self.assertGreaterEqual(len(ndata["drawing_ready_notes"]), 2)

                # 3. POST /api/v4/derived-materials
                r_dm = client.post(
                    "/api/v4/derived-materials",
                    json={
                        "part_no": "2DEMO5010X",
                        "revision": "R01",
                        "reference_drawing_file": "2DEMO5010X-R01.dxf",
                        "similar_drawings": [{"drawing_file": "2HIST6010X-R00.dxf"}],
                    },
                )
                self.assertEqual(r_dm.status_code, 200)
                dm = r_dm.json()
                self.assertTrue(dm["governance"]["blind_holdout_isolated"])
                self.assertGreaterEqual(dm["status_counts"][STATUS_CONFIRMED_APPLICABLE], 1)
                self.assertGreaterEqual(dm["status_counts"][STATUS_HISTORICAL_REFERENCE], 1)
                self.assertGreaterEqual(dm["status_counts"][STATUS_RECOMMENDED_UNCONFIRMED], 1)
                # Ensure zero raw server paths leaked in API payload
                self.assertNotIn("resolved_dxf_path", r_dm.text)

                # 4. POST /api/v4/derived-materials/generate-2d
                r_gen = client.post(
                    "/api/v4/derived-materials/generate-2d",
                    json={
                        "shape_type": "RECTANGLE",
                        "part_name": "導熱墊片-DEMO",
                        "length_mm": 50.0,
                        "width_mm": 30.0,
                        "corner_radius_mm": 2.0,
                        "thickness_mm": 1.0,
                        "holes": [{"cx": 10.0, "cy": 15.0, "diameter_mm": 3.5}, {"cx": 40.0, "cy": 15.0, "diameter_mm": 3.5}],
                    },
                )
                self.assertEqual(r_gen.status_code, 200)
                gdata = r_gen.json()
                self.assertEqual(gdata["status"], STATUS_GENERATED_VERIFIED)
                self.assertTrue(gdata["passed"])
                self.assertIn("dxf", gdata["files"])
                self.assertIn("svg", gdata["files"])
                self.assertIn("png", gdata["files"])

                # Fetch generated SVG via scoped route
                r_svg = client.get(gdata["files"]["svg"])
                self.assertEqual(r_svg.status_code, 200)
                self.assertIn("<svg", r_svg.text)

                # 5. POST /api/v4/derived-materials/download-pack
                r_zip = client.post(
                    "/api/v4/derived-materials/download-pack",
                    json={
                        "derived_items": dm["items"],
                        "sheet_ids": [gdata["sheet_id"]],
                        "pack_name": "demo_pack",
                    },
                )
                self.assertEqual(r_zip.status_code, 200)
                self.assertEqual(r_zip.headers.get("content-type"), "application/zip")
                with zipfile.ZipFile(io.BytesIO(r_zip.content), "r") as zf:
                    znames = zf.namelist()
                    self.assertIn("derived_bom.csv", znames)
                    self.assertIn("manifest.json", znames)
                    self.assertTrue(any(n.startswith("generated_verified/") and n.endswith(".dxf") for n in znames))
            finally:
                v4_lab_api._v4_output_root = old_out_fn
                if old_db is None:
                    os.environ.pop("CAD_V4_HISTORICAL_DB", None)
                else:
                    os.environ["CAD_V4_HISTORICAL_DB"] = old_db
                if old_stats is None:
                    os.environ.pop("CAD_V4_NOTES_STATS", None)
                else:
                    os.environ["CAD_V4_NOTES_STATS"] = old_stats

    def test_download_pack_blocks_arbitrary_file_read_and_blind_holdout_dxf(self):
        """Regression test for Blocker 1 + Quick Polish #1 & #2:
        - Untrusted `resolved_dxf_path` in client JSON MUST NEVER be read into ZIP.
        - Blind hold-out drawings & admin_disabled drawings MUST be blocked from both
          `resolve_derived_materials` note scanning and `download-pack`.
        - Valid non-blind active DB `.dxf` files ARE cleanly included in `historical_reference/`.
        """
        import os
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from web_app.backend import v4_lab_api
        from web_app.backend.account_api import require_user
        from web_app.backend.identity_store import CurrentUser
        from web_app.backend.v4_lab_api import router as v4_router

        with tempfile.TemporaryDirectory(prefix="v4_sec_test_") as td:
            tdir = Path(td)
            db_path = tdir / "v4_sec_sandbox.db"
            ref_dir = tdir / "dxf_reference"
            ref_dir.mkdir(parents=True, exist_ok=True)

            # Secret file outside reference dir that an attacker tries to exfiltrate via resolved_dxf_path
            secret_file = tdir / "secret_runtime.env"
            secret_file.write_text("TOP_SECRET_TOKEN=DO_NOT_EXFILTRATE\n", encoding="utf-8")

            # Legitimate active non-blind DXF, blind hold-out DXF, and admin-disabled DXF on disk
            valid_dxf = ref_dir / "2DEMO5020X-R01.dxf"
            valid_dxf.write_text("0\nSECTION\n2\nENTITIES\n0\nENDSEC\n0\nEOF\n", encoding="utf-8")
            blind_dxf = ref_dir / "2BLND9020X-R01.dxf"
            blind_dxf.write_text("0\nSECTION\n2\nENTITIES\n0\nENDSEC\n0\nEOF\n", encoding="utf-8")
            disabled_dxf = ref_dir / "2DISA7000X-R00.dxf"
            disabled_dxf.write_text("0\nSECTION\n2\nENTITIES\n0\nENDSEC\n0\nEOF\n", encoding="utf-8")

            store = _seed_synthetic_v4_db(db_path)
            with contextlib.closing(store._connect()) as conn:
                conn.execute(
                    "UPDATE drawings SET dxf_path = ? WHERE drawing_file = '2DEMO5020X-R01.dxf'",
                    (str(valid_dxf),),
                )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO drawings (
                        drawing_file, dxf_path, part_number, part_family, material_process,
                        drawing_domain, batch_id, scheme_id, admin_disabled
                    ) VALUES (?, ?, '2BLND9020X', 'CASING', 'PLASTIC_INJECTION', 'CORE_MECHANICAL', 'TEST_SEED', 'COMPANY_MAIN', 0)
                    """,
                    ("2BLND9020X-R01.dxf", str(blind_dxf)),
                )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO drawings (
                        drawing_file, dxf_path, part_number, part_family, material_process,
                        drawing_domain, batch_id, scheme_id, admin_disabled
                    ) VALUES (?, ?, '2DISA7000X', 'CASING', 'PLASTIC_INJECTION', 'CORE_MECHANICAL', 'TEST_SEED', 'COMPANY_MAIN', 1)
                    """,
                    ("2DISA7000X-R00.dxf", str(disabled_dxf)),
                )
                conn.commit()
            # Rebuild links so 2BLND9020X-R01.dxf is linked exclusively to blind BOM_BLIND_SECRET
            store.rebuild_bom_drawing_links(batch_id="TEST_BOM_BATCH")
            # Seed a note on the blind drawing referencing a hidden part number
            store.upsert_drawing_notes(
                "2BLND9020X-R01.dxf",
                [{"item_index": 1, "clean_text": "盲測埋入件料號: 2BLND9099X-R00"}],
                batch_id="TEST_SEED",
            )

            # Quick Polish #2: blind reference_drawing_file notes MUST NOT leak when include_blind=False!
            dm_blind_notes = resolve_derived_materials(
                reference_drawing_file="2BLND9020X-R01.dxf",
                historical_db_path=db_path,
                include_blind=False,
            )
            self.assertEqual(len(dm_blind_notes["items"]), 0)

            dummy_user = CurrentUser(
                id="usr_sec_v4",
                email="sec@acme.example",
                username="sec",
                display_name="Sec Tester",
                role="ENGINEER",
                is_active=True,
                must_change_password=False,
            )
            app = FastAPI()
            app.include_router(v4_router)
            app.dependency_overrides[require_user] = lambda: dummy_user

            old_db = os.environ.get("CAD_V4_HISTORICAL_DB")
            old_out_fn = v4_lab_api._v4_output_root
            os.environ["CAD_V4_HISTORICAL_DB"] = str(db_path)
            v4_lab_api._v4_output_root = lambda: tdir / "out"
            try:
                client = TestClient(app)

                # Attack 1: arbitrary file read via untrusted resolved_dxf_path (fake.dxf + secret_runtime.env)
                r_attack = client.post(
                    "/api/v4/derived-materials/download-pack",
                    json={
                        "derived_items": [
                            {
                                "part_no": "FAKE",
                                "companion_drawings": [
                                    {"resolved_dxf_path": str(secret_file), "drawing_file": "fake.dxf"},
                                    {"resolved_dxf_path": str(secret_file), "drawing_file": "../secret_runtime.env"},
                                    {"resolved_dxf_path": str(blind_dxf), "drawing_file": "2BLND9020X-R01.dxf"},
                                    {"resolved_dxf_path": str(disabled_dxf), "drawing_file": "2DISA7000X-R00.dxf"},
                                ],
                            }
                        ],
                        "include_historical_references": True,
                        "pack_name": "sec_attack_pack",
                    },
                )
                self.assertEqual(r_attack.status_code, 200)
                with zipfile.ZipFile(io.BytesIO(r_attack.content), "r") as zf:
                    names = zf.namelist()
                    self.assertFalse(any("secret_runtime.env" in n for n in names), f"Secret leaked: {names}")
                    self.assertFalse(any("2BLND9020X" in n for n in names), f"Blind DXF leaked: {names}")
                    self.assertFalse(any("2DISA7000X" in n for n in names), f"Disabled DXF leaked: {names}")
                    self.assertFalse(any(n.startswith("historical_reference/") for n in names), f"Unexpected ref files: {names}")

                # Attack 2 + Valid Case: spoofed resolved_dxf_path alongside real DB drawing_file ->
                # ignores spoofed secret_file and resolves legitimate DB DXF server-side ONLY!
                r_valid = client.post(
                    "/api/v4/derived-materials/download-pack",
                    json={
                        "derived_items": [
                            {
                                "part_no": "2DEMO5020X",
                                "companion_drawings": [
                                    {"resolved_dxf_path": str(secret_file), "drawing_file": "2DEMO5020X-R01.dxf"},
                                ],
                            }
                        ],
                        "include_historical_references": True,
                        "pack_name": "valid_ref_pack",
                    },
                )
                self.assertEqual(r_valid.status_code, 200)
                with zipfile.ZipFile(io.BytesIO(r_valid.content), "r") as zf:
                    names = set(zf.namelist())
                    self.assertIn("historical_reference/2DEMO5020X-R01.dxf", names)
                    self.assertIn("historical_reference/README_REFERENCE_ONLY.txt", names)
                    self.assertFalse(any("secret_runtime.env" in n for n in names))
                    dxf_content = zf.read("historical_reference/2DEMO5020X-R01.dxf").decode("utf-8")
                    self.assertNotIn("TOP_SECRET_TOKEN", dxf_content)
            finally:
                v4_lab_api._v4_output_root = old_out_fn
                if old_db is None:
                    os.environ.pop("CAD_V4_HISTORICAL_DB", None)
                else:
                    os.environ["CAD_V4_HISTORICAL_DB"] = old_db

    def test_zero_experimental_lab_runtime_imports(self):
        leaked = [m for m in sys.modules if "experimental_lab" in m]
        self.assertEqual(leaked, [], f"Zero experimental_lab runtime imports allowed: {leaked}")


if __name__ == "__main__":
    unittest.main()
