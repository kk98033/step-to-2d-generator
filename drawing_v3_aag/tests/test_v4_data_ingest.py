"""Unit tests for V4 Data & BOM Ingestion Pipeline (`bom_store.py` & `ingest_new_new_data_v4.py`).

Covers:
1. Zero `experimental_lab` runtime or static import dependency.
2. CP950 / GBK / UTF-8 zip filename repair, mojibake recovery, and Windows long/illegal path safety.
3. Structured parent-child BOM hierarchy parsing (multi-level, substitutes, fractional qty, units, rev).
4. Full per-item DXF Notes extraction (MTEXT + stacked TEXT) and sanitized corpus statistics
   (verifying redaction of company names, internal spec IDs, part numbers, paths, and emails).
5. Idempotent re-import and atomic `rollback_batch()` leaving zero orphaned rows across all tables.
6. Blind hold-out isolation, runtime protected-parts loading, and path safety guardrails.
"""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import sys
import tempfile
import zipfile
from pathlib import Path

import ezdxf
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from drawing_v3_aag.historical_v3.bom_store import (
    BomAndNotesStoreV4,
    classify_note_category,
    extract_dxf_notes_items,
    extract_part_no_and_rev,
    extract_product_code,
    parse_assembly_expression,
    parse_bom_document_hierarchy,
    parse_qty_and_unit,
    redact_sensitive_note_text,
)
from drawing_v3_aag.historical_v3.ingest_new_new_data_v4 import (
    _assert_safe_paths,
    _stream_extract_zip,
    build_safe_extract_path,
    load_protected_blind_parts,
    repair_zip_filename,
    sanitize_relative_path,
)


# =============================================================================
# 1. Zero `experimental_lab` Dependency Guard
# =============================================================================

def test_zero_experimental_lab_imports():
    leaked = [m for m in sys.modules if "experimental_lab" in m]
    assert leaked == [], f"Unexpected experimental_lab runtime import: {leaked}"

    for rel in (
        "drawing_v3_aag/historical_v3/bom_store.py",
        "drawing_v3_aag/historical_v3/ingest_new_new_data_v4.py",
    ):
        src_path = REPO_ROOT / rel
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "experimental_lab" not in alias.name, f"Forbidden import in {rel}: {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert "experimental_lab" not in mod, f"Forbidden import-from in {rel}: {mod}"


# =============================================================================
# 2. CP950 / GBK / UTF-8 Zip Filename Repair & Path Safety
# =============================================================================

def test_zip_filename_repair_cp950_gbk_utf8_and_mojibake():
    # Pure ASCII
    fixed, mode = repair_zip_filename("0X00002BB000-R00.stp", flag_bits=0)
    assert fixed == "0X00002BB000-R00.stp"
    assert mode == "ASCII"

    # Valid UTF-8 flagged entry
    orig_trad = "氣冷NB模組/3D圖檔/葉輪組合_1DEMO5000X.stp"
    fixed, mode = repair_zip_filename(orig_trad, flag_bits=0x800)
    assert fixed == orig_trad
    assert mode == "UTF8_FLAG"

    # Non-UTF8 zip entry with CP950 bytes misdecoded by zipfile as CP437
    cp950_bytes = orig_trad.encode("cp950")
    garbled_cp437 = cp950_bytes.decode("cp437")
    fixed, mode = repair_zip_filename(garbled_cp437, flag_bits=0)
    assert fixed == orig_trad
    assert mode == "REPAIRED_CP950"

    # Double-encoded CP437 mojibake inside a UTF-8-flagged zip entry
    fixed2, mode2 = repair_zip_filename(garbled_cp437, flag_bits=0x800)
    assert fixed2 == orig_trad
    assert mode2 == "REPAIRED_MOJIBAKE_CP950"

    # Raw UTF-8 bytes stored without flag_bits 0x800
    utf8_garbled = orig_trad.encode("utf-8").decode("cp437")
    fixed3, mode3 = repair_zip_filename(utf8_garbled, flag_bits=0)
    assert fixed3 == orig_trad
    assert mode3 == "REPAIRED_UTF8"


