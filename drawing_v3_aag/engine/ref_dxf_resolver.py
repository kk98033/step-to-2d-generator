"""Cross-platform reference DXF path resolver for V5 DrawBridge engine.

Historical SQLite databases built on Windows store paths like
``D:\\School\\...\\2FQ6V1060H-R00.dxf``. On Linux / Docker / VM108 deployments,
the same reference DXF files live under directories listed in
``CAD_REFERENCE_DXF_DIRS`` (and ``CAD_TOLERANCE_DXF_DIR`` / ``CAD_NEW_EXAMPLE_DIR``
/ ``CAD_REFERENCE_DIR`` / historical-DB sibling folders).

This module resolves stored ``dxf_path`` values seamlessly on both Windows and
Linux with an env-keyed thread-safe filename cache so production Linux servers
have 100% feature parity with local Windows development.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path, PureWindowsPath
from typing import Any

_CACHE_LOCK = threading.RLock()
_DIR_INDEX_CACHE: dict[tuple[str, ...], dict[str, Path]] = {}


def _split_env_dirs(raw: str) -> list[str]:
    text = str(raw or "").strip()
    if not text:
        return []
    if os.name == "nt":
        # Preserve Windows drive letters like C:\ or D:\; split only on ';'
        parts = text.split(";")
    else:
        # On POSIX accept both ':' and ';' separators
        parts = text.replace(";", ":").split(":")
    return [p.strip() for p in parts if p.strip()]


def _collect_search_roots() -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        try:
            key = str(p)
            if key not in seen and p.is_dir():
                seen.add(key)
                roots.append(p)
        except OSError:
            pass

    for entry in _split_env_dirs(os.environ.get("CAD_REFERENCE_DXF_DIRS", "")):
        _add(Path(entry))
    for env_key in ("CAD_TOLERANCE_DXF_DIR", "CAD_NEW_EXAMPLE_DIR", "CAD_REFERENCE_DIR"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            _add(Path(raw))
    for db_env in ("CAD_V4_HISTORICAL_DB", "CAD_V3_HISTORICAL_DB"):
        raw_db = os.environ.get(db_env, "").strip()
        if raw_db:
            parent = Path(raw_db).parent
            _add(parent / "dxf_reference")
            _add(parent / "new_dxf_converted")
    _add(Path("/data/company-reference"))
    return roots


def _get_or_build_index(roots: list[Path]) -> dict[str, Path]:
    cache_key = tuple(str(r) for r in roots)
    with _CACHE_LOCK:
        cached = _DIR_INDEX_CACHE.get(cache_key)
        if cached is not None:
            return cached
        idx: dict[str, Path] = {}
        for root in roots:
            try:
                for fp in root.rglob("*.dxf"):
                    if fp.is_file():
                        idx.setdefault(fp.name.lower(), fp)
                        idx.setdefault(fp.stem.lower() + ".dxf", fp)
            except OSError:
                continue
        # Keep cache bounded if tests spin up many temporary dirs
        if len(_DIR_INDEX_CACHE) > 32:
            _DIR_INDEX_CACHE.clear()
        _DIR_INDEX_CACHE[cache_key] = idx
        return idx


def clear_reference_dxf_cache() -> None:
    """Clear cached filename indexes (useful after admin KB ingestion or in tests)."""
    with _CACHE_LOCK:
        _DIR_INDEX_CACHE.clear()


def resolve_reference_dxf_path(
    raw_path: Any,
    drawing_file: str | None = None,
) -> Path | None:
    """Resolve a stored reference DXF path across Windows and Linux deployments."""
    raw_s = str(raw_path or "").strip()
    if raw_s:
        direct = Path(raw_s)
        try:
            if direct.is_file():
                return direct
        except OSError:
            pass

    cand_names: list[str] = []
    if raw_s:
        win_name = PureWindowsPath(raw_s).name
        if win_name:
            cand_names.append(win_name)
        posix_name = Path(raw_s).name
        if posix_name and posix_name not in cand_names:
            cand_names.append(posix_name)
    if drawing_file:
        clean_df = PureWindowsPath(str(drawing_file).strip()).name
        if clean_df:
            df_dxf = clean_df if clean_df.lower().endswith(".dxf") else f"{clean_df}.dxf"
            if df_dxf not in cand_names:
                cand_names.append(df_dxf)

    if not cand_names:
        return None

    roots = _collect_search_roots()
    if not roots:
        return None

    # Fast direct lookup at top level of each configured directory
    for root in roots:
        for cname in cand_names:
            cand = root / cname
            try:
                if cand.is_file():
                    return cand
            except OSError:
                continue

    # Case-insensitive & nested directory lookup via cached index
    idx = _get_or_build_index(roots)
    for cname in cand_names:
        hit = idx.get(cname.lower())
        if hit is not None:
            try:
                if hit.is_file():
                    return hit
            except OSError:
                continue
    return None
