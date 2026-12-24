"""Comprehensive pytest suite for M4 3D Version Diff Engine (`drawing_v3_aag.engine.model_diff_v2`)."""

from __future__ import annotations

import csv
import json
import os
import struct
import sys
import time
from pathlib import Path
from typing import List, Tuple

import openpyxl
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from OCC.Core.BRep import BRep_Builder
from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_Transform
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt, gp_Trsf, gp_Vec
from OCC.Core.STEPCAFControl import STEPCAFControl_Writer
from OCC.Core.STEPControl import STEPControl_AsIs, STEPControl_Writer
from OCC.Core.TCollection import TCollection_ExtendedString
from OCC.Core.TDataStd import TDataStd_Name
from OCC.Core.TDocStd import TDocStd_Document
from OCC.Core.TopoDS import TopoDS_Compound, TopoDS_Shape
from OCC.Core.XCAFApp import XCAFApp_Application
from OCC.Core.XCAFDoc import XCAFDoc_DocumentTool

from drawing_v3_aag.engine.model_diff_v2 import (
    ENGINE_VERSION,
    compare_step_files_v2,
    normalize_part_name,
    reformat_ecn_reports,
)


# ---------------------------------------------------------------------------
# Synthetic STEP builders
# ---------------------------------------------------------------------------


def _write_step_shape(shape: TopoDS_Shape, path: Path) -> str:
    writer = STEPControl_Writer()
    writer.Transfer(shape, STEPControl_AsIs)
    status = writer.Write(str(path))
    assert status == 1, f"Failed to write STEP file: {path}"
    return str(path)


def _write_xde_assembly(named_shapes: List[Tuple[str, TopoDS_Shape]], path: Path) -> str:
    """Create a real AP214 XDE multi-part assembly STEP file with explicit part names."""
    app = XCAFApp_Application.GetApplication()
    doc = TDocStd_Document("MDTV-XCAF")
    app.NewDocument("MDTV-XCAF", doc)
    shape_tool = XCAFDoc_DocumentTool.ShapeTool(doc.Main())

    asm_label = shape_tool.NewShape()
    TDataStd_Name.Set(asm_label, "TestAssembly")

    for part_name, solid in named_shapes:
        part_label = shape_tool.AddShape(solid, False)
        TDataStd_Name.Set(part_label, part_name)
        comp_label = shape_tool.AddComponent(asm_label, part_label, solid.Location())
        TDataStd_Name.Set(comp_label, part_name)

    shape_tool.UpdateAssemblies()

    writer = STEPCAFControl_Writer()
    writer.SetNameMode(True)
    writer.SetColorMode(False)
    assert writer.Transfer(doc, STEPControl_AsIs)
    assert writer.Write(str(path)) == 1
    return str(path)


def _translate_shape(shape: TopoDS_Shape, dx: float, dy: float, dz: float) -> TopoDS_Shape:
    trsf = gp_Trsf()
    trsf.SetTranslation(gp_Vec(dx, dy, dz))
    return BRepBuilderAPI_Transform(shape, trsf, True).Shape()


def _make_box_with_hole(
    length: float = 60.0,
    width: float = 40.0,
    height: float = 15.0,
    hole_x: float = 15.0,
    hole_y: float = 20.0,
    hole_diam: float = 6.0,
    add_boss: bool = False,
    boss_x: float = 45.0,
    boss_y: float = 20.0,
    boss_diam: float = 10.0,
    boss_h: float = 8.0,
) -> TopoDS_Shape:
    box = BRepPrimAPI_MakeBox(length, width, height).Shape()
    cyl_ax = gp_Ax2(gp_Pnt(hole_x, hole_y, -2.0), gp_Dir(0.0, 0.0, 1.0))
    hole = BRepPrimAPI_MakeCylinder(cyl_ax, hole_diam / 2.0, height + 4.0).Shape()
    shape = BRepAlgoAPI_Cut(box, hole).Shape()
    if add_boss:
        boss_ax = gp_Ax2(gp_Pnt(boss_x, boss_y, height), gp_Dir(0.0, 0.0, 1.0))
        boss = BRepPrimAPI_MakeCylinder(boss_ax, boss_diam / 2.0, boss_h).Shape()
        shape = BRepAlgoAPI_Fuse(shape, boss).Shape()
    return shape


def _assert_valid_binary_stl(stl_path: str) -> int:
    assert stl_path and os.path.isfile(stl_path), f"Missing STL: {stl_path}"
    size = os.path.getsize(stl_path)
    assert size > 84, f"STL too small ({size} bytes): {stl_path}"
    with open(stl_path, "rb") as f:
        header = f.read(80)
        assert len(header) == 80
        tri_count = struct.unpack("<I", f.read(4))[0]
    assert tri_count > 0, f"Binary STL has 0 triangles: {stl_path}"
    expected_size = 84 + 50 * tri_count
    assert size == expected_size, f"Corrupt binary STL size {size} != {expected_size}"
    return tri_count