def test_windows_illegal_chars_zip_slip_and_long_paths():
    parts = sanitize_relative_path("../../dir:bad/file*name?.stp.")
    assert ".." not in parts
    assert parts == ["dir_bad", "file_name_.stp"]

    with tempfile.TemporaryDirectory(prefix="v4_path_test_") as td:
        root = Path(td)
        deep_parts = ["VeryLongFolderName_" + ("A" * 50) for _ in range(6)] + ["1DEMO5000X-R02.stp"]
        safe = build_safe_extract_path(root, deep_parts, max_full_len=235)
        assert len(str(safe)) <= 235
        assert safe.name == "1DEMO5000X-R02.stp"

        # Round-trip real zip containing CP950-encoded filename without UTF-8 flag
        zp = root / "cp950_test.zip"
        target_rel = "液水冷產品/冷板3D/0X00001AA000-A04.stp"
        raw_name_cp437 = target_rel.encode("cp950").decode("cp437")
        with zipfile.ZipFile(zp, "w") as zf:
            zi = zipfile.ZipInfo(raw_name_cp437)
            zi.flag_bits &= ~0x800
            zf.writestr(zi, b"ISO-10303-21;\nEND-ISO-10303-21;\n")

        out_dir = root / "out"
        res = _stream_extract_zip(zp, out_dir)
        assert res["extracted"] == 1
        assert res["repaired_names"] == 1
        assert (out_dir / "液水冷產品" / "冷板3D" / "0X00001AA000-A04.stp").is_file()


# =============================================================================
# 3. Parent-Child BOM Hierarchy, Substitutes, Qty & Units
# =============================================================================

def _sample_bom_record(
    *,
    bom_id: str = "bom_mod9_test",
    product_no: str = "0MOD90000X",
    revision: str = "R02",
    family: str = "NB",
    case_name: str = "MOD9",
) -> dict:
    return {
        "id": bom_id,
        "filename": f"BOM-{product_no}-{revision}.xls",
        "product_no": product_no,
        "revision": revision,
        "family": family,
        "case": case_name,
        "source": "UNIT_TEST",
        "old": False,
        "sheets": [
            {
                "sheet": "BOM",
                "title": f"{product_no} THERMAL MODULE B.O.M.",
                "customer": "ACME_CUST",
                "machine": "M1",
                "doc_no": "DOC-01-999",
                "sections": [
                    {
                        "label": "材料",
                        "rows": [
                            {
                                "item": "A1",
                                "part_no": "0HMD91030X",
                                "rev3d": "R00",
                                "rev2d": "R00",
                                "name": "導熱管",
                                "spec": "C1020 D8",
                                "qty": "1",
                                "supplier": "SupplierA",
                                "assembly": "",
                                "note": "主料",
                            },
                            {
                                "item": "A2",
                                "part_no": "2MOD91030X",
                                "rev3d": "R00=A00",
                                "rev2d": "R00=A01",
                                "name": "導熱管",
                                "spec": "C1020 D8",
                                "qty": "1",
                                "supplier": "SupplierB",
                                "assembly": "",
                                "note": "A1替代料",
                            },
                            {
                                "item": "A3",
                                "part_no": "6S0000001X",
                                "rev3d": "",
                                "rev2d": "",
                                "name": "塑膠粒子",
                                "spec": "PBT-GF30",
                                "qty": "52.74",
                                "supplier": "",
                                "assembly": "",
                                "note": "單位:g",
                            },
                            {
                                "item": "A4",
                                "part_no": "6S0000002X",
                                "rev3d": "",
                                "rev2d": "",
                                "name": "塑膠粒子",
                                "spec": "PBT-ALT",
                                "qty": "52.74",
                                "supplier": "",
                                "assembly": "",
                                "note": "A3替用料/單位g",
                            },
                            {
                                "item": "A12",
                                "part_no": "2MOD92020X",
                                "rev3d": "R00",
                                "rev2d": "R00",
                                "name": "銅片",
                                "spec": "C1100 T0.2",
                                "qty": "1",
                                "supplier": "",
                                "assembly": "",
                                "note": "",
                            },
                        ],
                    },
                    {
                        "label": "耗材",
                        "rows": [
                            {
                                "item": "B1",
                                "part_no": "7SDEMO010X",
                                "rev3d": "",
                                "rev2d": "",
                                "name": "錫膏",
                                "spec": "SnBi",
                                "qty": "1.5",
                                "supplier": "",
                                "assembly": "",
                                "note": "單位:g",
                            }
                        ],
                    },
                    {
                        "label": "成品/半成品",
                        "rows": [
                            {
                                "item": "C1",
                                "part_no": "1MOD92020X",
                                "rev3d": "R00",
                                "rev2d": "R00",
                                "name": "彈片",
                                "spec": "C1100",
                                "qty": "1",
                                "supplier": "",
                                "assembly": "A12",
                                "note": "",
                            },
                            {
                                "item": "C2",
                                "part_no": "1MOD92000X",
                                "rev3d": "R00=A02",
                                "rev2d": "R02",
                                "name": "錫銲組合",
                                "spec": "",
                                "qty": "1",
                                "supplier": "",
                                "assembly": "C1+A1(A2)+A3(SupplierA)",
                                "note": "",
                            },
                            {
                                "item": "D2",
                                "part_no": product_no,
                                "rev3d": "R01",
                                "rev2d": revision,
                                "name": "散熱器組合",
                                "spec": "",
                                "qty": "1",
                                "supplier": "",
                                "assembly": "C2+B1",
                                "note": "",
                            },
                        ],
                    },
                    {
                        "label": "包裝",
                        "rows": [
                            {
                                "item": "E1",
                                "part_no": "9S7000001X",
                                "rev3d": "",
                                "rev2d": "",
                                "name": "紙箱",
                                "spec": "530*350*235",
                                "qty": "2/60",
                                "supplier": "",
                                "assembly": "",
                                "note": "",
                            }
                        ],
                    },
                ],
            }
        ],
    }


