"""Phase F4 Regression & Contract Test Suite.

Verifies:
1. 6-face + section projection (front/back/top/bottom/left/right/section) & ViewProjector parity.
2. BACK VIEW preservation & Side + Section coexistence (4-view & 6-view layouts).
3. Multi-view per feature (`views=["front", "section"]`, `views=["top", "left"]`).
4. Adaptive 2-decimal tolerance formatting (2 decimals by default, 3 decimals only when 3rd digit != 0).
5. CPK hexagon (<A>/<01>) & FAI circle ((B)/(02)) vector badges + approved process callouts.
6. Corporate A3 frame (A-D/1-8 zones, top-right REVISIONS, top-left NOTES, bottom-left real GENERAL TOLERANCE,
   bottom-right Title Block + ISO Third-Angle Projection symbol, zero company-name strings).
7. Dual Dark + Light PNG export (default render_theme="dark") & DXF audit 0 errors / 0 fixes / 0 collisions.
8. Shared contract on V3EngineService.map_company_drawing_rules() (source_view_type, cpk_symbol,
   is_critical_cpk, reference_view_topology, recommended_views, general_tolerance_table, process_callouts).
"""

from __future__ import annotations

from pathlib import Path

import ezdxf
from PIL import Image
from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

from drawing_v3_aag.engine.brep_aag import BRepAAG
from drawing_v3_aag.engine.intent_builder import build_v3_analysis
from drawing_v3_aag.engine.v3_main import V3EngineService, _derive_recommended_views
from drawing_v3_aag.engine.v3_renderer import (
    V3ViewProjector,
    _apply_native_tolerance,
    _parse_cpk_symbol,
    _resolve_general_tolerance_rows,
    render_v3_drawing,
)
from drawing_v3_aag.historical_v3.schema_store import HistoricalToleranceStoreV3


def _make_stepped_block_with_bore():
    """Create a general 60x40x24 mm stepped housing block with a through Ø16 bore along Z."""
    box = BRepPrimAPI_MakeBox(gp_Pnt(-30.0, -20.0, 0.0), 60.0, 40.0, 16.0).Shape()
    boss = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), 14.0, 24.0).Shape()
    fused = BRepAlgoAPI_Fuse(box, boss).Shape()
    bore = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, 0.0, -2.0), gp_Dir(0.0, 0.0, 1.0)), 8.0, 28.0).Shape()
    return BRepAlgoAPI_Cut(fused, bore).Shape()


def _corner_bg_brightness(png_path: Path) -> float:
    """Measure average grayscale brightness of outer canvas corner pixels (0=black, 255=white)."""
    with Image.open(png_path) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        pts = [(2, 2), (w - 3, 2), (2, h - 3), (w - 3, h - 3)]
        vals = [sum(rgb.getpixel(p)) / 3.0 for p in pts]
        return sum(vals) / len(vals)


def test_adaptive_two_decimal_tolerance_formatting():
    """Tolerances use 2 decimals by default and 3 decimals ONLY when the 3rd decimal digit is non-zero."""
    ov_sym2: dict = {}
    _apply_native_tolerance("", 0.10, -0.10, ov_sym2, 1.0)
    assert ov_sym2["dimtol"] == 1
    assert ov_sym2["dimtdec"] == 2
    assert ov_sym2["dimtzin"] == 0

    ov_uni2: dict = {}
    _apply_native_tolerance("", 0.15, 0.0, ov_uni2, 1.0)
    assert ov_uni2["dimtol"] == 1
    assert ov_uni2["dimtdec"] == 2
    assert ov_uni2["dimtzin"] == 8  # suppresses trailing zeros on 0 bound (+0.15/0)

    ov_uni2_neg: dict = {}
    _apply_native_tolerance("", 0.0, -0.20, ov_uni2_neg, 1.0)
    assert ov_uni2_neg["dimtdec"] == 2
    assert ov_uni2_neg["dimtzin"] == 8

    ov_sym3: dict = {}
    _apply_native_tolerance("", 0.005, -0.005, ov_sym3, 1.0)
    assert ov_sym3["dimtdec"] == 3

    ov_uni3: dict = {}
    _apply_native_tolerance("", 0.025, 0.0, ov_uni3, 1.0)
    assert ov_uni3["dimtdec"] == 3
    assert ov_uni3["dimtzin"] == 8

    ov_dual_neg3: dict = {}
    txt_dual3 = _apply_native_tolerance("%%c", -0.006, -0.009, ov_dual_neg3, 1.0)
    assert "{\\H0.72x;\\S-0.006^ -0.009;}" in txt_dual3
    assert "(-0.006/-0.009)" not in txt_dual3

    ov_dual_pos2: dict = {}
    txt_dual2 = _apply_native_tolerance("%%c", 0.05, 0.02, ov_dual_pos2, 1.0)
    assert "{\\H0.72x;\\S+0.05^ +0.02;}" in txt_dual2
    assert "(+0.05/+0.02)" not in txt_dual2