def _assert_valid_reports(reports: dict, expected_min_regions: int = 0) -> openpyxl.Workbook:
    xlsx_path = reports["xlsx"]
    csv_path = reports["csv"]
    json_path = reports["json"]

    assert os.path.isfile(xlsx_path) and os.path.getsize(xlsx_path) > 1000
    assert os.path.isfile(csv_path) and os.path.getsize(csv_path) > 10
    assert os.path.isfile(json_path) and os.path.getsize(json_path) > 50

    # Verify UTF-8-SIG BOM on CSV for Windows Excel compatibility
    with open(csv_path, "rb") as fb:
        assert fb.read(3) == b"\xef\xbb\xbf", "CSV must use UTF-8-SIG BOM"
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as fc:
        rows = list(csv.DictReader(fc))
        assert len(rows) >= expected_min_regions

    # Verify JSON structure
    with open(json_path, "r", encoding="utf-8") as fj:
        data = json.load(fj)
    assert data["engine_version"] == ENGINE_VERSION
    assert len(data["diff_regions"]) >= expected_min_regions

    # Verify 3-sheet XLSX + zero formula cells
    wb = openpyxl.load_workbook(xlsx_path, data_only=False)
    assert wb.sheetnames == ["總覽與量化指標", "組件零件變更清單", "3D幾何差異熱區明細"]
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                assert cell.data_type != "f", f"Formula injection risk in {ws.title}!{cell.coordinate}: {cell.value}"
    return wb


# ---------------------------------------------------------------------------
# Unit tests
# ---------------------------------------------------------------------------


def test_normalize_part_name_strips_revision_suffixes():
    assert normalize_part_name("BasePlate-R00") == "BASEPLATE"
    assert normalize_part_name("BasePlate-R01") == "BASEPLATE"
    assert normalize_part_name("2M240051030H-A00") == "2M240051030H"
    assert normalize_part_name("2M240051030H-A01") == "2M240051030H"
    assert normalize_part_name("M24005-3D-A00_ASM") == "M24005"
    assert normalize_part_name("Housing_Rev02") == "HOUSING"
    assert normalize_part_name("[零件] Bracket-R03") == "BRACKET"


def test_a_identical_box_with_hole(tmp_path: Path):
    """(a) Identical synthetic B-Rep box+hole -> 0 added/removed faces, 100% unchanged, 0 regions."""
    shape = _make_box_with_hole(length=60.0, width=40.0, height=15.0, hole_diam=6.0)
    old_stp = _write_step_shape(shape, tmp_path / "box_old-R00.stp")
    new_stp = _write_step_shape(shape, tmp_path / "box_new-R01.stp")
    out_dir = tmp_path / "out_identical"

    logs: List[str] = []
    res = compare_step_files_v2(old_stp, new_stp, str(out_dir), progress_callback=logs.append)

    assert res["engine_version"] == ENGINE_VERSION
    assert len(logs) >= 4
    face_stats = res["stats"]["face_stats"]
    assert face_stats["total_old_faces"] > 0
    assert face_stats["total_new_faces"] == face_stats["total_old_faces"]
    assert face_stats["added_face_count"] == 0
    assert face_stats["removed_face_count"] == 0
    assert face_stats["unchanged_face_count"] == face_stats["total_old_faces"]
    assert face_stats["unchanged_area_pct"] == 100.0
    assert res["diff_regions"] == []

    # Verify zero-change STL contract: unchanged.stl non-empty; added/removed fall back to full STLs
    _assert_valid_binary_stl(res["unchanged"])
    _assert_valid_binary_stl(res["old_full"])
    _assert_valid_binary_stl(res["new_full"])
    assert res["added"] == res["new_full"]
    assert res["removed"] == res["old_full"]
    assert not (out_dir / "added_faces.stl").exists()
    assert not (out_dir / "removed_faces.stl").exists()

    # Parts diff should show single UNCHANGED part
    assert len(res["parts_diff"]) == 1
    assert res["parts_diff"][0]["status"] == "UNCHANGED"

    # Zero experimental_lab runtime import guarantee
    assert not [m for m in sys.modules if "experimental_lab" in m]

    _assert_valid_reports(res["reports"], expected_min_regions=0)