def test_bom_hierarchy_substitutes_qty_unit_and_codes():
    assert extract_product_code("0X00001AA000") == "X00001"
    assert extract_product_code("0X00002BB000") == "X00002"
    assert extract_product_code("1DEMO5000X") == "DEMO"
    assert extract_product_code("6S0000001X") == ""
    assert extract_part_no_and_rev("blade_assy-1demo5000x_a02.stp") == ("1DEMO5000X", "A02")

    prim, subs = parse_assembly_expression("C1+A1(A2)+A3(A4/A5)(SupplierA)+B1")
    assert prim == ["C1", "A1", "A3", "B1"]
    assert subs == [("A1", "A2"), ("A3", "A4"), ("A3", "A5")]

    q, qraw, u = parse_qty_and_unit("2/60", note="")
    assert qraw == "2/60"
    assert q == pytest.approx(2.0 / 60.0, rel=1e-5)
    assert u == "pcs"

    q2, _, u2 = parse_qty_and_unit("52.74", note="A3替用料/單位g")
    assert q2 == pytest.approx(52.74)
    assert u2 == "g"

    parsed = parse_bom_document_hierarchy(_sample_bom_record())
    assert parsed["document"]["product_code"] == "MOD9"
    by_code = {it["item_code"]: it for it in parsed["items"]}

    # Verify exact multi-level hierarchy: D2 (lvl 0) -> C2, B1, E1 (lvl 1) -> C1, A1, A2, A3, A4 (lvl 2) -> A12 (lvl 3)
    assert by_code["D2"]["level"] == 0
    assert by_code["D2"]["parent_item_id"] is None

    assert by_code["C2"]["level"] == 1
    assert by_code["C2"]["parent_item_id"] == by_code["D2"]["item_id"]

    assert by_code["B1"]["level"] == 1
    assert by_code["B1"]["parent_item_id"] == by_code["D2"]["item_id"]
    assert by_code["B1"]["unit"] == "g"

    assert by_code["C1"]["level"] == 2
    assert by_code["C1"]["parent_item_id"] == by_code["C2"]["item_id"]

    assert by_code["A1"]["level"] == 2
    assert by_code["A1"]["substitute_group"] == "A1"
    assert by_code["A1"]["is_substitute"] == 0

    assert by_code["A2"]["level"] == 2
    assert by_code["A2"]["parent_item_id"] == by_code["C2"]["item_id"]
    assert by_code["A2"]["substitute_group"] == "A1"
    assert by_code["A2"]["is_substitute"] == 1
    assert by_code["A2"]["rev3d"] == "R00"

    # A4 wasn't named in C2's assembly formula, only in A4's note ('A3替用料'), so it inherits A3's parent & level
    assert by_code["A4"]["substitute_group"] == "A3"
    assert by_code["A4"]["is_substitute"] == 1
    assert by_code["A4"]["parent_item_id"] == by_code["C2"]["item_id"]
    assert by_code["A4"]["level"] == 2
    assert by_code["A4"]["unit"] == "g"

    assert by_code["A12"]["level"] == 3
    assert by_code["A12"]["parent_item_id"] == by_code["C1"]["item_id"]

    # Packaging E1 attaches under root D2 with fractional qty preserved
    assert by_code["E1"]["level"] == 1
    assert by_code["E1"]["parent_item_id"] == by_code["D2"]["item_id"]
    assert by_code["E1"]["qty_raw"] == "2/60"
    assert by_code["E1"]["qty"] == pytest.approx(2.0 / 60.0, rel=1e-5)

    assert len(parsed["edges"]) >= 6


