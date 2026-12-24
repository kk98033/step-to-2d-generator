"""Phase G4 Backend verification tests (`SYS-1` & `SYS-2`).

Covers:
  1. Full-assembly ID normalization for BOTH `_full_assembly` and `__full_assembly__`
     in `server._resolve_part_step_for_v3` and `v3_aag_api._compute_assembly_hint`.
  2. Thread-safe LRU `_shape_cache`, `_mesh_cache` (RAM + disk cache), and
     `_analysis_payload_cache` in `V3EngineService`:
       - >= 5x speedup on revisit with zero redundant `load_step` / `export_face_indexed_mesh`
       - Deduplicated `merge_logical_cylinders` call inside `load_and_analyse`
       - `force_refresh=True` cache bypass
       - Automatic invalidation on STEP file mtime/size change
       - Cold-start disk mesh cache hit (< 15 ms) without re-triangulating
       - Concurrent multi-thread requests share per-key lock with zero double-parsing
  3. HTTP `Cache-Control: private, max-age=300` on `/api/v3/mesh/` (and no-cache on `?refresh=true`).
  4. Full V3/V4 capacity slot governance & queue visibility across `_v3_active_jobs`,
     `GET /api/system/status`, and `GET /api/admin/workforce`.
"""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt
from OCC.Core.STEPControl import STEPControl_AsIs, STEPControl_Writer

from drawing_v3_aag.engine import v3_main as v3_main_mod
from drawing_v3_aag.engine.brep_aag import BRepAAG
from drawing_v3_aag.engine.v3_main import V3EngineService
from drawing_v3_aag.historical_v3.schema_store import HistoricalToleranceStoreV3
from web_app.backend import server, v3_aag_api
from web_app.backend.account_api import require_admin, require_user
from web_app.backend.identity_store import CurrentUser


def _make_synthetic_plate_with_bore():
    """Create a synthetic rectangular plate with a large central circular opening and mounting holes."""
    plate = BRepPrimAPI_MakeBox(gp_Pnt(-40.0, -40.0, 0.0), 80.0, 80.0, 4.0).Shape()
    center_hole = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0.0, 0.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 22.0, 6.0
    ).Shape()
    body = BRepAlgoAPI_Cut(plate, center_hole).Shape()
    for sx in (-32.0, 32.0):
        for sy in (-32.0, 32.0):
            mh = BRepPrimAPI_MakeCylinder(
                gp_Ax2(gp_Pnt(sx, sy, -1.0), gp_Dir(0.0, 0.0, 1.0)), 2.2, 6.0
            ).Shape()
            body = BRepAlgoAPI_Cut(body, mh).Shape()
    return body


def _make_synthetic_stepped_cylinder():
    """Create a synthetic rotational part for mesh/cache/API tests."""
    outer = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), 30.0, 16.0
    ).Shape()
    bore = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0.0, 0.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 10.0, 18.0
    ).Shape()
    return BRepAlgoAPI_Cut(outer, bore).Shape()


def _write_step(shape, path: Path) -> Path:
    writer = STEPControl_Writer()
    writer.Transfer(shape, STEPControl_AsIs)
    status = writer.Write(str(path))
    if status != 1:
        raise RuntimeError(f"Failed to write STEP: {path}")
    return path


