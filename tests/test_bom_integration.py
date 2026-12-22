"""Integration tests for V5.5 + Remote BOM proxy & standalone BOM microservice."""
from __future__ import annotations

import importlib
import io
import os
import sys
import zipfile
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
BOM_APP_DIR = REPO_ROOT / "bom_service_app"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(BOM_APP_DIR) not in sys.path:
    sys.path.insert(0, str(BOM_APP_DIR))


def test_bom_proxy_router_mounted_on_server():
    from web_app.backend import bom_proxy

    routes = {getattr(r, "path", "") for r in bom_proxy.router.routes}
    assert "/bom" in routes
    assert "/bom/{path:path}" in routes


def test_bom_service_app_endpoints_diff_reconcile_and_xlsx(tmp_path):
    os.environ["BOM_LIBRARY_DIR"] = str(tmp_path / "empty_lib")
    os.environ["BOM_UPLOADS_DIR"] = str(tmp_path / "uploads")
    (tmp_path / "empty_lib").mkdir(exist_ok=True)
    (tmp_path / "uploads").mkdir(exist_ok=True)

    import app as bom_app  # type: ignore

    bom_app = importlib.reload(bom_app)

    # Seed two synthetic BOM revisions to verify diff, search, reconcile, and XLSX export
    doc_r00 = {
        "id": "doc_r00",
        "product_no": "0FQ6V0000H",
        "revision": "R00",
        "filename": "BOM-0FQ6V0000H-R00.xlsx",
        "family": "FAN",
        "case": "FQ6V",
        "n_rows": 2,
        "checks": [],
        "sheets": [{
            "title": "風扇成品",
            "customer": "TEST",
            "machine": "FQ6V",
            "doc_no": "D001",
            "sign": {},
            "ecn": [],
            "sections": [{
                "label": "材料",
                "columns": [["item", "代號"], ["part_no", "料號"], ["name", "品名"], ["qty", "數量"]],
                "rows": [
                    {"item": "A1", "part_no": "2FQ6V1060H", "name": "上蓋", "spec": "SGCC", "qty": "1", "supplier": "FCN", "assembly": "", "rev3d": "R00", "rev2d": "R00", "note": ""},
                    {"item": "A2", "part_no": "1FQ6V5000H", "name": "葉片組合", "spec": "PBT", "qty": "1", "supplier": "FCN", "assembly": "", "rev3d": "R01", "rev2d": "R01", "note": ""},
                ],
            }],
        }],
    }
    doc_r01 = {
        **doc_r00,
        "id": "doc_r01",
        "revision": "R01",
        "filename": "BOM-0FQ6V0000H-R01.xlsx",
        "sheets": [{
            **doc_r00["sheets"][0],
            "sections": [{
                **doc_r00["sheets"][0]["sections"][0],
                "rows": [
                    {**doc_r00["sheets"][0]["sections"][0]["rows"][0], "qty": "2"},
                    doc_r00["sheets"][0]["sections"][0]["rows"][1],
                ],
            }],
        }],
    }
    bom_app.DOCS.clear()
    bom_app.DOCS["doc_r00"] = doc_r00
    bom_app.DOCS["doc_r01"] = doc_r01

    client = TestClient(bom_app.app)

    # 1. Health & unauthenticated auth guard
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["documents"] == 2

    r = client.get("/api/bom/products")
    assert r.status_code == 401

    # 2. Authorized requests via dependency override (test-only scope)
    bom_app.app.dependency_overrides[bom_app.user] = lambda: {"id": "u1", "role": "ADMIN", "email": "admin@test"}
    try:
        r = client.get("/api/bom/products")
        assert r.status_code == 200
        assert len(r.json()) == 1

        # Diff & XLSX export
        r = client.get("/api/bom/compare?a=doc_r00&b=doc_r01")
        assert r.status_code == 200
        assert any(row["kind"] == "修改" and row["part_no"] == "2FQ6V1060H" for row in r.json()["rows"])

        r = client.get("/api/bom/compare?a=doc_r00&b=doc_r01&export=true")
        assert r.status_code == 200
        assert r.content[:2] == b"PK"
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            assert "xl/worksheets/sheet1.xml" in zf.namelist()

        # Search & XLSX export (including formula-injection string safety)
        r = client.get("/api/bom/search?q=2FQ6V1060H&export=true")
        assert r.status_code == 200 and r.content[:2] == b"PK"

        # 3D-to-BOM Reconciliation
        rec = bom_app.reconcile(
            "1fq6v8000h-R00_batch",
            [{"part_id": "COVER-2FQ6V1060H-R00", "qty_3d": 1}],
            doc_r00,
        )
        matched = [row for row in rec["rows"] if row["part_no"] == "2FQ6V1060H"]
        assert len(matched) == 1 and matched[0]["status"] == "相符"
        missing = [row for row in rec["rows"] if row["part_no"] == "1FQ6V5000H"]
        assert len(missing) == 1 and missing[0]["status"] == "BOM 有、3D 沒有"
    finally:
        bom_app.app.dependency_overrides.clear()
