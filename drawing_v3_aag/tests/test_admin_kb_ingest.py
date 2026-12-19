"""End-to-End Verification for Admin V3 Company Knowledge Base & Folder Batch Ingestion."""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import ezdxf
from fastapi.testclient import TestClient

from drawing_v3_aag.historical_v3.schema_store import HistoricalToleranceStoreV3
from web_app.backend import v3_aag_api, v3_kb_admin_api
from web_app.backend.account_api import require_admin, require_user
from web_app.backend.identity_store import CurrentUser
from web_app.backend.server import app


def _make_user(*, user_id: str, is_admin: bool) -> CurrentUser:
    return CurrentUser(
        id=user_id,
        username=user_id,
        display_name=f"Test {user_id}",
        email=f"{user_id}@forcecon.com",
        role="ADMIN" if is_admin else "USER",
        is_active=True,
        must_change_password=False,
    )


async def _pass_auth(self, request, call_next):
    return await call_next(request)


def _create_synthetic_shaft_dxf(path: Path) -> None:
    """Create a realistic minimal Forcecon-style shaft 2D DXF with explicit tolerances."""
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    # Shaft outline rectangle (length 22.1 mm, diameter 3.0 mm)
    msp.add_lwpolyline([(0, -1.5), (22.1, -1.5), (22.1, 1.5), (0, 1.5), (0, -1.5)])
    msp.add_line((-2, 0), (24, 0), dxfattribs={"linetype": "CENTER"})
    # Explicit diameter tolerance dimension
    dim_d = msp.add_linear_dim(
        base=(-4.0, 0.0),
        p1=(0.0, -1.5),
        p2=(0.0, 1.5),
        angle=90,
        text="%%C3.00%%P0.005",
    )
    dim_d.render()
    # Explicit overall length asymmetric tolerance dimension
    dim_l = msp.add_linear_dim(
        base=(11.0, 5.0),
        p1=(0.0, 1.5),
        p2=(22.1, 1.5),
        angle=0,
        text="22.10{\\H0.7x;\\S+0.00^-0.10;}",
    )
    dim_l.render()
    # Title block metadata
    msp.add_text("TITLE: SHAFT", dxfattribs={"height": 2.5}).set_placement((30, -10))
    msp.add_text("MATERIAL: SUS420J2", dxfattribs={"height": 2.5}).set_placement((30, -15))
    msp.add_text("PART NO: 2ZZ999010H-R01", dxfattribs={"height": 2.5}).set_placement((30, -20))
    doc.saveas(str(path))


def _create_synthetic_foam_dxf(path: Path) -> None:
    """Create a non-mechanical foam/sponge DXF that must be quarantined by domain guard."""
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (40, 0), (40, 10), (0, 10), (0, 0)])
    dim = msp.add_linear_dim(base=(20, 14), p1=(0, 10), p2=(40, 10), angle=0, text="40.0%%P0.5")
    dim.render()
    msp.add_text("TITLE: FOAM SPONGE PAD", dxfattribs={"height": 2.5}).set_placement((50, 0))
    doc.saveas(str(path))