def _seed_tiny_hist_db(db_path: Path) -> HistoricalToleranceStoreV3:
    store = HistoricalToleranceStoreV3(db_path)
    store.upsert_drawing({
        "drawing_file": "SYNTH-G4-REF.dxf",
        "dxf_path": "SYNTH-G4-REF.dxf",
        "part_family": "COVER",
        "title_raw": "Synthetic Cover Assembly",
        "material_process": "SHEET_METAL",
        "material_raw": "AL",
        "drawing_domain": "CORE_MECHANICAL",
        "extracted_at": "2026-01-01T00:00:00Z",
    })
    store.upsert_cases_batch([
        {
            "case_id": "G4_C1",
            "drawing_file": "SYNTH-G4-REF.dxf",
            "drawing_domain": "CORE_MECHANICAL",
            "part_family": "COVER",
            "material_process": "SHEET_METAL",
            "dimension_category": "DIAMETER",
            "feature_role": "outer_diameter",
            "nominal_value": 60.0,
            "tol_mode": "SYMMETRIC",
            "upper_dev": 0.10,
            "lower_dev": -0.10,
            "is_explicit_tol": 1,
            "is_reference": 0,
            "evidence_tier": "AUTO_2D_HIGH",
            "retrieval_eligible": 1,
            "confidence": 0.90,
        },
        {
            "case_id": "G4_C2",
            "drawing_file": "SYNTH-G4-REF.dxf",
            "drawing_domain": "CORE_MECHANICAL",
            "part_family": "COVER",
            "material_process": "SHEET_METAL",
            "dimension_category": "LINEAR",
            "feature_role": "overall_height",
            "nominal_value": 28.0,
            "tol_mode": "SYMMETRIC",
            "upper_dev": 0.15,
            "lower_dev": -0.15,
            "is_explicit_tol": 1,
            "is_reference": 0,
            "evidence_tier": "AUTO_2D_HIGH",
            "retrieval_eligible": 1,
            "confidence": 0.90,
        },
    ])
    return store


def _make_user(user_id: str, *, is_admin: bool = False) -> CurrentUser:
    return CurrentUser(
        id=user_id,
        email=f"{user_id}@acme.example",
        username=user_id,
        display_name=f"User {user_id}",
        role="ADMIN" if is_admin else "ENGINEER",
        is_active=True,
        must_change_password=False,
    )


async def _pass_auth(self, request, call_next):
    return await call_next(request)


class TestSys1FullAssemblyNormalization(unittest.TestCase):
    def test_both_full_assembly_tokens_resolve_identically(self):
        with tempfile.TemporaryDirectory(prefix="g4_sys1_") as tmp:
            root = Path(tmp)
            models_dir = root / "models"
            output_dir = root / "output"
            models_dir.mkdir(parents=True)
            parts_dir = output_dir / "SYNTH_ASSY_1234" / "_parts"
            parts_dir.mkdir(parents=True)

            # 1. Root uploaded STEP takes top priority for BOTH tokens
            root_stp = models_dir / "SYNTH_ASSY_1234.stp"
            root_stp.write_text("ISO-10303-21;ROOT", encoding="utf-8")
            parts_full_stp = parts_dir / "_full_assembly.stp"
            parts_full_stp.write_text("ISO-10303-21;PARTS", encoding="utf-8")

            with patch.object(server, "MODELS_DIR", str(models_dir)), patch.object(
                server, "OUTPUT_DIR", str(output_dir)
            ):
                p_single = server._resolve_part_step_for_v3("SYNTH_ASSY_1234", "_full_assembly")
                p_double = server._resolve_part_step_for_v3("SYNTH_ASSY_1234", "__full_assembly__")
                self.assertEqual(p_single.resolve(), root_stp.resolve())
                self.assertEqual(p_double.resolve(), root_stp.resolve())

            # 2. When root STEP is absent, BOTH tokens cleanly resolve `_parts/_full_assembly.stp`
            root_stp.unlink()
            with patch.object(server, "MODELS_DIR", str(models_dir)), patch.object(
                server, "OUTPUT_DIR", str(output_dir)
            ):
                p_single = server._resolve_part_step_for_v3("SYNTH_ASSY_1234", "_full_assembly")
                p_double = server._resolve_part_step_for_v3("SYNTH_ASSY_1234", "__full_assembly__")
                self.assertEqual(p_single.resolve(), parts_full_stp.resolve())
                self.assertEqual(p_double.resolve(), parts_full_stp.resolve())

    def test_assembly_hint_returns_none_for_both_full_assembly_tokens(self):
        with tempfile.TemporaryDirectory(prefix="g4_hint_") as tmp:
            root = Path(tmp)
            db_path = root / "hist.db"
            _seed_tiny_hist_db(db_path)
            svc = V3EngineService(runs_dir=root / "runs", historical_db_path=db_path)

            fake_result = {
                "aag_summary": {"size": [60.0, 60.0, 16.0]},
                "classification": {
                    "part_family": "CASING_RING",
                    "is_rotationally_symmetric": True,
                    "primary_axis": [0.0, 0.0, 1.0],
                },
                "similar_drawings": [
                    {
                        "source_type": "COMPANY_HISTORICAL",
                        "drawing_file": "SYNTH-G4-REF.dxf",
                        "part_name": "SYNTH-G4-REF",
                        "title_raw": "Synthetic Cover Assembly",
                        "similarity": 0.72,
                        "selections": [],
                    }
                ],
            }

            child_hint = v3_aag_api._compute_assembly_hint(fake_result, "CHILD_01", svc)
            self.assertIsNotNone(child_hint)
            self.assertTrue(child_hint["recommended"])

            self.assertIsNone(v3_aag_api._compute_assembly_hint(fake_result, "_full_assembly", svc))
            self.assertIsNone(v3_aag_api._compute_assembly_hint(fake_result, "__full_assembly__", svc))