# =============================================================================
# 4. DXF Full Notes Extraction & Sanitized Corpus Stats (Zero Sensitive Leaks)
# =============================================================================

def test_dxf_notes_extraction_and_corpus_stats_sanitization():
    with tempfile.TemporaryDirectory(prefix="v4_notes_test_") as td:
        tdir = Path(td)
        dxf_p = tdir / "1DEMO5000X-R02.dxf"
        doc = ezdxf.new("R2018")
        msp = doc.modelspace()
        msp.add_mtext(
            r"PS:\P1.使用材料及製程需符合RoHS2.0無鹵要求,及ACME #DOC-01-999與甲乙公司FQ9-999之規定"
            r"\P2.未註明公差依ISO 2768-m, 角度±0.5°, 參考料號0X99999AA000及2DEMO1060X-R00"
            r"\P3.須符合ISO 1940平衡質量等級G6.3之規範, contact eng@acme-example.com C:\secret\file.dwg",
            dxfattribs={"insert": (10.0, 200.0)},
        )
        # Also test stacked single-line TEXT cluster
        msp.add_text("NOTES:", dxfattribs={"insert": (10.0, 120.0), "height": 3.0})
        msp.add_text("1. 銳角去毛刺不可有毛邊", dxfattribs={"insert": (10.0, 114.0), "height": 3.0})
        msp.add_text("2. 表面鍍鎳處理 3-5um", dxfattribs={"insert": (10.0, 108.0), "height": 3.0})
        doc.saveas(dxf_p)

        items = extract_dxf_notes_items(dxf_p)
        cats = [it["note_category"] for it in items]
        assert len(items) == 5
        assert "ROHS_COMPLIANCE" in cats
        assert "GENERAL_TOLERANCE" in cats
        assert "BALANCING_DYNAMIC" in cats
        assert "DEBURR_SHARP_EDGE" in cats
        assert "SURFACE_FINISH_TREATMENT" in cats
        assert any(it["has_numeric_spec"] == 1 for it in items)

        # Store in DB & compute sanitized stats
        db_path = tdir / "test_v4.db"
        store = BomAndNotesStoreV4(db_path)
        store.hist_store.upsert_drawing(
            {
                "drawing_file": "1DEMO5000X-R02.dxf",
                "part_number": "1DEMO5000X-R02",
                "drawing_domain": "CORE_MECHANICAL",
                "part_family": "BLADE_IMPELLER",
                "material_process": "PLASTIC_INJECTION",
                "batch_id": "INITIAL_CORPUS",
            }
        )
        store.upsert_drawing_notes("1DEMO5000X-R02.dxf", items, batch_id="batch_notes_test")
        stats_p = tdir / "notes_corpus_stats.json"
        stats = store.compute_notes_corpus_stats(
            output_json_path=stats_p,
            extra_redact_terms=["ACME", "甲乙公司"],
        )
        assert stats_p.is_file()
        assert stats["sanitized"] is True
        assert stats["global"]["drawings_with_notes"] == 1
        assert stats["global"]["total_note_items"] == 5
        assert "BLADE_IMPELLER|PLASTIC_INJECTION" in stats["by_part_family_x_material_process"]

        # Verify ZERO leaked company names, internal spec IDs, part numbers, emails, or paths
        exported_text = stats_p.read_text(encoding="utf-8")
        for forbidden in (
            "ACME",
            "甲乙公司",
            "DOC-01-999",
            "FQ9-999",
            "0X99999AA000",
            "2DEMO1060X",
            "eng@acme-example.com",
            r"C:\secret\file.dwg",
        ):
            assert forbidden not in exported_text, f"Sensitive token leaked into notes_corpus_stats.json: {forbidden}"
        assert "<COMPANY>" in exported_text
        assert "<COMPANY_SPEC>" in exported_text
        assert "<PART_NO>" in exported_text

        # Direct helper verification for CJK-adjacent part numbers and generic corp names
        red = redact_sensitive_note_text("依SampleTech Co., Ltd.規範#QP-12-345及料號1DEMO8000X-R01")
        assert "SampleTech" not in red
        assert "QP-12-345" not in red
        assert "1DEMO8000X" not in red


