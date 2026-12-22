"""80-User Concurrency Queue, F5 Refresh Resume, & Persistent On-Disk 3D Geometry Cache Tests."""
from __future__ import annotations

import asyncio
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from fastapi import HTTPException

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _make_user(uid: str, *, is_admin: bool = False):
    return SimpleNamespace(
        id=uid,
        display_name=f"Engineer {uid}",
        email=f"{uid}@forcecon.com.tw",
        role="ADMIN" if is_admin else "ENGINEER",
        is_admin=is_admin,
    )


def _create_synthetic_step(path: Path) -> Path:
    """Create a real minimal OpenCASCADE STEP box with a through-hole for genuine AAG testing."""
    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt
    from OCC.Core.IFSelect import IFSelect_RetDone
    from OCC.Core.STEPControl import STEPControl_AsIs, STEPControl_Writer

    box = BRepPrimAPI_MakeBox(60.0, 40.0, 12.0).Shape()
    cyl = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(30.0, 20.0, -2.0), gp_Dir(0.0, 0.0, 1.0)), 6.0, 16.0).Shape()
    part = BRepAlgoAPI_Cut(box, cyl).Shape()

    writer = STEPControl_Writer()
    writer.Transfer(part, STEPControl_AsIs)
    status = writer.Write(str(path))
    assert status == IFSelect_RetDone
    return path


