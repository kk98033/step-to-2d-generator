"""V5.8 Batch 1 verification: Dual AutoCAD DXF, Admin-only drafter name, duplicate/rename/delete, DB cascade, and watchdog."""

from __future__ import annotations

from pathlib import Path

import ezdxf

from drawing_v3_aag.engine.autocad_dxf_exporter import (
    export_autocad_modelspace_sheet_dxf,
    polish_paperspace_dxf,
)
from drawing_v3_aag.engine.personalization_store import V3PersonalizationStore
from tools.backend_supervisor import BackendSupervisor
from web_app.backend.identity_store import CurrentUser, IdentityStore
from web_app.backend.v3_aag_api import _sanitize_analysis_for_role


def test_autocad_dual_dxf_exporter_zero_audit_errors_and_true_scale(tmp_path: Path):
    doc = ezdxf.new("R2010", setup=True)
    msp = doc.modelspace()
    # View 1 (primary 1:1 at island x=0..40, y=0..20)
    msp.add_line((0.0, 0.0), (40.0, 0.0), dxfattribs={"layer": "VISIBLE"})
    msp.add_line((40.0, 0.0), (40.0, 20.0), dxfattribs={"layer": "VISIBLE"})
    ov = msp.add_linear_dim(base=(20.0, 30.0), p1=(0.0, 20.0), p2=(40.0, 20.0))
    ov.render()
    # View 2 (scaled ISO inset at island x=800..840, y=0..20)
    msp.add_line((800.0, 0.0), (840.0, 20.0), dxfattribs={"layer": "VISIBLE"})

    sheet = doc.layouts.new("V3_ENGINEERING_SHEET")
    sheet.page_setup(size=(420.0, 297.0), margins=(0, 0, 0, 0))
    sheet.add_lwpolyline([(10, 10), (410, 10), (410, 287), (10, 287)], close=True, dxfattribs={"layer": "BORDER"})
    sheet.add_text("PART-TEST-01", dxfattribs={"insert": (280, 30), "height": 3.5, "layer": "TITLE"})
    vp_specs = [
        {
            "view": "front",
            "paper_center": (120.0, 160.0),
            "paper_size": (120.0, 80.0),
            "model_center": (20.0, 10.0),
            "scale": 2.0,
        },
        {
            "view": "iso",
            "paper_center": (320.0, 160.0),
            "paper_size": (80.0, 60.0),
            "model_center": (820.0, 10.0),
            "scale": 1.0,
        },
    ]
    for vp in vp_specs:
        sheet.add_viewport(
            center=vp["paper_center"],
            size=vp["paper_size"],
            view_center_point=vp["model_center"],
            view_height=vp["paper_size"][1] / vp["scale"],
        )

    polish_paperspace_dxf(doc, sheet)
    ps_path = tmp_path / "v3_multiview.dxf"
    doc.saveas(str(ps_path))

    d_ps = ezdxf.readfile(str(ps_path))
    # $TILEMODE=1 matches 100% of native corporate DXFs and prevents AutoCAD Web View-only React #185 crash
    assert d_ps.header.get("$TILEMODE") == 1
    assert "Layout1" not in [l.name for l in d_ps.layouts]
    assert len(d_ps.audit().errors) == 0
    # *Active VPORT must be configured to finite ModelSpace center/height (not default 0,0 / 1000)
    ps_active_vp = d_ps.viewports.get("*Active")[0]
    assert ps_active_vp.dxf.center.x != 0.0 or ps_active_vp.dxf.height != 1000.0
    # Finite ModelSpace extents (never 1e+20/-1e+20!) and canonical AutoCAD A3 paper setup
    extmin = d_ps.header.get("$EXTMIN")
    extmax = d_ps.header.get("$EXTMAX")
    assert extmin[0] < extmax[0] and abs(extmin[0]) < 1e9 and abs(extmax[0]) < 1e9
    ps_sheet = d_ps.layouts.get("V3_ENGINEERING_SHEET")
    assert ps_sheet.dxf.taborder == 1
    assert ps_sheet.dxf_layout.dxf.paper_size == "ISO_A3_(420.00_x_297.00_MM)"
    assert ps_sheet.dxf_layout.dxf.plot_configuration_file == "none_device"
    ps_vps = [(vp.dxf.id, vp.dxf.status, vp.dxf.layer, vp.dxf.flags) for vp in ps_sheet.query("VIEWPORT")]
    assert ps_vps[0][:3] == (1, 1, "VIEWPORTS")
    assert len(ps_vps) == 3
    # Strictly sequential unique IDs (1,2,3) and stacking statuses (1,2,3) + AutoCAD active flags
    assert [(i, st, lyr) for i, st, lyr, _ in ps_vps] == [
        (1, 1, "VIEWPORTS"),
        (2, 2, "VIEWPORTS"),
        (3, 3, "VIEWPORTS"),
    ]
    assert all(flg == 819232 for _, _, _, flg in ps_vps[1:])

    ms_path = tmp_path / "v3_multiview_modelspace.dxf"
    meta = export_autocad_modelspace_sheet_dxf(ps_path, ms_path, vp_specs=vp_specs, paper_scale=2.0)
    assert meta["audit_errors"] == 0
    assert meta["cloned_sheet_entities"] >= 2

    d_ms = ezdxf.readfile(str(ms_path))
    assert d_ms.header.get("$TILEMODE") == 1
    assert len(d_ms.audit().errors) == 0
    # Sheet texts cloned into Model Space
    msp_texts = [t.dxf.text for t in d_ms.modelspace().query("TEXT")]
    assert "PART-TEST-01" in msp_texts
    # Paper space layout rebuilt cleanly at taborder=1 with canonical A3 + sequential id/status (1,2)
    ms_sheet = d_ms.layouts.get("V3_ENGINEERING_SHEET")
    assert ms_sheet.dxf.taborder == 1
    assert ms_sheet.dxf_layout.dxf.paper_size == "ISO_A3_(420.00_x_297.00_MM)"
    assert ms_sheet.dxf_layout.dxf.plot_configuration_file == "none_device"
    ms_vps = [(vp.dxf.id, vp.dxf.status, vp.dxf.layer) for vp in ms_sheet.query("VIEWPORT")]
    assert ms_vps == [(1, 1, "VIEWPORTS"), (2, 2, "VIEWPORTS")]
    # Primary view linear dimension kept true 40.0 mm span (rigid translation, zero scaling)
    dims = list(d_ms.modelspace().query("DIMENSION"))
    assert len(dims) == 1
    p1, p2 = dims[0].dxf.defpoint2, dims[0].dxf.defpoint3
    assert abs(abs(p2.x - p1.x) - 40.0) < 1e-4