def test_cpk_symbol_parser_and_general_tolerance_defaults():
    assert _parse_cpk_symbol("<A>") == ("HEX", "A")
    assert _parse_cpk_symbol("<01>") == ("HEX", "01")
    assert _parse_cpk_symbol("(B)") == ("CIRCLE", "B")
    assert _parse_cpk_symbol("(02)") == ("CIRCLE", "02")
    assert _parse_cpk_symbol("") is None

    # Default injection/general tolerance table uses ±0.1..±0.3 (NOT hardcoded ±0.05!)
    inj_rows = _resolve_general_tolerance_rows(None, material_note="INJECTION_MOLDING")
    assert ("30 BELOW", "±0.1") in inj_rows
    assert ("201 ABOVE", "±0.3") in inj_rows

    # Explicit DB table takes precedence
    custom_rows = _resolve_general_tolerance_rows(
        [{"range_label": "0~50", "tol_label": "±0.12", "tol_mm": 0.12}]
    )
    assert custom_rows == [("0~50", "±0.12")]


def test_derive_recommended_views_topology():
    impeller_topo = {
        "views": [
            {"view_type": "front", "is_section": False},
            {"view_type": "right", "is_section": False},
            {"view_type": "back", "is_section": False},
            {"view_type": "section", "is_section": True},
        ]
    }
    assert _derive_recommended_views(impeller_topo) == ["front", "right", "back", "section"]

    housing_topo = {
        "has_front": True,
        "has_back": True,
        "has_top": True,
        "has_bottom": True,
        "has_left": True,
        "has_right": True,
        "has_section": True,
    }
    assert _derive_recommended_views(housing_topo) == [
        "front", "back", "top", "bottom", "left", "right", "section",
    ]