def test_b_enlarged_hole_added_boss_shifted_face(tmp_path: Path):
    """(b) Box with enlarged hole (Ø6->Ø8) + added boss (Ø10) + shifted face (+3mm X)."""
    old_shape = _make_box_with_hole(
        length=60.0, width=40.0, height=15.0, hole_x=15.0, hole_y=20.0, hole_diam=6.0, add_boss=False
    )
    new_shape = _make_box_with_hole(
        length=63.0,
        width=40.0,
        height=15.0,
        hole_x=15.0,
        hole_y=20.0,
        hole_diam=8.0,
        add_boss=True,
        boss_x=45.0,
        boss_y=20.0,
        boss_diam=10.0,
        boss_h=8.0,
    )
    old_stp = _write_step_shape(old_shape, tmp_path / "plate-R00.stp")
    new_stp = _write_step_shape(new_shape, tmp_path / "plate-R01.stp")
    out_dir = tmp_path / "out_modified"

    res = compare_step_files_v2(old_stp, new_stp, str(out_dir))

    # All 5 binary STL meshes must exist & contain valid triangles
    _assert_valid_binary_stl(res["unchanged"])
    _assert_valid_binary_stl(res["added"])
    _assert_valid_binary_stl(res["removed"])
    _assert_valid_binary_stl(res["old_full"])
    _assert_valid_binary_stl(res["new_full"])
    assert os.path.basename(res["added"]) == "added_faces.stl"
    assert os.path.basename(res["removed"]) == "removed_faces.stl"
    assert os.path.basename(res["unchanged"]) == "unchanged.stl"

    face_stats = res["stats"]["face_stats"]
    assert face_stats["unchanged_face_count"] >= 1  # Left X=0 face is completely unchanged
    assert face_stats["added_face_count"] >= 4
    assert face_stats["removed_face_count"] >= 2
    assert 0.0 < face_stats["unchanged_area_pct"] < 100.0

    # Verify diff regions accurately detect all 3 distinct engineering edits
    regions = res["diff_regions"]
    assert len(regions) >= 3

    required_keys = {
        "id",
        "index",
        "kind",
        "title",
        "description",
        "center",
        "bbox",
        "size",
        "added_face_count",
        "removed_face_count",
        "added_area_mm2",
        "removed_area_mm2",
        "severity",
    }
    for idx, reg in enumerate(regions, start=1):
        assert required_keys.issubset(reg.keys())
        assert reg["index"] == idx
        assert reg["id"] == f"R{idx:02d}"
        assert reg["kind"] in ("ADDED", "REMOVED", "MODIFIED")
        assert reg["severity"] in ("HIGH", "MEDIUM", "LOW")

    # 1) Exact hole diameter change: Ø6.00 -> Ø8.00 mm (+2.00 mm)
    hole_regions = [
        r for r in regions if "Ø6.00" in r["description"] and "Ø8.00" in r["description"]
    ]
    assert len(hole_regions) == 1, f"Expected hole Ø6->Ø8 region, got: {[r['description'] for r in regions]}"
    assert hole_regions[0]["kind"] == "MODIFIED"
    assert "+2.00" in hole_regions[0]["description"]
    assert hole_regions[0]["severity"] == "HIGH"
    assert abs(hole_regions[0]["center"][0] - 15.0) < 1.0
    assert abs(hole_regions[0]["center"][1] - 20.0) < 1.0

    # 2) Added cylindrical boss: Ø10.00 mm
    boss_regions = [
        r for r in regions if r["kind"] == "ADDED" and "Ø10.00" in r["description"]
    ]
    assert len(boss_regions) == 1, f"Expected added Ø10 boss region, got: {[r['description'] for r in regions]}"
    assert abs(boss_regions[0]["center"][0] - 45.0) < 1.0

    # 3) Shifted planar face: +3.00 mm along X axis
    shift_regions = [
        r for r in regions if "平面位置偏移" in r["description"] and "+3.00" in r["description"] and "X" in r["description"]
    ]
    assert len(shift_regions) == 1, f"Expected +3.00 mm X planar shift region, got: {[r['description'] for r in regions]}"
    assert shift_regions[0]["kind"] == "MODIFIED"

    # Parts diff must classify the revised plate as MODIFIED
    assert len(res["parts_diff"]) == 1
    assert res["parts_diff"][0]["status"] == "MODIFIED"
    assert res["stats"]["diff"]["bbox"][0] == pytest.approx(3.0, abs=0.05)

    wb = _assert_valid_reports(res["reports"], expected_min_regions=3)
    ws3 = wb["3D幾何差異熱區明細"]
    assert ws3.max_row == len(regions) + 1


def test_c_multi_solid_assembly_added_removed_moved_unchanged(tmp_path: Path):
    """(c) Multi-solid XDE assembly with 1 ADDED, 1 REMOVED, 1 MOVED (+5mm X), 1 UNCHANGED."""
    # Distinct shapes placed at well-separated coordinates
    unchanged_solid = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 0), 30.0, 20.0, 10.0).Shape()
    moved_old_solid = BRepPrimAPI_MakeBox(gp_Pnt(60, 0, 0), 15.0, 15.0, 12.0).Shape()
    moved_new_solid = _translate_shape(moved_old_solid, 5.0, 0.0, 0.0)
    removed_solid = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 50, 0), gp_Dir(0, 0, 1)), 6.0, 18.0).Shape()
    added_solid = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(60, 50, 0), gp_Dir(0, 0, 1)), 9.0, 22.0).Shape()

    # Include a formula-like prefix on one part name to verify Excel formula injection safety
    old_stp = _write_xde_assembly(
        [
            ("BasePlate-R00", unchanged_solid),
            ("SpacerBlock-A00", moved_old_solid),
            ("=OldClip-R00", removed_solid),
        ],
        tmp_path / "asm_old-R00.stp",
    )
    new_stp = _write_xde_assembly(
        [
            ("BasePlate-R01", unchanged_solid),
            ("SpacerBlock-A01", moved_new_solid),
            ("NewCover-R00", added_solid),
        ],
        tmp_path / "asm_new-R01.stp",
    )
    out_dir = tmp_path / "out_assembly"

    res = compare_step_files_v2(old_stp, new_stp, str(out_dir))
    parts_by_status = {p["status"]: p for p in res["parts_diff"]}

    assert len(res["parts_diff"]) == 4, f"Unexpected parts_diff: {res['parts_diff']}"
    assert set(parts_by_status.keys()) == {"UNCHANGED", "MOVED", "REMOVED", "ADDED"}

    # Canonical name matched BasePlate-R00 <-> BasePlate-R01
    p_unch = parts_by_status["UNCHANGED"]
    assert p_unch["canonical_name"] == "BASEPLATE"
    assert p_unch["shift_mm"] < 0.05
    assert abs(p_unch["delta_volume"]) < 0.1

    # MOVED SpacerBlock shifted +5.0 mm along X
    p_moved = parts_by_status["MOVED"]
    assert p_moved["canonical_name"] == "SPACERBLOCK"
    assert p_moved["dx"] == pytest.approx(5.0, abs=0.05)
    assert p_moved["dy"] == pytest.approx(0.0, abs=0.05)
    assert p_moved["dz"] == pytest.approx(0.0, abs=0.05)
    assert p_moved["shift_mm"] == pytest.approx(5.0, abs=0.05)
    assert abs(p_moved["delta_volume"]) < 0.1

    # REMOVED & ADDED parts
    p_rem = parts_by_status["REMOVED"]
    assert p_rem["new_volume"] == 0.0
    assert p_rem["old_volume"] > 100.0
    assert p_rem["delta_volume"] < -100.0

    p_add = parts_by_status["ADDED"]
    assert p_add["old_volume"] == 0.0
    assert p_add["new_volume"] > 100.0
    assert p_add["delta_volume"] > 100.0

    # Verify all diff STL meshes and reports (including formula-safe Excel cells)
    _assert_valid_binary_stl(res["unchanged"])
    _assert_valid_binary_stl(res["added"])
    _assert_valid_binary_stl(res["removed"])
    wb = _assert_valid_reports(res["reports"], expected_min_regions=2)
    ws2 = wb["組件零件變更清單"]
    assert ws2.max_row == 5  # header + 4 parts