# =============================================================================
# 5. Idempotent Re-Import & Clean Atomic Rollback (Zero Orphaned Rows)
# =============================================================================

def test_idempotent_ingest_and_clean_rollback_zero_orphans():
    with tempfile.TemporaryDirectory(prefix="v4_rollback_test_") as td:
        db_path = Path(td) / "v4_sandbox.db"
        store = BomAndNotesStoreV4(db_path)

        # Seed baseline INITIAL_CORPUS drawing
        store.hist_store.upsert_drawing(
            {
                "drawing_file": "1DEMO5000X-R02.dxf",
                "part_number": "1DEMO5000X-R02",
                "drawing_domain": "CORE_MECHANICAL",
                "part_family": "BLADE_IMPELLER",
                "material_process": "PLASTIC_INJECTION",
                "batch_id": "INITIAL_CORPUS",
            }
        )
        store.hist_store.upsert_cases_batch(
            [
                {
                    "case_id": "BASE_CASE_01",
                    "drawing_file": "1DEMO5000X-R02.dxf",
                    "nominal_value": 50.0,
                    "evidence_tier": "AUTO_2D_HIGH",
                    "confidence": 0.9,
                    "retrieval_eligible": True,
                    "batch_id": "INITIAL_CORPUS",
                }
            ]
        )

        # Ingest new V4 drawing + case + note under batch_dwg
        store.ensure_batch_record("batch_dwg", batch_name="New DWGs")
        store.hist_store.upsert_drawing(
            {
                "drawing_file": "1MOD92000X-R02.dxf",
                "part_number": "1MOD92000X-R02",
                "drawing_domain": "CORE_MECHANICAL",
                "part_family": "HEATSINK",
                "material_process": "COPPER_FORMED",
                "batch_id": "batch_dwg",
            }
        )
        store.hist_store.upsert_cases_batch(
            [
                {
                    "case_id": "NEW_CASE_01",
                    "drawing_file": "1MOD92000X-R02.dxf",
                    "nominal_value": 12.5,
                    "evidence_tier": "AUTO_2D_HIGH",
                    "confidence": 0.88,
                    "retrieval_eligible": True,
                    "batch_id": "batch_dwg",
                }
            ]
        )
        note_payload = [
            {
                "item_index": 1,
                "item_label": "1",
                "clean_text": "符合RoHS2.0無鹵規範",
                "note_category": classify_note_category("符合RoHS2.0無鹵規範"),
            }
        ]
        store.upsert_drawing_notes("1MOD92000X-R02.dxf", note_payload, batch_id="batch_dwg")
        # Idempotent re-upsert of notes
        store.upsert_drawing_notes("1MOD92000X-R02.dxf", note_payload, batch_id="batch_dwg")

        # Ingest BOM twice with same batch_id -> strictly idempotent
        bom_rec = _sample_bom_record()
        s1 = store.ingest_bom_records([bom_rec], batch_id="batch_bom")
        s2 = store.ingest_bom_records([bom_rec], batch_id="batch_bom")
        assert s1["bom_documents"] == s2["bom_documents"] == 1
        assert s1["bom_items"] == s2["bom_items"] == 10
        assert s1["bom_drawing_links"] == s2["bom_drawing_links"] >= 1

        # Rollback BOM batch -> zero BOM rows left, drawings intact
        rb_bom = store.rollback_batch("batch_bom")
        assert rb_bom["deleted_bom_documents"] == 1
        assert rb_bom["deleted_bom_items"] == 10

        # Rollback DWG batch -> zero batch_dwg rows left across drawings, cases, notes; INITIAL_CORPUS intact
        rb_dwg = store.rollback_batch("batch_dwg")
        assert rb_dwg["deleted_drawings"] == 1
        assert rb_dwg["deleted_cases"] == 1
        assert rb_dwg["deleted_notes_items"] == 1

        conn = sqlite3.connect(str(db_path))
        try:
            assert conn.execute("SELECT COUNT(*) FROM bom_documents").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM bom_items").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM bom_assembly_edges").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM bom_drawing_links").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM drawing_notes_items").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM drawings").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM tolerance_cases").fetchone()[0] == 1
            assert conn.execute("SELECT status FROM import_batches WHERE batch_id='batch_dwg'").fetchone()[0] == "ROLLED_BACK"
            assert conn.execute("SELECT status FROM import_batches WHERE batch_id='batch_bom'").fetchone()[0] == "ROLLED_BACK"
        finally:
            conn.close()

        # Refusing INITIAL_CORPUS rollback
        with pytest.raises(ValueError):
            store.rollback_batch("INITIAL_CORPUS")


