"""Production V3 B-Rep AAG Drawing & Personalized Tolerance Engine.

Promoted from experimental_lab/tolerance_extraction_audit/DRAWING_V3_AAG/ (which is now archived).
Legacy auto_2d_drawing/dimension_engine.py and legacy extractors/ remain strictly untouched.
"""

from __future__ import annotations

from pathlib import Path

from .engine.v3_main import V3EngineService
from .historical_v3.schema_store import DEFAULT_V3_HIST_DB, HistoricalToleranceStoreV3

ENGINE_ID = "v3_aag"
ENGINE_VERSION = "5.8.0"
ENGINE_DISPLAY_NAME = "V5.8 AAG 引擎（最新版）"

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PERSONAL_DB = REPO_ROOT / "web_app" / "backend" / "data" / "v3_personal_memory.db"

__all__ = [
    "ENGINE_ID",
    "ENGINE_VERSION",
    "ENGINE_DISPLAY_NAME",
    "DEFAULT_V3_HIST_DB",
    "DEFAULT_PERSONAL_DB",
    "V3EngineService",
    "HistoricalToleranceStoreV3",
]