def test_c2_flat_compound_multi_solid_geometric_matching(tmp_path: Path):
    """Flat multi-solid STEP (without XDE hierarchy) matches moved/unchanged solids geometrically."""
    s_unch = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 0), 25.0, 20.0, 10.0).Shape()
    s_mov_old = BRepPrimAPI_MakeBox(gp_Pnt(50, 0, 0), 12.0, 14.0, 16.0).Shape()
    s_mov_new = _translate_shape(s_mov_old, 5.0, 0.0, 0.0)
    s_rem = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 45, 0), gp_Dir(0, 0, 1)), 5.0, 12.0).Shape()
    s_add = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(50, 45, 0), gp_Dir(0, 0, 1)), 8.0, 20.0).Shape()

    def _compound(shapes: List[TopoDS_Shape]) -> TopoDS_Compound:
        b = BRep_Builder()
        c = TopoDS_Compound()
        b.MakeCompound(c)
        for sh in shapes:
            b.Add(c, sh)
        return c

    old_stp = _write_step_shape(_compound([s_unch, s_mov_old, s_rem]), tmp_path / "flat_old.stp")
    new_stp = _write_step_shape(_compound([s_unch, s_mov_new, s_add]), tmp_path / "flat_new.stp")

    res = compare_step_files_v2(old_stp, new_stp, str(tmp_path / "out_flat"))
    statuses = sorted(p["status"] for p in res["parts_diff"])
    assert statuses == ["ADDED", "MOVED", "REMOVED", "UNCHANGED"]
    moved = [p for p in res["parts_diff"] if p["status"] == "MOVED"][0]
    assert moved["dx"] == pytest.approx(5.0, abs=0.05)
    assert moved["shift_mm"] == pytest.approx(5.0, abs=0.05)


def test_d_real_company_step_revision_pair_smoke(tmp_path: Path):
    """(d) Real company thermal assembly STEP revision pair smoke check (< 15s runtime)."""
    old_real = Path(
        r"D:\School\力致\new_new_data_extracted\nested_extracted\015_M24005-3D-A00_541c3fa21c\M24005-3D-A00.stp"
    )
    new_real = Path(
        r"D:\School\力致\new_new_data_extracted\nested_extracted\016_M24005-3D-A01_6ffc74da24\M24005-3D-A01.stp"
    )
    if not (old_real.is_file() and new_real.is_file()):
        pytest.skip("Real company STEP revision pair not present on this machine")

    out_dir = tmp_path / "out_real_m24005"
    t0 = time.perf_counter()
    res = compare_step_files_v2(str(old_real), str(new_real), str(out_dir))
    elapsed = time.perf_counter() - t0

    assert elapsed < 15.0, f"Real company STEP diff exceeded 15s budget: {elapsed:.2f}s"

    # Verify full contract, meshes, assembly diff, diff regions, and ECN reports
    assert res["engine_version"] == ENGINE_VERSION
    _assert_valid_binary_stl(res["old_full"])
    _assert_valid_binary_stl(res["new_full"])
    if res["unchanged"]:
        _assert_valid_binary_stl(res["unchanged"])
    _assert_valid_binary_stl(res["added"])
    _assert_valid_binary_stl(res["removed"])

    face_stats = res["stats"]["face_stats"]
    assert face_stats["total_old_faces"] > 500
    assert face_stats["total_new_faces"] > 500
    assert 0.0 <= face_stats["unchanged_area_pct"] <= 100.0
    assert len(res["parts_diff"]) >= 10
    assert 1 <= len(res["diff_regions"]) <= 40

    # Verify real engineering ground truth on M24005 A00->A01:
    # - Plate 2M240051030H is matched as MODIFIED (not split into false ADDED+REMOVED)
    # - Untouched heatpipe 1H24005101MH stays UNCHANGED (zero neighbor bbox bleed-through)
    plate_entries = [p for p in res["parts_diff"] if "2M240051030H" in p["name"]]
    assert len(plate_entries) == 1 and plate_entries[0]["status"] == "MODIFIED"
    hp_entries = [p for p in res["parts_diff"] if "1H24005101MH" in p["name"]]
    assert len(hp_entries) == 1 and hp_entries[0]["status"] == "UNCHANGED"

    _assert_valid_reports(res["reports"], expected_min_regions=1)
    print(
        f"\n[Real Smoke PASS] M24005 A00 vs A01 in {elapsed:.2f}s | "
        f"faces old={face_stats['total_old_faces']} new={face_stats['total_new_faces']} "
        f"unch={face_stats['unchanged_face_count']} ({face_stats['unchanged_area_pct']}%) | "
        f"parts={len(res['parts_diff'])} | regions={len(res['diff_regions'])}"
    )