def test_sanitize_analysis_strips_drawn_by_for_engineers_and_keeps_for_admin():
    raw = {
        "part_family": "SHAFT",
        "similar_drawings": [
            {"drawing_file": "A.dxf", "similarity": 0.9, "drawn_by": "王小明"},
            {"drawing_file": "B.dxf", "similarity": 0.8, "drawn_by": "林大華"},
        ],
    }
    eng = _sanitize_analysis_for_role(raw, is_admin=False)
    assert all("drawn_by" not in item for item in eng["similar_drawings"])
    # Must NOT mutate cached source dict
    assert raw["similar_drawings"][0]["drawn_by"] == "王小明"

    adm = _sanitize_analysis_for_role(raw, is_admin=True)
    assert adm["similar_drawings"][0]["drawn_by"] == "王小明"


def test_identity_store_duplicate_detection_rename_and_delete(tmp_path: Path):
    store = IdentityStore(f"sqlite:///{(tmp_path / 'identity.db').as_posix()}")
    try:
        out_root = tmp_path / "output"
        out_root.mkdir()
        model_id = "TEST_PART_12345678_batch"
        (out_root / model_id).mkdir()

        created = store.create_user(
            {
                "email": "eng01@forcecon.com.tw",
                "display_name": "Engineer 01",
                "role": "ENGINEER",
                "password": "TestPassword!123",
            },
            actor_user_id="system",
        )
        user = created.get("user") or created
        cur_user = CurrentUser(
            id=user["id"],
            username=user["username"],
            email=user["email"],
            display_name=user["display_name"],
            role="ENGINEER",
            is_active=True,
            must_change_password=False,
        )

        sha = "a" * 64
        store.claim_model(model_id, cur_user.id, "TEST_PART.stp", display_name="初始名稱", file_sha256=sha)
        dup = store.find_duplicate_model(cur_user.id, sha, out_root)
        assert dup is not None and dup["model_id"] == model_id and dup["display_name"] == "初始名稱"

        renamed = store.rename_model(cur_user, model_id, "新版工程模型名稱")
        assert renamed["display_name"] == "新版工程模型名稱"
        assert store.model_registration(model_id)["display_name"] == "新版工程模型名稱"

        del_res = store.delete_model_record(cur_user, model_id, delete_artifacts=True)
        assert del_res["deleted_models"] == 1
        assert store.find_duplicate_model(cur_user.id, sha, out_root) is None
    finally:
        store.close()


