"""Tests for Company KB Staged Web Upload, Zip-Slip Protection, Admin Approval & Rollback."""
from __future__ import annotations

import asyncio
import io
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import ezdxf
import pytest
from fastapi import HTTPException, UploadFile

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _make_user(uid: str, *, is_admin: bool = False):
    return SimpleNamespace(
        id=uid,
        username=uid,
        display_name=f"User {uid}",
        email=f"{uid}@forcecon.com.tw",
        role="ADMIN" if is_admin else "ENGINEER",
        is_admin=is_admin,
    )


def _make_valid_dxf_bytes() -> bytes:
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    msp.add_circle((0, 0), radius=12.0)
    msp.add_lwpolyline([(-20, -20), (20, -20), (20, 20), (-20, 20)], close=True)
    msp.add_text("TITLE: MOTOR CASING", dxfattribs={"height": 3.0, "insert": (0, -35)})
    msp.add_text("MATERIAL: SECD", dxfattribs={"height": 3.0, "insert": (0, -40)})
    dim = msp.add_linear_dim(base=(0, 30), p1=(-20, 20), p2=(20, 20), override={"dimtxt": 2.5})
    dim.render()
    sio = io.StringIO()
    doc.write(sio)
    return sio.getvalue().encode("utf-8")


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _fake_upload_file(filename: str, data: bytes) -> UploadFile:
    return UploadFile(filename=filename, file=io.BytesIO(data))