def test_e_precision_vs_standard_sub_005mm_hole_radius_and_decimals(tmp_path: Path):
    """(e) 0.015mm hole radius delta (Ø6.000->Ø6.030, +0.030mm) caught in precision(0.005mm), ignored in standard(0.05mm)."""
    old_shape = _make_box_with_hole(length=60.0, width=40.0, height=15.0, hole_diam=6.000)
    new_shape = _make_box_with_hole(length=60.0, width=40.0, height=15.0, hole_diam=6.030)
    old_stp = _write_step_shape(old_shape, tmp_path / "hole_tol-R00.stp")
    new_stp = _write_step_shape(new_shape, tmp_path / "hole_tol-R01.stp")

    # 1) Precision mode (0.005 mm) with 3 decimal places
    out_p3 = tmp_path / "out_prec_3dp"
    res_p3 = compare_step_files_v2(
        old_stp,
        new_stp,
        str(out_p3),
        precision_mode="precision",
        decimal_places=3,
    )
    basis_p3 = res_p3["comparison_basis"]
    assert basis_p3["precision_mode"] == "precision"
    assert basis_p3["precision_label"] == "精密模式 (0.005 mm)"
    assert basis_p3["decimal_places"] == 3
    assert basis_p3["coordinate_frame"] == "WORLD_ORIGIN"
    assert basis_p3["alignment_translation_mm"] == [0.0, 0.0, 0.0]
    assert basis_p3["thresholds_mm"]["face_centroid_mm"] == 0.005
    assert basis_p3["thresholds_mm"]["cylinder_radius_mm"] == 0.005
    assert basis_p3["thresholds_mm"]["plane_offset_mm"] == 0.005
    assert basis_p3["thresholds_mm"]["part_displacement_mm"] == 0.005
    assert "0.005 mm" in basis_p3["criteria_summary_zh"]
    assert res_p3["stats"]["comparison_basis"] == basis_p3

    hole_regs_3 = [r for r in res_p3["diff_regions"] if r.get("feature_type") == "HOLE_DIAMETER_CHANGE"]
    assert len(hole_regs_3) == 1, f"Expected precision hole change, got: {res_p3['diff_regions']}"
    assert hole_regs_3[0]["delta_mm"] == pytest.approx(0.030, abs=1e-4)
    assert "Ø6.000 → Ø6.030 mm (+0.030 mm)" in hole_regs_3[0]["description"]
    assert res_p3["parts_diff"][0]["status"] == "MODIFIED"

    wb3 = _assert_valid_reports(res_p3["reports"], expected_min_regions=1)
    ws1_3 = wb3["總覽與量化指標"]
    ws1_texts_3 = [str(cell.value or "") for row in ws1_3.iter_rows() for cell in row]
    assert any("精密模式 (0.005 mm)" in t for t in ws1_texts_3)
    assert any("小數 3 位" in t for t in ws1_texts_3)
    ws3_3 = wb3["3D幾何差異熱區明細"]
    assert "Ø6.000 → Ø6.030 mm (+0.030 mm)" in str(ws3_3.cell(row=2, column=5).value)
    assert ws3_3.cell(row=2, column=6).number_format == "0.000"

    with open(res_p3["reports"]["csv"], "r", encoding="utf-8-sig", newline="") as fc:
        csv_rows_3 = list(csv.DictReader(fc))
    basis_rows_3 = [r for r in csv_rows_3 if r["記錄類型"] == "BASIS"]
    region_rows_3 = [r for r in csv_rows_3 if r["記錄類型"] == "REGION"]
    assert len(basis_rows_3) == 1 and "0.005" in basis_rows_3[0]["體積或面積變化"]
    assert any("+0.030 mm" in r["工程說明"] for r in region_rows_3)

    # 2) Precision mode with 4 decimal places (both direct & via reformat_ecn_reports)
    out_p4 = tmp_path / "out_prec_4dp"
    res_p4 = compare_step_files_v2(
        old_stp,
        new_stp,
        str(out_p4),
        precision_mode="precision",
        decimal_places=4,
    )
    assert res_p4["comparison_basis"]["decimal_places"] == 4
    hole_regs_4 = [r for r in res_p4["diff_regions"] if r.get("feature_type") == "HOLE_DIAMETER_CHANGE"]
    assert len(hole_regs_4) == 1
    assert "Ø6.0000 → Ø6.0300 mm (+0.0300 mm)" in hole_regs_4[0]["description"]

    wb4 = _assert_valid_reports(res_p4["reports"], expected_min_regions=1)
    ws3_4 = wb4["3D幾何差異熱區明細"]
    assert "Ø6.0000 → Ø6.0300 mm (+0.0300 mm)" in str(ws3_4.cell(row=2, column=5).value)
    assert ws3_4.cell(row=2, column=6).number_format == "0.0000"
    with open(res_p4["reports"]["csv"], "r", encoding="utf-8-sig", newline="") as fc:
        csv_rows_4 = list(csv.DictReader(fc))
    assert any("+0.0300 mm" in r["工程說明"] for r in csv_rows_4 if r["記錄類型"] == "REGION")

    # Fast reformat of 3dp directory into 4dp reports
    reformatted = reformat_ecn_reports(str(out_p3), decimal_places=4)
    wb_ref = _assert_valid_reports(reformatted, expected_min_regions=1)
    assert "Ø6.0000 → Ø6.0300 mm (+0.0300 mm)" in str(wb_ref["3D幾何差異熱區明細"].cell(row=2, column=5).value)
    assert wb_ref["3D幾何差異熱區明細"].cell(row=2, column=6).number_format == "0.0000"

    # 3) Standard mode (0.05 mm) cleanly treats 0.015 mm radius delta as sub-threshold
    out_std = tmp_path / "out_std_hole"
    res_std = compare_step_files_v2(
        old_stp,
        new_stp,
        str(out_std),
        precision_mode="standard",
        decimal_places=3,
    )
    assert res_std["comparison_basis"]["precision_mode"] == "standard"
    assert res_std["comparison_basis"]["thresholds_mm"]["cylinder_radius_mm"] == 0.05
    assert res_std["diff_regions"] == []
    assert res_std["stats"]["face_stats"]["unchanged_area_pct"] == 100.0
    assert res_std["parts_diff"][0]["status"] == "UNCHANGED"