def test_persistent_disk_3d_geometry_cache_and_render_history_decoupling(tmp_path):
    """Verify:
    1) 3D B-Rep AAG geometry is saved to persistent _geom_analysis_cache on disk.
    2) Writing to v3_render_history NEVER bumps ref_state_version or evicts RAM analysis cache.
    3) After simulated server restart (fresh V3EngineService, empty RAM), load_and_analyse
       loads directly from disk cache with ZERO OpenCASCADE load_step calls even for another user!
    4) force_refresh=True bypasses cache and invokes load_step.
    """
    from drawing_v3_aag.engine import v3_main
    from drawing_v3_aag.engine.v3_main import V3EngineService

    step_path = _create_synthetic_step(tmp_path / "synthetic_plate.stp")
    runs_dir = tmp_path / "runs"
    personal_db = tmp_path / "personal.db"

    # 1. Cold run computes genuine 3D B-Rep AAG & writes disk cache
    svc1 = V3EngineService(runs_dir, personal_db_path=personal_db)
    res1 = svc1.load_and_analyse(step_path, profile_id="eng_1")
    assert len(res1["intents"]) >= 3
    assert svc1.is_analysis_cached(step_path, profile_id="eng_1") is True

    geom_files = list((runs_dir / "_geom_analysis_cache").glob("geom_*.json"))
    assert len(geom_files) == 1, f"Expected 1 persistent geom cache file, got {geom_files}"

    # 2. Saving a row to v3_render_history MUST NOT bump ref_state_version or evict RAM cache!
    ver_before = svc1.store.get_ref_state_version("eng_1")
    key_before = svc1._analysis_cache_key(step_path, profile_id="eng_1", customer_id=None)
    assert svc1._lookup_analysis_cache(key_before) is not None

    svc1.store.save_render_history(
        profile_id="eng_1",
        model_id="m1",
        part_id="p1",
        part_name="synthetic_plate",
        render_id="r_test_001",
        render_cache_key="rk_001",
        engine_version="5.5.0",
        render_theme="dark",
        paper_scale_label="1:1",
        dimension_count=4,
        gates_passed_count=14,
        gates_total=14,
        material_process="UNSPECIFIED",
        reference_drawing_file="",
        output_dir_rel="r_test_001",
        result_payload={"success": True},
        request_payload={"selections": []},
    )
    ver_after = svc1.store.get_ref_state_version("eng_1")
    assert ver_after == ver_before, "v3_render_history writes MUST NOT invalidate 3D analysis cache!"
    key_after = svc1._analysis_cache_key(step_path, profile_id="eng_1", customer_id=None)
    assert key_after == key_before
    assert svc1._lookup_analysis_cache(key_after) is not None

    # Mutating profile preferences DOES bump ref_state_version cleanly
    svc1.store.update_profile("eng_1", default_render_theme="light")
    assert svc1.store.get_ref_state_version("eng_1")[0] == ver_before[0] + 1

    # 3. Simulate full server restart (brand-new V3EngineService, completely empty RAM!)
    svc2 = V3EngineService(runs_dir, personal_db_path=personal_db)
    # Different engineer eng_80 under default COMPANY_ONLY shares the pure 3D disk cache!
    assert svc2.is_analysis_cached(step_path, profile_id="eng_80") is True

    with mock.patch.object(
        v3_main,
        "load_step",
        side_effect=AssertionError("load_step MUST NOT be called on persistent disk geometry cache hit!"),
    ):
        t0 = time.perf_counter()
        res2 = svc2.load_and_analyse(step_path, profile_id="eng_80")
        dt_ms = (time.perf_counter() - t0) * 1000.0

    assert res2["classification"] == res1["classification"]
    assert len(res2["intents"]) == len(res1["intents"])
    assert res2["recommended_include_section"] == res1["recommended_include_section"]
    assert dt_ms < 250.0, f"Disk cache hit should be instant, took {dt_ms:.1f}ms"

    # 4. Explicit force_refresh=True DOES bypass disk cache and invoke load_step
    call_count = 0
    real_load_step = v3_main.load_step

    def _counting_load_step(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return real_load_step(*args, **kwargs)

    with mock.patch.object(v3_main, "load_step", side_effect=_counting_load_step):
        svc2.load_and_analyse(step_path, profile_id="eng_80", force_refresh=True)
    assert call_count == 1


def test_persistent_disk_company_apply_cache_survives_restart(tmp_path):
    """Verify map_company_drawing_rules caches persistently on disk and shares across engineers."""
    from drawing_v3_aag.engine.v3_main import V3EngineService

    stp = tmp_path / "part_a.stp"
    stp.write_text("ISO-10303-21;DUMMY;", encoding="utf-8")
    runs_dir = tmp_path / "runs"
    personal_db = tmp_path / "personal.db"

    svc1 = V3EngineService(runs_dir, personal_db_path=personal_db)
    compute_calls = 0

    def _fake_compute(*_args, **_kwargs):
        nonlocal compute_calls
        compute_calls += 1
        return {
            "drawing_file": "REF_001.dxf",
            "part_name": "REF_001",
            "matched_count": 3,
            "unmatched_count": 0,
            "matched_items": [{"intent_id": "i1", "model_nominal": 10.0}],
            "matched": [{"intent_id": "i1", "model_nominal": 10.0}],
            "recommended_views": ["front", "right"],
        }

    with mock.patch.object(svc1, "_compute_company_drawing_rules", side_effect=_fake_compute):
        r1 = svc1.map_company_drawing_rules(stp, "REF_001.dxf", profile_id="eng_1")
        r1_again = svc1.map_company_drawing_rules(stp, "REF_001.dxf", profile_id="eng_2")
    assert compute_calls == 1
    assert r1 == r1_again

    # Brand-new V3EngineService after restart -> MUST hit persistent disk apply cache!
    svc2 = V3EngineService(runs_dir, personal_db_path=personal_db)
    assert svc2.is_company_apply_cached(stp, "REF_001.dxf", profile_id="eng_80") is True
    with mock.patch.object(
        svc2,
        "_compute_company_drawing_rules",
        side_effect=AssertionError("Should NOT recompute on persistent apply disk cache hit!"),
    ):
        r2 = svc2.map_company_drawing_rules(stp, "REF_001.dxf", profile_id="eng_80")
    assert r2["drawing_file"] == "REF_001.dxf"
    assert r2["matched_count"] == 3


def test_80_concurrent_users_analysis_fifo_queue_and_f5_resume_contract(tmp_path):
    """Simulate 80 concurrent engineers submitting 3D analysis jobs simultaneously against worker_limit=4,
    plus verify F5 Refresh Recovery contract (GET /active + 409 carrying matching model/part/job_id).
    """
    from drawing_v3_aag.engine.personalization_store import V3PersonalizationStore
    from web_app.backend import v3_aag_api

    class _CountingLimiter:
        def __init__(self, cap: int = 4):
            self._sem = threading.Semaphore(cap)
            self._lock = threading.Lock()
            self.active = 0
            self.max_active = 0

        def acquire(self, _cap_fn, blocking: bool = True):
            self._sem.acquire(blocking=blocking)
            with self._lock:
                self.active += 1
                if self.active > self.max_active:
                    self.max_active = self.active

        def release(self):
            with self._lock:
                self.active -= 1
            self._sem.release()

    stp = tmp_path / "dummy.stp"
    stp.write_text("ISO-10303-21;", encoding="utf-8")
    out_root = tmp_path / "output"
    out_root.mkdir()
    store = V3PersonalizationStore(tmp_path / "personal.db")
    limiter = _CountingLimiter(cap=4)

    hold_f5 = threading.Event()
    f5_started = threading.Event()

    class _FakeSvc:
        def __init__(self):
            self.store = store

        def is_analysis_cached(self, *_args, **_kwargs):
            return False

        def load_and_analyse(self, _stp_path, *, profile_id="default_engineer", **_kwargs):
            if profile_id == "eng_f5":
                f5_started.set()
                hold_f5.wait(timeout=5.0)
            else:
                time.sleep(0.025)
            return {
                "classification": {"part_family": "PLATE_HOUSING_BRACKET", "is_rotationally_symmetric": False},
                "intents": [],
                "similar_drawings": [],
                "aag_summary": {"size": [60.0, 40.0, 12.0]},
            }

    bridge = v3_aag_api.V3RuntimeBridge(
        output_root=out_root,
        models_root=tmp_path,
        analysis_slots=limiter,
        annotation_slots=_CountingLimiter(cap=4),
        analysis_capacity_fn=lambda: 4,
        annotation_capacity_fn=lambda: 4,
        reject_heavy_fn=lambda: None,
        assert_model_access_fn=lambda _u, _m: None,
        resolve_step_fn=lambda _m, _p: stp,
    )

    with mock.patch.object(v3_aag_api, "_bridge", bridge), mock.patch.object(
        v3_aag_api, "get_v3_service", return_value=_FakeSvc()
    ):
        v3_aag_api._v3_analysis_jobs.clear()
        v3_aag_api._v3_active_jobs.clear()

        # --- Part A: F5 Refresh Resume Contract for single user ---
        u_f5 = _make_user("eng_f5")
        f5_body = {"model_id": "M_F5", "part_id": "P_F5", "part_name": "Blade_F5"}
        r_f5 = v3_aag_api.submit_v3_analyse_job(f5_body, current_user=u_f5)
        assert r_f5["operation"] == "v3_analyse"
        assert f5_started.wait(timeout=3.0)

        # Simulated F5 refresh: frontend calls GET /api/v3/analysis/jobs/active
        active_resp = asyncio.run(v3_aag_api.get_active_v3_analysis_job(current_user=u_f5))
        assert active_resp["active"] is True
        assert active_resp["job"]["job_id"] == r_f5["job_id"]
        assert active_resp["job"]["model_id"] == "M_F5"
        assert active_resp["job"]["part_id"] == "P_F5"
        assert active_resp["job"]["operation"] == "v3_analyse"

        # Race condition guard: duplicate POST returns 409 WITH exact job payload for seamless re-attach
        with pytest.raises(HTTPException) as exc_409:
            v3_aag_api.submit_v3_analyse_job(f5_body, current_user=u_f5)
        assert exc_409.value.status_code == 409
        assert exc_409.value.detail["code"] == "ACTIVE_ANALYSIS_EXISTS"
        assert exc_409.value.detail["job"]["job_id"] == r_f5["job_id"]
        assert exc_409.value.detail["job"]["model_id"] == "M_F5"
        assert exc_409.value.detail["job"]["part_id"] == "P_F5"

        hold_f5.set()
        for _ in range(100):
            st_f5 = asyncio.run(v3_aag_api.get_v3_analysis_job_status(r_f5["job_id"], current_user=u_f5))
            if st_f5["status"] == "completed":
                break
            time.sleep(0.02)
        assert st_f5["status"] == "completed"
        assert st_f5["result"]["model_id"] == "M_F5"
        after_resp = asyncio.run(v3_aag_api.get_active_v3_analysis_job(current_user=u_f5))
        assert after_resp["active"] is False

        # --- Part B: 80 Concurrent Distinct Users FIFO Queue Stress Test ---
        users_80 = [_make_user(f"eng_{i:02d}") for i in range(1, 81)]
        t_sub_start = time.perf_counter()

        def _submit_one(usr):
            return usr, v3_aag_api.submit_v3_analyse_job(
                {"model_id": "M_80", "part_id": "P_80", "part_name": "SharedPart"},
                current_user=usr,
            )

        with ThreadPoolExecutor(max_workers=20) as pool:
            submissions = list(pool.map(_submit_one, users_80))
        sub_elapsed = time.perf_counter() - t_sub_start

        assert len(submissions) == 80
        assert sub_elapsed < 3.0, f"80 non-blocking submits must return immediately, took {sub_elapsed:.2f}s"
        max_qpos = max(int(resp.get("queue_position") or 0) for _, resp in submissions)
        assert max_qpos >= 10, f"Expected substantial FIFO queueing across 80 users, max queue_position={max_qpos}"

        # Poll all 80 jobs to completion
        deadline = time.perf_counter() + 15.0
        completed_ids: set[str] = set()
        while len(completed_ids) < 80 and time.perf_counter() < deadline:
            for usr, resp in submissions:
                jid = resp["job_id"]
                if jid in completed_ids:
                    continue
                st = asyncio.run(v3_aag_api.get_v3_analysis_job_status(jid, current_user=usr))
                assert st["status"] != "error", f"Job {jid} errored: {st.get('error')}"
                if st["status"] == "completed":
                    assert st["result"]["part_id"] == "P_80"
                    completed_ids.add(jid)
            if len(completed_ids) < 80:
                time.sleep(0.05)

        assert len(completed_ids) == 80, f"Only {len(completed_ids)}/80 jobs completed before timeout"
        assert limiter.max_active <= 4, f"Concurrency cap violated! max_active={limiter.max_active} > 4"
        assert limiter.active == 0, f"Slot leak detected! active={limiter.active}"