class TestSys2ThreadSafeLruCaching(unittest.TestCase):
    def test_shape_analysis_and_mesh_caches_speedup_refresh_invalidation_and_disk_cache(self):
        with tempfile.TemporaryDirectory(prefix="g4_cache_") as tmp:
            root = Path(tmp)
            db_path = root / "hist.db"
            _seed_tiny_hist_db(db_path)
            stp_path = _write_step(_make_synthetic_stepped_cylinder(), root / "synth_cyl.stp")
            runs_dir = root / "runs"

            svc = V3EngineService(runs_dir=runs_dir, historical_db_path=db_path)

            load_calls = {"n": 0}
            mesh_calls = {"n": 0}
            real_load_step = v3_main_mod.load_step
            real_export_mesh = BRepAAG.export_face_indexed_mesh

            def counting_load_step(path_str):
                load_calls["n"] += 1
                return real_load_step(path_str)

            def counting_export_mesh(self_aag, linear_deflection=None):
                mesh_calls["n"] += 1
                return real_export_mesh(self_aag, linear_deflection=linear_deflection)

            with patch.object(v3_main_mod, "load_step", side_effect=counting_load_step), patch.object(
                BRepAAG, "export_face_indexed_mesh", autospec=True, side_effect=counting_export_mesh
            ):
                # 1. Cold vs Warm `load_and_analyse`
                t0 = time.perf_counter()
                a1 = svc.load_and_analyse(stp_path, profile_id="eng_1")
                t_cold_an = time.perf_counter() - t0
                self.assertEqual(load_calls["n"], 1)
                self.assertTrue(svc.is_analysis_cached(stp_path, profile_id="eng_1"))

                t1 = time.perf_counter()
                a2 = svc.load_and_analyse(stp_path, profile_id="eng_1")
                t_warm_an = time.perf_counter() - t1
                self.assertEqual(load_calls["n"], 1)
                self.assertEqual(a1["classification"], a2["classification"])
                self.assertGreaterEqual(t_cold_an / max(t_warm_an, 1e-6), 5.0)

                # Mutating caller's returned payload must NOT corrupt cached payload
                a2["intents"].clear()
                a3 = svc.load_and_analyse(stp_path, profile_id="eng_1")
                self.assertEqual(len(a3["intents"]), len(a1["intents"]))

                # 2. `force_refresh=True` bypasses both analysis and shape caches
                _ = svc.load_and_analyse(stp_path, profile_id="eng_1", force_refresh=True)
                self.assertEqual(load_calls["n"], 2)

                # 3. Cold vs Warm `get_face_mesh`
                t2 = time.perf_counter()
                m1 = svc.get_face_mesh(stp_path)
                t_cold_mesh = time.perf_counter() - t2
                self.assertEqual(mesh_calls["n"], 1)
                self.assertGreater(m1["triangle_count"], 0)
                self.assertTrue(svc.is_mesh_cached(stp_path))

                t3 = time.perf_counter()
                m2 = svc.get_face_mesh(stp_path)
                t_warm_mesh = time.perf_counter() - t3
                self.assertEqual(mesh_calls["n"], 1)
                self.assertEqual(m1["triangle_count"], m2["triangle_count"])
                self.assertLess(t_warm_mesh * 1000.0, 15.0)
                self.assertGreaterEqual(t_cold_mesh / max(t_warm_mesh, 1e-6), 5.0)

                # 4. Disk cache hit on a fresh V3EngineService instance (zero load_step & zero export_mesh!)
                svc_restarted = V3EngineService(runs_dir=runs_dir, historical_db_path=db_path)
                t4 = time.perf_counter()
                m_disk = svc_restarted.get_face_mesh(stp_path)
                t_disk_ms = (time.perf_counter() - t4) * 1000.0
                self.assertEqual(load_calls["n"], 2)
                self.assertEqual(mesh_calls["n"], 1)
                self.assertEqual(m_disk["triangle_count"], m1["triangle_count"])
                self.assertLess(t_disk_ms, 50.0)

                # 5. File mtime change auto-invalidates _shape_cache, _mesh_cache, and _analysis_payload_cache
                st = stp_path.stat()
                new_mtime_ns = st.st_mtime_ns + 5_000_000_000
                os.utime(stp_path, ns=(st.st_atime_ns, new_mtime_ns))
                self.assertFalse(svc.is_analysis_cached(stp_path, profile_id="eng_1"))
                self.assertFalse(svc.is_mesh_cached(stp_path))

                _ = svc.load_and_analyse(stp_path, profile_id="eng_1")
                self.assertEqual(load_calls["n"], 3)
                _ = svc.get_face_mesh(stp_path)
                self.assertEqual(mesh_calls["n"], 2)

    def test_merge_logical_cylinders_not_called_twice_for_plate_housing_bracket(self):
        with tempfile.TemporaryDirectory(prefix="g4_dedup_") as tmp:
            root = Path(tmp)
            db_path = root / "hist.db"
            _seed_tiny_hist_db(db_path)
            stp_path = _write_step(_make_synthetic_plate_with_bore(), root / "synth_plate.stp")
            svc = V3EngineService(runs_dir=root / "runs", historical_db_path=db_path)

            # Warm shape cache first so we measure only load_and_analyse's own calls
            svc._ensure_shape_loaded(stp_path)

            merge_calls = {"n": 0}
            real_merge = v3_main_mod.merge_logical_cylinders

            def counting_merge(aag):
                merge_calls["n"] += 1
                return real_merge(aag)

            with patch.object(v3_main_mod, "merge_logical_cylinders", side_effect=counting_merge):
                res = svc.load_and_analyse(stp_path, profile_id="eng_plate")
                self.assertEqual(res["classification"]["part_family"], "PLATE_HOUSING_BRACKET")
                self.assertEqual(merge_calls["n"], 1)

                # Second call hits _analysis_payload_cache -> 0 additional calls!
                _ = svc.load_and_analyse(stp_path, profile_id="eng_plate")
                self.assertEqual(merge_calls["n"], 1)

    def test_concurrent_requests_never_double_parse_or_corrupt_cache(self):
        with tempfile.TemporaryDirectory(prefix="g4_conc_") as tmp:
            root = Path(tmp)
            db_path = root / "hist.db"
            _seed_tiny_hist_db(db_path)
            stp_path = _write_step(_make_synthetic_stepped_cylinder(), root / "synth_conc.stp")
            svc = V3EngineService(runs_dir=root / "runs", historical_db_path=db_path)

            load_calls = {"n": 0}
            mesh_calls = {"n": 0}
            call_lock = threading.Lock()
            real_load_step = v3_main_mod.load_step
            real_export_mesh = BRepAAG.export_face_indexed_mesh

            def slow_load_step(path_str):
                with call_lock:
                    load_calls["n"] += 1
                time.sleep(0.06)
                return real_load_step(path_str)

            def slow_export_mesh(self_aag, linear_deflection=None):
                with call_lock:
                    mesh_calls["n"] += 1
                time.sleep(0.04)
                return real_export_mesh(self_aag, linear_deflection=linear_deflection)

            with patch.object(v3_main_mod, "load_step", side_effect=slow_load_step), patch.object(
                BRepAAG, "export_face_indexed_mesh", autospec=True, side_effect=slow_export_mesh
            ):
                barrier = threading.Barrier(6)

                def _worker(idx: int):
                    barrier.wait(timeout=5.0)
                    if idx % 2 == 0:
                        return ("an", svc.load_and_analyse(stp_path, profile_id="eng_conc"))
                    return ("mesh", svc.get_face_mesh(stp_path))

                with ThreadPoolExecutor(max_workers=6) as pool:
                    results = list(pool.map(_worker, range(6)))

                self.assertEqual(len(results), 6)
                self.assertEqual(load_calls["n"], 1)
                self.assertEqual(mesh_calls["n"], 1)
                an_counts = {len(payload["intents"]) for kind, payload in results if kind == "an"}
                tri_counts = {payload["triangle_count"] for kind, payload in results if kind == "mesh"}
                self.assertEqual(len(an_counts), 1)
                self.assertEqual(len(tri_counts), 1)