def test_f_precision_vs_standard_planar_shift_0020mm(tmp_path: Path):
    """(f) 0.020mm planar face shift caught in precision(0.005mm) to 3 & 4 decimals, ignored in standard(0.05mm)."""
    old_shape = _make_box_with_hole(length=60.000, width=40.0, height=15.0, hole_diam=6.0)
    new_shape = _make_box_with_hole(length=60.020, width=40.0, height=15.0, hole_diam=6.0)
    old_stp = _write_step_shape(old_shape, tmp_path / "plane_shift-R00.stp")
    new_stp = _write_step_shape(new_shape, tmp_path / "plane_shift-R01.stp")

    res_p3 = compare_step_files_v2(
        old_stp,
        new_stp,
        str(tmp_path / "out_plane_p3"),
        precision_mode="precision",
        decimal_places=3,
    )
    shift_regs = [r for r in res_p3["diff_regions"] if r.get("feature_type") == "PLANAR_SHIFT"]
    assert len(shift_regs) == 1, f"Expected +0.020 mm planar shift region, got: {res_p3['diff_regions']}"
    assert shift_regs[0]["delta_mm"] == pytest.approx(0.020, abs=1e-4)
    assert "+0.020 mm" in shift_regs[0]["description"]
    assert "X" in shift_regs[0]["description"]
    assert res_p3["stats"]["diff"]["bbox"][0] == pytest.approx(0.020, abs=1e-4)
    assert res_p3["parts_diff"][0]["status"] == "MODIFIED"

    res_p4 = compare_step_files_v2(
        old_stp,
        new_stp,
        str(tmp_path / "out_plane_p4"),
        precision_mode="precision",
        decimal_places=4,
    )
    shift_regs_4 = [r for r in res_p4["diff_regions"] if r.get("feature_type") == "PLANAR_SHIFT"]
    assert len(shift_regs_4) == 1 and "+0.0200 mm" in shift_regs_4[0]["description"]

    res_std = compare_step_files_v2(
        old_stp,
        new_stp,
        str(tmp_path / "out_plane_std"),
        precision_mode="standard",
        decimal_places=3,
    )
    assert res_std["diff_regions"] == []
    assert res_std["stats"]["face_stats"]["unchanged_area_pct"] == 100.0
    assert res_std["parts_diff"][0]["status"] == "UNCHANGED"


def test_g_centroid_alignment_and_basis_disclosure(tmp_path: Path):
    """(g) align_centroids=True ignores whole-model rigid shift and discloses translation vector in comparison_basis."""
    base_shape = _make_box_with_hole(length=60.0, width=40.0, height=15.0, hole_diam=6.000)
    shifted_identical = _translate_shape(base_shape, 12.345, -4.500, 2.250)
    shifted_and_enlarged = _translate_shape(
        _make_box_with_hole(length=60.0, width=40.0, height=15.0, hole_diam=6.030),
        10.000,
        0.000,
        0.000,
    )

    old_stp = _write_step_shape(base_shape, tmp_path / "align_old.stp")
    new_shift_stp = _write_step_shape(shifted_identical, tmp_path / "align_shift.stp")
    new_combo_stp = _write_step_shape(shifted_and_enlarged, tmp_path / "align_combo.stp")

    # 1) World origin detects rigid shift as MOVED
    res_world = compare_step_files_v2(
        old_stp,
        new_shift_stp,
        str(tmp_path / "out_align_world"),
        precision_mode="precision",
        decimal_places=3,
        align_centroids=False,
    )
    assert res_world["comparison_basis"]["coordinate_frame"] == "WORLD_ORIGIN"
    assert res_world["comparison_basis"]["alignment_translation_mm"] == [0.0, 0.0, 0.0]
    assert res_world["parts_diff"][0]["status"] == "MOVED"
    assert res_world["parts_diff"][0]["dx"] == pytest.approx(12.345, abs=1e-3)
    assert res_world["parts_diff"][0]["dy"] == pytest.approx(-4.500, abs=1e-3)
    assert res_world["parts_diff"][0]["dz"] == pytest.approx(2.250, abs=1e-3)
    assert "12.345" in res_world["parts_diff"][0]["summary"]

    # 2) Centroid-aligned ignores rigid shift completely -> 100% unchanged
    res_aligned = compare_step_files_v2(
        old_stp,
        new_shift_stp,
        str(tmp_path / "out_align_centroid"),
        precision_mode="precision",
        decimal_places=3,
        align_centroids=True,
    )
    basis_al = res_aligned["comparison_basis"]
    assert basis_al["coordinate_frame"] == "CENTROID_ALIGNED"
    assert basis_al["align_centroids"] is True
    assert basis_al["alignment_translation_mm"][0] == pytest.approx(-12.345, abs=1e-3)
    assert basis_al["alignment_translation_mm"][1] == pytest.approx(4.500, abs=1e-3)
    assert basis_al["alignment_translation_mm"][2] == pytest.approx(-2.250, abs=1e-3)
    assert res_aligned["diff_regions"] == []
    assert res_aligned["stats"]["face_stats"]["unchanged_area_pct"] == 100.0
    assert res_aligned["parts_diff"][0]["status"] == "UNCHANGED"

    wb_al = _assert_valid_reports(res_aligned["reports"], expected_min_regions=0)
    ws1_texts = [str(cell.value or "") for row in wb_al["總覽與量化指標"].iter_rows() for cell in row]
    assert any("CENTROID_ALIGNED" in t for t in ws1_texts)
    assert any("-12.345" in t for t in ws1_texts)

    # 3) Rigid +10mm shift + 0.030mm hole enlargement with align_centroids=True isolates ONLY the hole edit
    res_combo = compare_step_files_v2(
        old_stp,
        new_combo_stp,
        str(tmp_path / "out_align_combo"),
        precision_mode="precision",
        decimal_places=4,
        align_centroids=True,
    )
    assert res_combo["comparison_basis"]["coordinate_frame"] == "CENTROID_ALIGNED"
    hole_regs = [r for r in res_combo["diff_regions"] if r.get("feature_type") == "HOLE_DIAMETER_CHANGE"]
    assert len(hole_regs) == 1
    assert "+0.0300 mm" in hole_regs[0]["description"]