class TestAdminKnowledgeBaseIngest(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._root = Path(self._tmpdir.name)
        self._hist_dir = self._root / "v3_historical"
        self._hist_dir.mkdir(parents=True, exist_ok=True)
        self._hist_db = self._hist_dir / "v3_historical_tolerances.db"
        self._pers_db = self._root / "v3_personal_memory.db"
        self._inbox = self._root / "inbox"
        self._inbox.mkdir(parents=True, exist_ok=True)
        self._archive = self._hist_dir / "dxf_reference"
        self._archive.mkdir(parents=True, exist_ok=True)

        # Pre-initialize empty historical DB so service mounts it cleanly
        HistoricalToleranceStoreV3(self._hist_db)

        # Save globals & overrides
        self._orig_overrides = dict(app.dependency_overrides)
        self._orig_v3_service = v3_aag_api._v3_service
        self._orig_kb_service = v3_kb_admin_api._kb_admin_service
        self._orig_ref_index = v3_aag_api._ref_dxf_index

        v3_aag_api._v3_service = None
        v3_kb_admin_api._kb_admin_service = None
        v3_aag_api._ref_dxf_index = None

        self._env_patch = patch.dict(
            os.environ,
            {
                "CAD_V3_HISTORICAL_DB": str(self._hist_db),
                "CAD_V3_PERSONAL_DB": str(self._pers_db),
            },
        )
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        app.dependency_overrides.clear()
        app.dependency_overrides.update(self._orig_overrides)
        v3_aag_api._v3_service = self._orig_v3_service
        v3_kb_admin_api._kb_admin_service = self._orig_kb_service
        v3_aag_api._ref_dxf_index = self._orig_ref_index
        self._tmpdir.cleanup()

    def _client_as(self, user: CurrentUser) -> TestClient:
        app.dependency_overrides[require_user] = lambda: user
        if user.is_admin:
            app.dependency_overrides[require_admin] = lambda: user
        elif require_admin in app.dependency_overrides:
            del app.dependency_overrides[require_admin]
        return TestClient(app)

    def test_admin_rbac_and_full_folder_ingest_toggle_rollback_lifecycle(self):
        eng = _make_user(user_id="eng_kb_test", is_admin=False)
        adm = _make_user(user_id="adm_kb_test", is_admin=True)

        # Create 2 synthetic DXFs in temp inbox: 1 core mechanical shaft + 1 quarantined foam pad
        _create_synthetic_shaft_dxf(self._inbox / "2ZZ999010H-R01_SHAFT.dxf")
        _create_synthetic_foam_dxf(self._inbox / "9FOAM8801H_SPONGE_PAD.dxf")

        with patch("web_app.backend.account_api.AuthenticationMiddleware.dispatch", _pass_auth):
            # 1. Non-admin is strictly blocked (403)
            c_eng = self._client_as(eng)
            r_forbid = c_eng.get("/api/admin/v3-kb/overview")
            self.assertEqual(r_forbid.status_code, 403, r_forbid.text)

            # 2. Admin accesses overview & updates folder config
            c_adm = self._client_as(adm)
            r_ov = c_adm.get("/api/admin/v3-kb/overview")
            self.assertEqual(r_ov.status_code, 200, r_ov.text)
            self.assertGreaterEqual(len(r_ov.json()["schemes"]), 1)

            r_cfg = c_adm.put(
                "/api/admin/v3-kb/config",
                json={
                    "inbox_folder": str(self._inbox),
                    "dxf_archive_folder": str(self._archive),
                    "oda_converter_path": "",
                },
            )
            self.assertEqual(r_cfg.status_code, 200, r_cfg.text)
            self.assertEqual(r_cfg.json()["config"]["inbox_folder"], str(self._inbox))

            # 3. Create a custom scheme
            r_sch = c_adm.post(
                "/api/admin/v3-kb/schemes",
                json={"name": "2026 測試新機種庫", "description": "自動化整合測試方案"},
            )
            self.assertEqual(r_sch.status_code, 200, r_sch.text)
            scheme_id = r_sch.json()["scheme"]["scheme_id"]

            # 4. Scan inbox folder
            r_scan = c_adm.post("/api/admin/v3-kb/scan", json={})
            self.assertEqual(r_scan.status_code, 200, r_scan.text)
            scan_data = r_scan.json()
            self.assertTrue(scan_data["exists"])
            self.assertEqual(scan_data["new_dxf_count"], 2)

            # 5. Start background batch ingest
            r_ing = c_adm.post(
                "/api/admin/v3-kb/ingest",
                json={
                    "batch_name": "E2E_TEST_BATCH_01",
                    "scheme_id": scheme_id,
                    "skip_duplicates": True,
                    "notes": "automated test batch",
                },
            )
            self.assertEqual(r_ing.status_code, 200, r_ing.text)

            # Poll until completed
            final_job = None
            for _ in range(80):
                r_st = c_adm.get("/api/admin/v3-kb/ingest/status")
                self.assertEqual(r_st.status_code, 200, r_st.text)
                final_job = r_st.json()["job"]
                if final_job["status"] in ("completed", "failed"):
                    break
                time.sleep(0.1)

            self.assertIsNotNone(final_job)
            self.assertEqual(final_job["status"], "completed", final_job)
            batch_id = final_job["batch_id"]
            self.assertTrue(batch_id)
            res = final_job["result"]
            self.assertEqual(res["core_drawings"], 1, res)
            self.assertEqual(res["quarantined_drawings"], 1, res)
            self.assertGreaterEqual(res["eligible_cases"], 1, res)

            # Verify DXF was archived for traceable preview
            archived_dxfs = list(self._archive.glob("*.dxf"))
            self.assertGreaterEqual(len(archived_dxfs), 1)

            # 6. Verify /api/v3/reference-drawing resolves newly archived DXF to SVG
            r_dwgs = c_adm.get("/api/admin/v3-kb/drawings", params={"batch_id": batch_id})
            self.assertEqual(r_dwgs.status_code, 200, r_dwgs.text)
            items = r_dwgs.json()["items"]
            self.assertEqual(len(items), 2)
            shaft_row = next(it for it in items if it["drawing_domain"] == "CORE_MECHANICAL")
            shaft_file = shaft_row["drawing_file"]
            self.assertGreaterEqual(shaft_row["eligible_cases"], 1)

            r_svg = c_adm.get(f"/api/v3/reference-drawing/{shaft_file}?source=company")
            self.assertEqual(r_svg.status_code, 200, r_svg.text)
            self.assertIn("image/svg+xml", r_svg.headers.get("content-type", ""))

            # 7. Toggle disable -> eligible_cases drops to 0; toggle enable -> restores!
            r_dis = c_adm.patch(f"/api/admin/v3-kb/drawings/{shaft_file}", json={"enabled": False})
            self.assertEqual(r_dis.status_code, 200, r_dis.text)
            self.assertEqual(r_dis.json()["eligible_cases"], 0)

            r_en = c_adm.patch(f"/api/admin/v3-kb/drawings/{shaft_file}", json={"enabled": True})
            self.assertEqual(r_en.status_code, 200, r_en.text)
            self.assertGreaterEqual(r_en.json()["eligible_cases"], 1)

            # 8. Rollback INITIAL_CORPUS must be rejected (400)
            r_init_rb = c_adm.post("/api/admin/v3-kb/batches/INITIAL_CORPUS/rollback")
            self.assertEqual(r_init_rb.status_code, 400)

            # 9. Rollback test batch removes all batch drawings & cases atomically
            r_rb = c_adm.post(f"/api/admin/v3-kb/batches/{batch_id}/rollback")
            self.assertEqual(r_rb.status_code, 200, r_rb.text)
            self.assertEqual(r_rb.json()["deleted_drawings"], 2)

            r_after = c_adm.get("/api/admin/v3-kb/drawings", params={"batch_id": batch_id})
            self.assertEqual(r_after.json()["total"], 0)


if __name__ == "__main__":
    unittest.main()