def test_personalization_store_model_db_impact_and_cascade_delete(tmp_path: Path):
    pstore = V3PersonalizationStore(tmp_path / "personal.db")
    mid = "SAMPLE_MODEL_aabbccdd_batch"
    uid = "user_eng_1"

    pstore.save_drawing_snapshot(
        profile_id=uid,
        customer_id=None,
        part_name="SAMPLE_MODEL",
        part_family="SHAFT",
        material_process="STEEL_TURNED",
        structural_signature={"part_family": "SHAFT"},
        selections=[{"intent_id": "i1", "name": "OD 3.0"}],
        render_id="r_p1",
        model_id=mid,
        part_id="__full_assembly__",
        target_db="personal",
    )
    pstore.save_drawing_snapshot(
        profile_id=uid,
        customer_id=None,
        part_name="SAMPLE_MODEL",
        part_family="SHAFT",
        material_process="STEEL_TURNED",
        structural_signature={"part_family": "SHAFT"},
        selections=[{"intent_id": "i1", "name": "OD 3.0"}],
        render_id="r_c1",
        model_id=mid,
        part_id="__full_assembly__",
        target_db="company",
    )
    pstore.archive_personal_case(
        profile_id=uid,
        customer_id=None,
        part_name="SAMPLE_MODEL",
        part_family="SHAFT",
        material_process="STEEL_TURNED",
        fit_function="AUTO",
        measurement_role="shaft_od",
        dim_type="DIAMETER",
        nominal_value=3.0,
        tolerance_config={"mode": "SYMMETRIC", "plus": 0.05, "minus": 0.05},
        face_signature="f1",
        source_drawing="SAMPLE_MODEL",
        render_id="r_p1",
    )

    imp = pstore.inspect_model_db_impact(mid, uid, is_admin=False)
    assert imp["personal_snapshots"] == 1
    assert imp["company_snapshots"] == 1
    assert imp["personal_cases"] == 1
    assert imp["can_delete_company_db"] is False

    # Non-admin deletion must NOT touch company snapshot even if include_company=True
    d_user = pstore.delete_model_db_records(mid, uid, is_admin=False, include_company=True)
    assert d_user["deleted_personal_snapshots"] == 1
    assert d_user["deleted_personal_cases"] == 1
    assert d_user["deleted_company_snapshots"] == 0

    # Admin deletion with include_company=True cleans company snapshot too
    d_adm = pstore.delete_model_db_records(mid, uid, is_admin=True, include_company=True)
    assert d_adm["deleted_company_snapshots"] == 1


def test_supervisor_watchdog_attributes_and_status():
    sup = BackendSupervisor("127.0.0.1", 8765, "0.0.0.0", 8000)
    st = sup.status()
    assert st["watchdog_enabled"] is True
    assert st["crash_restarts"] == 0
    assert st["backend_running"] is False


def test_customer_crud_and_multi_target_private_dxf_ingest(tmp_path: Path, monkeypatch):
    from drawing_v3_aag import V3EngineService
    from web_app.backend import v3_aag_api, v3_kb_admin_api

    pstore = V3PersonalizationStore(tmp_path / "personal.db")
    uid = "eng_multi_1"
    c1 = pstore.create_customer("DELL", profile_id=uid, notes="Dell spec")
    c2 = pstore.create_customer("ASUS", profile_id=uid, notes="Asus spec")
    assert len(pstore.list_customers(profile_id=uid)) == 2

    # Create a tiny synthetic DXF with 2 dimensions inside files_dir
    files_dir = tmp_path / "files"
    files_dir.mkdir()
    doc = ezdxf.new("R2010", setup=True)
    msp = doc.modelspace()
    msp.add_line((0, 0), (50, 0))
    msp.add_linear_dim(base=(25, 15), p1=(0, 0), p2=(50, 0)).render()
    dxf_fp = files_dir / "TEST-CUST-001.dxf"
    doc.saveas(str(dxf_fp))

    svc = V3EngineService(
        tmp_path / "runs",
        personal_db_path=tmp_path / "personal.db",
        historical_db_path=tmp_path / "empty_hist.db",
    )
    monkeypatch.setattr(v3_aag_api, "get_v3_service", lambda: svc)

    res = v3_kb_admin_api._ingest_uploaded_files_to_private_stores(
        files_dir,
        profile_id=uid,
        target_scopes=["personal", "customer"],
        customer_ids=[c1["customer_id"], c2["customer_id"]],
        customer_name_map={c1["customer_id"]: "DELL", c2["customer_id"]: "ASUS"},
        submission_id="sub_test_01",
    )
    assert res["personal_saved"] == 1
    assert res["customer_saved"] == 2
    assert res["parsed_files"] == 1

    snaps = svc.store.list_active_snapshots(profile_id=uid)
    personal_snaps = [s for s in snaps if s["target_db"] == "personal"]
    customer_snaps = [s for s in snaps if s["target_db"] == "customer"]
    assert len(personal_snaps) == 1
    assert len(customer_snaps) == 2
    assert {s["customer_name"] for s in customer_snaps} == {"DELL", "ASUS"}

    # Delete DELL customer preserving snapshots -> migrates back to personal cleanly
    del_c = svc.store.delete_customer(c1["customer_id"], profile_id=uid, delete_snapshots=False)
    assert del_c["deleted_customer"] == 1
    assert len(svc.store.list_customers(profile_id=uid)) == 1