# ---------------------------------------------------------------------------
# FastAPI Endpoint Tests: Async Queue-Backed & Sync Recompute (V5.9.1 Track 6)
# ---------------------------------------------------------------------------


def _setup_isolated_diff_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, diff_id: str):
    """Prepare an isolated TestClient + temp IdentityStore + precomputed diff dir."""
    from fastapi.testclient import TestClient

    from web_app.backend import account_api, server
    from web_app.backend.identity_store import IdentityStore

    test_store = IdentityStore(f"sqlite:///{(tmp_path / f'{diff_id}.db').as_posix()}")
    monkeypatch.setattr(account_api, "store", test_store)
    monkeypatch.setattr(server, "identity_store", test_store)

    out_root = tmp_path / "output"
    out_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(server, "OUTPUT_DIR", str(out_root))

    old_shape = _make_box_with_hole(length=60.0, width=40.0, height=15.0, hole_diam=6.000)
    new_shape = _make_box_with_hole(length=60.0, width=40.0, height=15.0, hole_diam=6.030)
    old_stp = _write_step_shape(old_shape, tmp_path / f"{diff_id}_old.stp")
    new_stp = _write_step_shape(new_shape, tmp_path / f"{diff_id}_new.stp")

    diff_dir = out_root / diff_id
    compare_step_files_v2(
        old_stp,
        new_stp,
        str(diff_dir),
        precision_mode="standard",
        decimal_places=3,
        align_centroids=False,
    )

    client = TestClient(server.app)
    login = client.post(
        "/api/auth/login",
        json={
            "email_local": "admin",
            "email_domain": "forcecon.com.tw",
            "password": "ForceconAdmin!2026",
        },
    )
    assert login.status_code == 200, f"Admin login failed: {login.text}"
    admin_user_id = login.json()["user"]["id"]

    test_store.claim_model(diff_id, admin_user_id, "box_old.stp vs box_new.stp")
    server._write_diff_meta(
        str(diff_dir),
        {
            "diff_id": diff_id,
            "job_id": f"parent_{diff_id}",
            "owner_user_id": admin_user_id,
            "filename": "box_old.stp vs box_new.stp",
            "old_path": old_stp,
            "new_path": new_stp,
            "precision_mode": "standard",
            "decimal_places": 3,
            "align_centroids": False,
        },
    )
    return server, test_store, client