def test_six_face_projection_and_full_7_view_render_dark_light(tmp_path: Path):
    """Render all 7 views (front/back/top/bottom/left/right/section), multi-view per feature,
    CPK/FAI badges, process callouts, corporate A3 frame, and dual Dark/Light PNGs.
    """
    shape = _make_stepped_block_with_bore()
    vp = V3ViewProjector()
    proj = vp.project_all_views(shape, view_names=["front", "back", "top", "bottom", "left", "right"])
    for vn in ("front", "back", "top", "bottom", "left", "right"):
        assert len(proj[vn]["visible"]) >= 2, f"Expected visible edges for {vn}"

    aag = BRepAAG(shape)
    analysis = build_v3_analysis(shape, aag=aag)
    intents = analysis["intents"]

    bore_it = next(
        i for i in intents
        if i["dim_type"] == "DIAMETER" and abs(float(i["nominal_value"]) - 16.0) < 0.5
    )
    width_it = next(
        i for i in intents
        if i["dim_type"] == "LINEAR" and abs(float(i["nominal_value"]) - 60.0) < 0.5
    )
    height_it = next(
        i for i in intents
        if i["dim_type"] == "LINEAR" and abs(float(i["nominal_value"]) - 24.0) < 0.5
    )

    selections = [
        # Multi-view per feature: render Ø16 bore on BOTH front and section with CPK hexagon <A>
        {
            "intent_id": bore_it["intent_id"],
            "views": ["front", "section"],
            "tolerance_config": {"mode": "CUSTOM_SYMMETRIC", "dev": 0.05},
            "cpk_symbol": "<A>",
            "is_critical_cpk": True,
        },
        # Multi-view per feature: render 60mm width on BOTH front and top with FAI circle (B)
        {
            "intent_id": width_it["intent_id"],
            "views": ["front", "top"],
            "tolerance_config": {"mode": "CUSTOM_LIMITS", "upper_dev": 0.15, "lower_dev": 0.0},
            "cpk_symbol": "(B)",
            "is_critical_cpk": True,
        },
        # Render 24mm height on right view alongside section (tests Side + Section coexistence!)
        {
            "intent_id": height_it["intent_id"],
            "view": "right",
            "tolerance_config": {"mode": "CUSTOM_SYMMETRIC", "dev": 0.10},
        },
    ]

    all_7 = ["front", "back", "top", "bottom", "left", "right", "section"]
    gen_tol = [
        {"range_label": "30 BELOW", "tol_label": "±0.1", "tol_mm": 0.1},
        {"range_label": "31~50", "tol_label": "±0.15", "tol_mm": 0.15},
        {"range_label": "51~100", "tol_label": "±0.2", "tol_mm": 0.2},
        {"range_label": "101~200", "tol_label": "±0.25", "tol_mm": 0.25},
        {"range_label": "201 ABOVE", "tol_label": "±0.3", "tol_mm": 0.3},
    ]
    callouts = [
        {"text": "局部鏡面拋光 Ra0.4", "view_type": "front"},
        {"text": "去毛邊 0.1mm MAX", "view_type": "back"},
    ]

    res = render_v3_drawing(
        shape,
        aag,
        analysis,
        selections,
        tmp_path,
        part_name="TEST-HOUSING-7V",
        material_note="INJECTION_MOLDING",
        drawing_notes=["未註記公差依一般公差表。", "表面不可有縮水及刮傷。"],
        include_section=True,
        enabled_views=all_7,
        render_theme="dark",
        general_tolerance_table=gen_tol,
        approved_process_callouts=callouts,
    )

    assert res["render_theme"] == "dark"
    assert res["rendered_views"] == all_7
    assert res["audit"]["audit_error_count"] == 0
    assert res["audit"]["audit_fix_count"] == 0
    assert len(res["audit"]["text_collision_pairs"]) == 0
    # 5 total dimension instances (bore x2, width x2, height x1)
    assert res["audit"]["dimension_count"] >= 5

    # Verify dual Dark & Light PNGs both exist and actually differ in background luminance
    dark_png = Path(res["files"]["png_dark"])
    light_png = Path(res["files"]["png_light"])
    main_png = Path(res["files"]["png"])
    assert dark_png.is_file() and light_png.is_file() and main_png.is_file()
    assert _corner_bg_brightness(dark_png) < 40.0
    assert _corner_bg_brightness(main_png) < 40.0
    assert _corner_bg_brightness(light_png) > 220.0

    # Inspect DXF for CPK badges, process callouts, corporate A3 frame, and zero company names
    doc = ezdxf.readfile(res["files"]["dxf"])
    msp = doc.modelspace()
    cpk_ents = [e for e in msp if str(e.dxf.layer).upper() == "CPK_SYMBOL"]
    callout_ents = [e for e in msp if str(e.dxf.layer).upper() == "CALLOUT"]
    assert len(cpk_ents) >= 4  # at least 2 symbols (shape + text each)
    assert len(callout_ents) >= 4

    sheet = doc.layouts.get("V3_ENGINEERING_SHEET")
    sheet_texts = [e.dxf.text for e in sheet if e.dxftype() == "TEXT"]
    joined = "\n".join(sheet_texts)
    assert "REVISIONS" in joined
    assert "THIRD ANGLE" in joined
    assert "GENERAL TOLERANCE" in joined
    assert "NOTES:" in joined
    assert "BACK VIEW" in joined
    assert "BOTTOM VIEW" in joined
    assert "LEFT VIEW" in joined
    assert "SECTION A-A" in joined
    for forbidden in ("FOR" + "CECON", "\u529b\u81f4", "FC" + "N"):
        assert forbidden not in joined.upper()


def test_back_view_and_side_section_coexistence_without_front_gate(tmp_path: Path):
    """BACK VIEW must render when enabled even with 0 front-side-only features, and RIGHT + SECTION coexist."""
    shape = _make_stepped_block_with_bore()
    aag = BRepAAG(shape)
    analysis = build_v3_analysis(shape, aag=aag)
    bore_it = next(i for i in analysis["intents"] if i["dim_type"] == "DIAMETER")

    res = render_v3_drawing(
        shape,
        aag,
        analysis,
        [{"intent_id": bore_it["intent_id"], "view": "back"}],
        tmp_path,
        part_name="TEST-4V-COEXIST",
        enabled_views=["front", "right", "back", "section"],
        include_section=True,
    )
    assert res["rendered_views"] == ["front", "right", "back", "section"]
    assert res["audit"]["audit_error_count"] == 0
    assert res["audit"]["audit_fix_count"] == 0