def test_kb_staging_zip_upload_engineer_rbac_admin_approve_and_rollback(tmp_path):
    from drawing_v3_aag.historical_v3.admin_ingest_service import (
        KbStagingManager,
        V3KnowledgeBaseAdminService,
    )
    from drawing_v3_aag.historical_v3.schema_store import HistoricalToleranceStoreV3
    from web_app.backend import v3_kb_admin_api

    hist_dir = tmp_path / "v3_historical"
    dxf_archive = hist_dir / "dxf_reference"
    inbox_dir = tmp_path / "inbox"
    staging_dir = tmp_path / "uploads_staging"
    hist_dir.mkdir(parents=True)
    dxf_archive.mkdir(parents=True)
    inbox_dir.mkdir(parents=True)

    store = HistoricalToleranceStoreV3(hist_dir / "v5_test_hist.db")
    kb = V3KnowledgeBaseAdminService(
        store,
        default_inbox_dir=inbox_dir,
        default_dxf_archive_dir=dxf_archive,
    )
    staging = KbStagingManager(staging_dir)

    eng1 = _make_user("eng_1", is_admin=False)
    eng2 = _make_user("eng_2", is_admin=False)
    admin = _make_user("admin_1", is_admin=True)
    dummy_req = SimpleNamespace(headers={})

    dxf_bytes = _make_valid_dxf_bytes()
    stp_bytes = b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"
    zip_bytes = _make_zip_bytes(
        {
            "1TEST9000H-R01.dxf": dxf_bytes,
            "1TEST9000H-R01.stp": stp_bytes,
            "../../evil_escape.dxf": b"should be sanitized inside files/",
            "ignored_script.exe": b"MZ...",
        }
    )

    with mock.patch.object(v3_kb_admin_api, "get_kb_admin_service", return_value=kb), mock.patch.object(
        v3_kb_admin_api, "get_kb_staging_manager", return_value=staging
    ):
        # 1. Disallowed-only upload MUST fail with 400
        with pytest.raises(HTTPException) as exc_bad:
            asyncio.run(
                v3_kb_admin_api.kb_upload_submission(
                    dummy_req,
                    files=[_fake_upload_file("malware.exe", b"MZ")],
                    title="bad",
                    notes="",
                    auto_approve=False,
                    scheme_id="COMPANY_MAIN",
                    skip_duplicates=True,
                    current_user=eng1,
                )
            )
        assert exc_bad.value.status_code == 400

        # 2. Engineer uploads ZIP with auto_approve=True -> RBAC MUST force PENDING_REVIEW!
        res = asyncio.run(
            v3_kb_admin_api.kb_upload_submission(
                dummy_req,
                files=[_fake_upload_file("package.zip", zip_bytes)],
                title="Test New Model Package",
                notes="New blower casing R01",
                auto_approve=True,
                scheme_id="COMPANY_MAIN",
                skip_duplicates=True,
                current_user=eng1,
            )
        )
        assert res["auto_approved"] is False
        sub = res["submission"]
        sub_id = sub["submission_id"]
        assert sub["status"] == "PENDING_REVIEW"
        assert sub["scan_summary"]["new_dxf_count"] >= 1
        assert sub["scan_summary"]["step_count"] == 1
        assert sub["scan_summary"]["paired_step_count"] == 1
        assert sub["ignored_count"] == 1
        # Verify Zip-Slip never escaped outside staging_dir
        assert not (tmp_path / "evil_escape.dxf").exists()
        assert not (staging_dir / "evil_escape.dxf").exists()

        # 3. Another engineer CANNOT delete eng1's submission (403)
        with pytest.raises(HTTPException) as exc_403:
            v3_kb_admin_api.kb_delete_my_submission(sub_id, current_user=eng2)
        assert exc_403.value.status_code == 403

        # 4. Admin lists pending submissions -> sees sub_id
        listed = v3_kb_admin_api.admin_list_submissions(status="PENDING_REVIEW", admin=admin)
        assert listed["pending_count"] == 1
        assert listed["submissions"][0]["submission_id"] == sub_id

        # 5. Admin approves -> background ingest parses DXF + archives DXF & STEP -> APPROVED!
        app_res = v3_kb_admin_api.admin_approve_submission(
            sub_id,
            dummy_req,
            body={"scheme_id": "COMPANY_MAIN", "skip_duplicates": True},
            admin=admin,
        )
        assert app_res["submission"]["status"] == "INGESTING"

        deadline = time.perf_counter() + 15.0
        while time.perf_counter() < deadline:
            st = kb.get_job_status()
            cur_sub = staging.get_submission(sub_id)
            if st["status"] in ("completed", "error") and cur_sub and cur_sub["status"] in ("APPROVED", "FAILED"):
                break
            time.sleep(0.05)

        final_sub = staging.get_submission(sub_id)
        assert final_sub is not None
        assert final_sub["status"] == "APPROVED", f"Unexpected final status: {final_sub}"
        assert final_sub["batch_id"]
        assert (dxf_archive / "1TEST9000H-R01.dxf").is_file()
        assert (hist_dir / "step_reference" / "1TEST9000H-R01.stp").is_file()

        # Verify drawing is live in HistoricalToleranceStoreV3
        dwgs = store.list_drawings(search="1TEST9000H")
        assert dwgs["total"] == 1

        # 6. Admin rolls back batch -> cleanly removed from DB!
        rb = v3_kb_admin_api.kb_rollback_batch(final_sub["batch_id"], admin=admin)
        assert rb["deleted_drawings"] >= 1
        assert store.list_drawings(search="1TEST9000H")["total"] == 0

        # 7. Reject workflow test
        res2 = asyncio.run(
            v3_kb_admin_api.kb_upload_submission(
                dummy_req,
                files=[_fake_upload_file("2AC999999H-R00.dxf", dxf_bytes)],
                title="Draft Drawing",
                notes="",
                auto_approve=False,
                scheme_id="COMPANY_MAIN",
                skip_duplicates=True,
                current_user=eng1,
            )
        )
        sub2_id = res2["submission"]["submission_id"]
        rej = v3_kb_admin_api.admin_reject_submission(
            sub2_id, body={"review_notes": "草稿未簽核"}, admin=admin
        )
        assert rej["submission"]["status"] == "REJECTED"
        assert rej["submission"]["review_notes"] == "草稿未簽核"
        # Engineer can withdraw own rejected submission
        del_res = v3_kb_admin_api.kb_delete_my_submission(sub2_id, current_user=eng1)
        assert del_res["deleted"] is True
        assert staging.get_submission(sub2_id) is None