def test_h_async_recompute_queue_polling_and_audit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """(h) Async POST /api/model-diff/{diff_id}/recompute returns job_id + queue_position,
    polls GET /api/jobs/{job_id} to completed with full recompute_result, and audits queue_wait_ms.
    """
    diff_id = "diff_async_recomp"
    server, test_store, client = _setup_isolated_diff_api(tmp_path, monkeypatch, diff_id)

    with server.jobs_lock:
        saved_jobs = dict(server.jobs)
        server.jobs.clear()

    slot_held = False
    try:
        # Static route /api/jobs/active must not be shadowed by /api/jobs/{job_id}
        active_resp = client.get("/api/jobs/active")
        assert active_resp.status_code == 200
        assert active_resp.json()["job"] is None

        # Force capacity=1 and occupy the slot so the async job genuinely queues
        monkeypatch.setattr(server, "_analysis_capacity", lambda: 1)
        slot_held = server.analysis_slots.acquire(lambda: 1, blocking=False)
        assert slot_held is True

        submit_resp = client.post(
            f"/api/model-diff/{diff_id}/recompute",
            json={
                "precision_mode": "precision",
                "decimal_places": 4,
                "align_centroids": False,
                "async_mode": True,
            },
        )
        assert submit_resp.status_code in (200, 202), submit_resp.text
        submit_data = submit_resp.json()
        assert submit_data["async_job"] is True
        job_id = submit_data["job_id"]
        assert job_id.startswith("diffrecomp_")
        assert submit_data["diff_id"] == diff_id
        assert submit_data["status"] == "queued"
        assert submit_data["queue_position"] >= 1
        assert submit_data["active_analysis"] == 1
        assert submit_data["analysis_capacity"] == 1
        assert submit_data["precision_mode"] == "precision"
        assert submit_data["decimal_places"] == 4
        assert submit_data["align_centroids"] is False

        # Hold the slot briefly so queue_wait_ms > 0 and verify queued poll state
        time.sleep(0.08)
        queued_poll = client.get(f"/api/jobs/{job_id}")
        assert queued_poll.status_code == 200, queued_poll.text
        queued_data = queued_poll.json()
        assert queued_data["job_id"] == job_id
        assert queued_data["status"] == "queued"
        assert queued_data["queue_position"] >= 1
        assert queued_data["progress"] == pytest.approx(0.05)

        # Duplicate concurrent submission by same user must return 409
        dup_resp = client.post(
            f"/api/model-diff/{diff_id}/recompute",
            json={"precision_mode": "standard", "async_mode": True},
        )
        assert dup_resp.status_code == 409

        # Release capacity slot so worker executes recompute
        server.analysis_slots.release()
        slot_held = False

        deadline = time.monotonic() + 25.0
        final_poll = None
        while time.monotonic() < deadline:
            poll_resp = client.get(f"/api/jobs/{job_id}")
            assert poll_resp.status_code == 200, poll_resp.text
            poll_data = poll_resp.json()
            if poll_data["status"] in ("completed", "error"):
                final_poll = poll_data
                break
            time.sleep(0.05)

        assert final_poll is not None, "Async recompute job timed out"
        assert final_poll["status"] == "completed", f"Recompute failed: {final_poll}"
        assert final_poll["progress"] == pytest.approx(1.0)
        assert final_poll["message"] == "重新比對完成"

        res = final_poll.get("recompute_result")
        assert isinstance(res, dict), "Completed job payload must include recompute_result"
        for required_key in (
            "diff_id",
            "diff_result",
            "stats",
            "comparison_basis",
            "tree_old",
            "tree_new",
            "parts_diff",
            "diff_regions",
            "reports",
            "duration_ms",
            "queue_wait_ms",
            "precision_mode",
            "decimal_places",
            "align_centroids",
            "region_count",
        ):
            assert required_key in res, f"Missing {required_key} in recompute_result"

        assert res["diff_id"] == diff_id
        assert res["precision_mode"] == "precision"
        assert res["decimal_places"] == 4
        assert res["align_centroids"] is False
        assert res["region_count"] == 1
        assert len(res["diff_regions"]) == 1
        assert "+0.0300 mm" in res["diff_regions"][0]["description"]
        assert res["duration_ms"] > 0
        assert res["queue_wait_ms"] >= 50.0

        # Verify model_diff.recompute audit event recorded queue_wait_ms & duration_ms
        events = test_store.list_audit_events(limit=50)
        recomp_events = [
            ev
            for ev in events
            if ev.get("action") == "model_diff.recompute" and ev.get("target_id") == diff_id
        ]
        assert len(recomp_events) >= 1, f"Missing model_diff.recompute audit event in {events}"
        details = recomp_events[0]["details"]
        assert details["queue_wait_ms"] >= 50.0
        assert details["duration_ms"] > 0
        assert details["precision_mode"] == "precision"
        assert details["decimal_places"] == 4
    finally:
        if slot_held:
            server.analysis_slots.release()
        with server.jobs_lock:
            server.jobs.clear()
            server.jobs.update(saved_jobs)
        client.close()
        test_store.close()


def test_i_sync_recompute_backward_compat_and_audit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """(i) Synchronous POST /api/model-diff/{diff_id}/recompute (async_mode=False) remains backward-compatible."""
    diff_id = "diff_sync_recomp"
    server, test_store, client = _setup_isolated_diff_api(tmp_path, monkeypatch, diff_id)

    with server.jobs_lock:
        saved_jobs = dict(server.jobs)
        server.jobs.clear()

    try:
        resp = client.post(
            f"/api/model-diff/{diff_id}/recompute",
            json={
                "precision_mode": "precision",
                "decimal_places": 3,
                "align_centroids": False,
                "async_mode": False,
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "async_job" not in data
        assert data["diff_id"] == diff_id
        assert data["precision_mode"] == "precision"
        assert data["decimal_places"] == 3
        assert data["align_centroids"] is False
        assert data["region_count"] == 1
        assert len(data["diff_regions"]) == 1
        assert data["duration_ms"] > 0
        assert data["queue_wait_ms"] >= 0.0
        assert data["diff_result"]
        assert data["reports"]

        events = test_store.list_audit_events(limit=50)
        recomp_events = [
            ev
            for ev in events
            if ev.get("action") == "model_diff.recompute" and ev.get("target_id") == diff_id
        ]
        assert len(recomp_events) >= 1
        assert recomp_events[0]["details"]["queue_wait_ms"] >= 0.0
        assert recomp_events[0]["details"]["duration_ms"] > 0
    finally:
        with server.jobs_lock:
            server.jobs.clear()
            server.jobs.update(saved_jobs)
        client.close()
        test_store.close()