def test_apply_company_drawing_shared_contract(tmp_path: Path):
    """Verify map_company_drawing_rules returns source_view_type, cpk_symbol, is_critical_cpk,
    reference_view_topology, recommended_views, general_tolerance_table, and process_callouts.
    """
    from OCC.Core.STEPControl import STEPControl_AsIs, STEPControl_Writer

    shape = _make_stepped_block_with_bore()
    step_file = tmp_path / "sample_block.stp"
    writer = STEPControl_Writer()
    writer.Transfer(shape, STEPControl_AsIs)
    writer.Write(str(step_file))

    hist_db = tmp_path / "hist_v4.db"
    hstore = HistoricalToleranceStoreV3(hist_db)
    hstore.upsert_drawing(
        {
            "drawing_file": "REF-BLOCK-R01.dxf",
            "dxf_path": str(tmp_path / "REF-BLOCK-R01.dxf"),
            "part_family": "COVER",
            "material_process": "INJECTION_MOLDING",
            "title_raw": "SAMPLE BLOCK",
            "dim_count": 3,
            "view_topology": {
                "views": [
                    {"view_type": "front", "is_section": False},
                    {"view_type": "right", "is_section": False},
                    {"view_type": "back", "is_section": False},
                    {"view_type": "section", "is_section": True},
                ],
                "view_count": 4,
                "has_front": True,
                "has_right": True,
                "has_back": True,
                "has_section": True,
            },
            "general_tolerance_table": [
                {"range_label": "30 BELOW", "tol_label": "±0.1", "tol_mm": 0.1},
                {"range_label": "31~50", "tol_label": "±0.15", "tol_mm": 0.15},
            ],
            "process_callouts": [
                {"text": "表面咬花處理", "view_type": "front", "x": 10.0, "y": 20.0, "leader_tip": [5.0, 10.0], "layer": "DIM"},
            ],
        }
    )
    hstore.upsert_cases_batch(
        [
            {
                "case_id": "c1",
                "drawing_file": "REF-BLOCK-R01.dxf",
                "part_family": "COVER",
                "material_process": "INJECTION_MOLDING",
                "dim_type": "DIAMETER",
                "dimension_category": "DIAMETER",
                "feature_role": "bore_id",
                "nominal_value": 16.0,
                "prefix": "Ø",
                "view_type": "back",
                "is_explicit_tol": True,
                "tol_mode": "SYMMETRIC",
                "upper_dev": 0.05,
                "lower_dev": -0.05,
                "is_critical_cpk": True,
                "cpk_symbol": "<A>",
                "evidence_tier": "AUTO_2D_HIGH",
                "retrieval_eligible": True,
            },
            {
                "case_id": "c2",
                "drawing_file": "REF-BLOCK-R01.dxf",
                "part_family": "COVER",
                "material_process": "INJECTION_MOLDING",
                "dim_type": "LINEAR",
                "dimension_category": "LINEAR",
                "feature_role": "overall_length",
                "nominal_value": 60.0,
                "view_type": "front",
                "is_explicit_tol": True,
                "tol_mode": "ASYMMETRIC",
                "upper_dev": 0.15,
                "lower_dev": 0.0,
                "is_critical_cpk": True,
                "cpk_symbol": "(B)",
                "evidence_tier": "AUTO_2D_HIGH",
                "retrieval_eligible": True,
            },
        ]
    )

    svc = V3EngineService(
        tmp_path / "runs",
        personal_db_path=tmp_path / "personal.db",
        historical_db_path=hist_db,
    )
    res = svc.map_company_drawing_rules(step_file, "REF-BLOCK-R01.dxf")
    assert res["recommended_views"] == ["front", "right", "back", "section"]
    assert res["reference_view_topology"]["view_count"] == 4
    assert len(res["general_tolerance_table"]) == 2
    assert len(res["process_callouts"]) == 1
    assert res["process_callouts"][0]["view_type"] == "front"

    by_nom = {round(m["intent_nominal"], 1): m for m in res["matched_items"]}
    assert 16.0 in by_nom
    assert by_nom[16.0]["source_view_type"] == "back"
    assert by_nom[16.0]["view"] == "back"
    assert by_nom[16.0]["cpk_symbol"] == "<A>"
    assert by_nom[16.0]["is_critical_cpk"] is True
    assert 60.0 in by_nom
    assert by_nom[60.0]["cpk_symbol"] == "(B)"
    assert by_nom[60.0]["is_critical_cpk"] is True