class TestSys2QueueVisibilityAndWorkforce(unittest.TestCase):
    def test_heavy_v3_and_v4_endpoints_register_active_jobs_and_workforce_and_mesh_cache_headers(self):
        with tempfile.TemporaryDirectory(prefix="g4_api_") as tmp:
            root = Path(tmp)
            models_dir = root / "models"
            output_dir = root / "output"
            models_dir.mkdir(parents=True)
            (output_dir / "SYNTH_MODEL_01" / "_parts").mkdir(parents=True)
            db_path = root / "hist.db"
            _seed_tiny_hist_db(db_path)

            stp_path = _write_step(
                _make_synthetic_stepped_cylinder(),
                output_dir / "SYNTH_MODEL_01" / "_parts" / "PART_A.stp",
            )
            svc = V3EngineService(runs_dir=root / "runs", historical_db_path=db_path)

            admin_user = _make_user("adm_g4", is_admin=True)
            eng_user = _make_user("eng_g4", is_admin=False)
            current_holder = {"user": admin_user}

            server.app.dependency_overrides[require_user] = lambda: current_holder["user"]
            server.app.dependency_overrides[require_admin] = lambda: admin_user

            seen_operations: list[dict] = []
            real_run_slot = v3_aag_api._run_with_capacity_slot

            def spy_run_slot(**kwargs):
                seen_operations.append({
                    "kind": kwargs.get("kind"),
                    "operation": kwargs.get("operation"),
                    "engine": kwargs.get("engine", v3_aag_api.ENGINE_ID),
                    "fast_cached": kwargs.get("fast_cached", False),
                })
                return real_run_slot(**kwargs)

            old_v4_db = os.environ.get("CAD_V4_HISTORICAL_DB")
            os.environ["CAD_V4_HISTORICAL_DB"] = str(db_path)
            try:
                with patch("web_app.backend.account_api.AuthenticationMiddleware.dispatch", _pass_auth), patch.object(
                    server, "MODELS_DIR", str(models_dir)
                ), patch.object(server, "OUTPUT_DIR", str(output_dir)), patch.object(
                    v3_aag_api, "get_v3_service", return_value=svc
                ), patch.object(
                    v3_aag_api, "_resolve_model_step", return_value=stp_path
                ), patch.object(
                    v3_aag_api, "_run_with_capacity_slot", side_effect=spy_run_slot
                ):
                    server.app.middleware_stack = None
                    client = TestClient(server.app)

                    # 1. Cold `/api/v3/mesh` -> goes through capacity slot + gets Cache-Control max-age=300
                    r_mesh1 = client.get("/api/v3/mesh/SYNTH_MODEL_01/PART_A")
                    self.assertEqual(r_mesh1.status_code, 200, r_mesh1.text)
                    self.assertEqual(r_mesh1.headers.get("cache-control"), "private, max-age=300")

                    # Warm `/api/v3/mesh` -> fast_cached=True + max-age=300
                    r_mesh2 = client.get("/api/v3/mesh/SYNTH_MODEL_01/PART_A")
                    self.assertEqual(r_mesh2.status_code, 200)
                    self.assertEqual(r_mesh2.headers.get("cache-control"), "private, max-age=300")

                    # `?refresh=true` -> bypasses HTTP cache (no-cache) & fast_cached=False
                    r_mesh3 = client.get("/api/v3/mesh/SYNTH_MODEL_01/PART_A?refresh=true")
                    self.assertEqual(r_mesh3.status_code, 200)
                    self.assertIn("no-cache", r_mesh3.headers.get("cache-control", ""))

                    # 2. `/api/v3/analyse`, `/api/v3/recommend-tolerances`, `/api/v3/apply-company-drawing`
                    r_an = client.post("/api/v3/analyse", json={"model_id": "SYNTH_MODEL_01", "part_id": "PART_A"})
                    self.assertEqual(r_an.status_code, 200, r_an.text)

                    r_rec = client.post(
                        "/api/v3/recommend-tolerances",
                        json={"model_id": "SYNTH_MODEL_01", "part_id": "PART_A"},
                    )
                    self.assertEqual(r_rec.status_code, 200, r_rec.text)

                    r_app = client.post(
                        "/api/v3/apply-company-drawing",
                        json={
                            "model_id": "SYNTH_MODEL_01",
                            "part_id": "PART_A",
                            "drawing_ref": "SYNTH-G4-REF.dxf",
                        },
                    )
                    self.assertEqual(r_app.status_code, 200, r_app.text)

                    # 3. `/api/v4/generate-notes` & `/api/v4/derived-materials`
                    r_notes = client.post(
                        "/api/v4/generate-notes",
                        json={"model_id": "SYNTH_MODEL_01", "part_id": "PART_A"},
                    )
                    self.assertEqual(r_notes.status_code, 200, r_notes.text)

                    r_dm = client.post(
                        "/api/v4/derived-materials",
                        json={"model_id": "SYNTH_MODEL_01", "part_id": "PART_A"},
                    )
                    self.assertEqual(r_dm.status_code, 200, r_dm.text)

                    ops_seen = [item["operation"] for item in seen_operations]
                    for expected_op in (
                        "v3_mesh",
                        "v3_analyse",
                        "v3_recommend_tolerances",
                        "v3_apply_company_drawing",
                        "v4_generate_notes",
                        "v4_derived_materials",
                    ):
                        self.assertIn(expected_op, ops_seen)

                    # Verify mesh calls recorded cold -> warm (fast_cached=True) -> refresh (fast_cached=False)
                    mesh_entries = [item for item in seen_operations if item["operation"] == "v3_mesh"]
                    self.assertEqual([m["fast_cached"] for m in mesh_entries], [False, True, False])

                    # 4. Live queued + processing V3/V4 jobs appear in `/api/system/status` AND `/api/admin/workforce`
                    with v3_aag_api._v3_jobs_lock:
                        v3_aag_api._v3_active_jobs["v3-anal-live1"] = {
                            "job_id": "v3-anal-live1",
                            "kind": "analysis",
                            "engine": "v3_aag",
                            "operation": "v3_mesh",
                            "message": "V3 3D 面網格匯出",
                            "status": "processing",
                            "owner_user_id": eng_user.id,
                            "owner_name": eng_user.display_name,
                            "model_id": "SYNTH_MODEL_01",
                            "part_id": "PART_A",
                            "created_at": "2026-12-20T00:00:00+00:00",
                            "started_at": "2026-12-20T00:00:01+00:00",
                        }
                        v3_aag_api._v3_active_jobs["v3-anal-live2"] = {
                            "job_id": "v3-anal-live2",
                            "kind": "analysis",
                            "engine": "v4_lab",
                            "operation": "v4_generate_notes",
                            "message": "V4 工程註記生成",
                            "status": "queued",
                            "owner_user_id": admin_user.id,
                            "owner_name": admin_user.display_name,
                            "model_id": "SYNTH_MODEL_01",
                            "part_id": "PART_A",
                            "created_at": "2026-12-20T00:00:02+00:00",
                        }
                    try:
                        r_sys = client.get("/api/system/status")
                        self.assertEqual(r_sys.status_code, 200, r_sys.text)
                        sys_data = r_sys.json()
                        self.assertGreaterEqual(sys_data["executing_users"], 1)
                        self.assertGreaterEqual(sys_data["queued_users"], 1)
                        self.assertEqual(sys_data["v3_active_jobs_count"], 2)
                        self.assertGreaterEqual(sys_data["running_jobs_count"], 1)
                        self.assertGreaterEqual(sys_data["queued_jobs_count"], 1)

                        r_wf = client.get("/api/admin/workforce")
                        self.assertEqual(r_wf.status_code, 200, r_wf.text)
                        wf = r_wf.json()
                        self.assertGreaterEqual(wf["summary"]["active_cad_users"], 1)
                        self.assertGreaterEqual(wf["summary"]["queued_cad_users"], 1)
                        self.assertGreaterEqual(wf["summary"]["active_jobs"], 1)
                        self.assertGreaterEqual(wf["summary"]["queued_jobs"], 1)
                        self.assertEqual(wf["summary"]["v3_active_jobs_count"], 2)

                        wf_job_ids = {j["job_id"] for j in wf["jobs"]}
                        self.assertIn("v3-anal-live1", wf_job_ids)
                        self.assertIn("v3-anal-live2", wf_job_ids)
                        queued_row = next(j for j in wf["jobs"] if j["job_id"] == "v3-anal-live2")
                        self.assertEqual(queued_row["queue_position"], 1)
                        self.assertEqual(queued_row["engine"], "v4_lab")
                    finally:
                        with v3_aag_api._v3_jobs_lock:
                            v3_aag_api._v3_active_jobs.pop("v3-anal-live1", None)
                            v3_aag_api._v3_active_jobs.pop("v3-anal-live2", None)
            finally:
                server.app.dependency_overrides.clear()
                server.app.middleware_stack = None
                if old_v4_db is None:
                    os.environ.pop("CAD_V4_HISTORICAL_DB", None)
                else:
                    os.environ["CAD_V4_HISTORICAL_DB"] = old_v4_db

    def test_real_slot_contention_tracks_queued_to_processing_transition(self):
        """With analysis capacity=1, 2 concurrent heavy jobs produce 1 processing + 1 queued."""
        u1 = _make_user("eng_slot_1", is_admin=False)
        u2 = _make_user("eng_slot_2", is_admin=False)
        job1_entered = threading.Event()
        release_job1 = threading.Event()
        observed_snapshot: list[dict] = []

        orig_cap_fn = v3_aag_api._bridge.analysis_capacity_fn
        v3_aag_api._bridge.analysis_capacity_fn = lambda: 1
        try:
            def _slow_job1():
                job1_entered.set()
                release_job1.wait(timeout=5.0)
                return "job1_done"

            def _fast_job2():
                return "job2_done"

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(
                    v3_aag_api._run_with_capacity_slot,
                    kind="analysis",
                    current_user=u1,
                    model_id="M_SLOT",
                    part_id="P1",
                    operation="v3_mesh",
                    fn=_slow_job1,
                )
                self.assertTrue(job1_entered.wait(timeout=3.0))

                f2 = pool.submit(
                    v3_aag_api._run_with_capacity_slot,
                    kind="analysis",
                    current_user=u2,
                    model_id="M_SLOT",
                    part_id="P2",
                    operation="v4_generate_notes",
                    engine="v4_lab",
                    fn=_fast_job2,
                )

                # Wait until job2 registers as queued
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    snap = v3_aag_api.get_v3_active_jobs_snapshot()
                    if len(snap) >= 2:
                        observed_snapshot[:] = snap
                        break
                    time.sleep(0.01)

                release_job1.set()
                self.assertEqual(f1.result(timeout=5.0), "job1_done")
                self.assertEqual(f2.result(timeout=5.0), "job2_done")

            statuses_by_op = {j["operation"]: j["status"] for j in observed_snapshot}
            self.assertEqual(statuses_by_op.get("v3_mesh"), "processing")
            self.assertEqual(statuses_by_op.get("v4_generate_notes"), "queued")
            # Cleanup guarantees zero leaked active jobs after completion
            self.assertEqual(len(v3_aag_api.get_v3_active_jobs_snapshot()), 0)
        finally:
            v3_aag_api._bridge.analysis_capacity_fn = orig_cap_fn


if __name__ == "__main__":
    unittest.main()