# =============================================================================
# 6. Blind Hold-Out Isolation, Runtime Protected Parts Loader & Safety Guardrails
# =============================================================================

def test_blind_holdout_bom_isolation_and_path_safety(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="v4_blind_iso_") as td:
        tdir = Path(td)

        # Verify runtime protected-parts loader via both file & env var (zero hardcoded real part nos)
        pf = tdir / "protected.json"
        pf.write_text(json.dumps(["1DEMO5000X", "2DEMO1060X"]), encoding="utf-8")
        monkeypatch.setenv("V4_PROTECTED_BLIND_PARTS", "1DEMO9000X, 2DEMO9060X")
        loaded = load_protected_blind_parts(protected_parts_file=pf)
        assert loaded == {"1DEMO5000X", "2DEMO1060X", "1DEMO9000X", "2DEMO9060X"}

        db_path = tdir / "exp_v4_sandbox" / "v4_historical_tolerances.db"
        store = BomAndNotesStoreV4(db_path)

        bom_train = _sample_bom_record(bom_id="bom_train", product_no="0MOD90000X", case_name="MOD9")
        bom_blind = _sample_bom_record(bom_id="bom_blind", product_no="0X00001AA000", family="LIQUID", case_name="X00001")

        res = store.ingest_bom_records(
            [bom_train, bom_blind],
            batch_id="batch_bom_iso",
            blind_product_codes={"X00001"},
            blind_part_nos=loaded,
        )
        assert res["bom_documents_non_blind"] == 1
        assert res["bom_documents_blind_tagged"] == 1

        # Default queries NEVER return blind hold-out BOMs
        assert store.get_bom_tree("bom_train") is not None
        assert store.get_bom_tree("bom_blind") is None
        assert store.find_boms_by_part_no("0X00001AA000") == []

        # Explicit audit flag allows inspection
        assert store.get_bom_tree("bom_blind", include_blind=True) is not None
        assert len(store.find_boms_by_part_no("0X00001AA000", include_blind=True)) >= 1

        # Path safety guardrails
        src = tdir / "src"
        main_db = tdir / "v3_historical_tolerances.db"
        src.mkdir()
        with pytest.raises(RuntimeError):
            _assert_safe_paths(source_dir=src, staging_dir=src / "inside", main_db=main_db, v4_db=db_path)
        with pytest.raises(RuntimeError):
            _assert_safe_paths(source_dir=src, staging_dir=tdir / "stg", main_db=main_db, v4_db=main_db)
