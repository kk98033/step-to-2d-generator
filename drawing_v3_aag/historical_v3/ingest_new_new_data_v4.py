"""V4 End-to-End Pipeline: Unpack Raw CAD Archives, Build Pairing Manifest, Freeze Blind Hold-Out Split,
Ingest Non-Blind DWGs + Structured BOMs + Full Notes into Isolated V4 Sandbox DB, and Export
Sanitized Empirical Notes Corpus Statistics.

STRICT INVARIANTS:
- NEVER modifies files in the configured read-only source archive directory (`--source-dir`).
- NEVER modifies production main DB `web_app/backend/data/v3_historical_tolerances.db`.
- Freezes `blind_holdout_split.json` strictly BEFORE any V4 DB import and verifies zero leakage
  (including runtime-supplied protected blind parts via `--protected-parts-file` / `V4_PROTECTED_BLIND_PARTS`).
- Zero runtime imports from `experimental_lab`.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import zipfile
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .admin_ingest_service import _apply_filename_domain_guard, _make_case_id, detect_oda_converter
from .bom_store import (
    BomAndNotesStoreV4,
    extract_dxf_notes_items,
    extract_part_no_and_rev,
    extract_product_code,
    normalize_revision,
)
from .dxf_parser_v3 import DxfParserV3
from .geometry_2d_infer_v3 import Geometry2DInferV3
from .schema_store import HistoricalToleranceStoreV3


# =============================================================================
# Constants & Defaults (Repo-Relative / Env-Var Configurable; Zero Hardcoded Local Paths)
# =============================================================================

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _env_or_path(env_key: str, fallback: Path) -> Path:
    val = os.environ.get(env_key, "").strip()
    return Path(val).expanduser() if val else fallback


DEFAULT_SOURCE_DIR = _env_or_path("V4_SOURCE_DIR", _REPO_ROOT.parent / "raw_data_inbox")
DEFAULT_STAGING_DIR = _env_or_path("V4_STAGING_DIR", _REPO_ROOT.parent / "raw_data_extracted")
DEFAULT_MAIN_V3_DB = _env_or_path(
    "V4_MAIN_DB",
    _REPO_ROOT / "web_app" / "backend" / "data" / "v3_historical_tolerances.db",
)
DEFAULT_V4_SANDBOX_DIR = _env_or_path(
    "V4_SANDBOX_DIR",
    _REPO_ROOT / "web_app" / "backend" / "data" / "exp_v4_sandbox",
)
DEFAULT_V4_DB = DEFAULT_V4_SANDBOX_DIR / "v4_historical_tolerances.db"
DEFAULT_NOTES_STATS_JSON = DEFAULT_V4_SANDBOX_DIR / "notes_corpus_stats.json"


def load_protected_blind_parts(
    protected_parts_file: Optional[str | Path] = None,
    extra_parts: Optional[Iterable[str]] = None,
) -> Set[str]:
    """Load protected legacy blind part numbers from `--protected-parts-file`,
    `V4_PROTECTED_BLIND_PARTS` env var, and optional caller-provided iterable.
    """
    out: Set[str] = set()
    env_raw = os.environ.get("V4_PROTECTED_BLIND_PARTS", "").strip()
    if env_raw:
        for tok in re.split(r"[,;\s]+", env_raw):
            if tok.strip():
                out.add(tok.strip().upper())

    if protected_parts_file:
        p = Path(protected_parts_file).expanduser()
        if p.is_file():
            raw = p.read_text(encoding="utf-8").strip()
            if raw.startswith("[") or raw.startswith("{"):
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    for item in parsed:
                        if str(item).strip():
                            out.add(str(item).strip().upper())
                elif isinstance(parsed, dict):
                    for key in ("parts", "part_nos", "protected_parts"):
                        for item in parsed.get(key) or []:
                            if str(item).strip():
                                out.add(str(item).strip().upper())
            else:
                for ln in raw.splitlines():
                    ln = ln.split("#", 1)[0].strip()
                    if ln:
                        out.add(ln.upper())

    if extra_parts:
        for item in extra_parts:
            if str(item).strip():
                out.add(str(item).strip().upper())

    return out

STEP_EXTS = {".stp", ".step"}
ARCHIVE_EXTS = {".zip", ".rar", ".7z"}
BOM_EXCEL_EXTS = {".xls", ".xlsx"}

# V4 domain enrichment tokens for Liquid Cooling / Coldplate / Manifold / Thermal Module parts
_V4_LIQUID_COLDPLATE_TOKENS = (
    "水冷板", "冷板", "coldplate", "cold plate", "liquid", "液冷", "水冷",
    "歧管", "分流", "manifold", "快接頭", "接頭", "fitting", "barb", "nozzle",
    "流道", "微流道", "skived", "蓋板", "底板", "腔體", "水嘴", "接管",
    "均溫板", "均熱板", "vapor chamber", "vc", "導熱管", "熱管", "heatpipe",
    "銅底", "鋁底", "導熱塊", "導熱板", "copper block", "baseplate", "spreader",
)

_WINDOWS_ILLEGAL_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(524288), b""):
            h.update(chunk)
    return h.hexdigest()


def _assert_safe_paths(
    *,
    source_dir: Path,
    staging_dir: Path,
    main_db: Path,
    v4_db: Path,
) -> None:
    """Hard guardrail preventing accidental mutation of source archive folder or production main DB."""
    src_r = source_dir.resolve()
    stg_r = staging_dir.resolve()
    main_r = main_db.resolve()
    v4_r = v4_db.resolve()

    if stg_r == src_r or src_r in stg_r.parents:
        raise RuntimeError(f"SAFETY ABORT: staging_dir {stg_r} must not be inside source_dir {src_r}")
    if v4_r == main_r:
        raise RuntimeError(f"SAFETY ABORT: v4_db {v4_r} must NEVER point to main DB {main_r}")
    if v4_r.name.lower() == "v3_historical_tolerances.db" and "exp_v4_sandbox" not in str(v4_r).lower():
        raise RuntimeError(f"SAFETY ABORT: refusing to write to non-sandbox DB {v4_r}")


# =============================================================================
# CP950 / GBK / UTF-8 Zip Filename Mojibake Repair & Windows Safe Pathing
# =============================================================================

def _score_decoded_text(s: str, *, prefer_trad: bool = True) -> float:
    """Heuristic linguistic plausibility score for CJK + ASCII CAD filenames."""
    if not s:
        return -1e9
    score = 0.0
    cjk_common = 0
    bad_chars = 0
    for ch in s:
        o = ord(ch)
        if 0x20 <= o <= 0x7E:
            score += 0.5
        elif 0x4E00 <= o <= 0x9FFF:
            cjk_common += 1
            score += 3.0
        elif 0x3400 <= o <= 0x4DBF or 0xFF00 <= o <= 0xFFEF or 0x3000 <= o <= 0x303F:
            score += 1.5
        elif o == 0xFFFD or o < 0x20:
            bad_chars += 1
            score -= 20.0
        elif 0x2500 <= o <= 0x259F or 0x0080 <= o <= 0x00FF:
            # Box-drawing & Latin-1 supplement are telltale CP437 mojibake artifacts
            bad_chars += 1
            score -= 6.0
        elif 0xE000 <= o <= 0xF8FF:
            # Private Use Area
            bad_chars += 1
            score -= 10.0
        else:
            score -= 1.0
    # Slight preference for Traditional Chinese (CP950) common mechanical CAD terms
    if prefer_trad and any(tok in s for tok in ("圖", "檔", "組", "風", "扇", "熱", "蓋", "殼", "葉", "軸", "冷", "模", "資", "補", "件", "版")):
        score += 4.0
    if cjk_common == 0 and bad_chars > 0:
        score -= 10.0
    return score


def _has_cp437_mojibake_signature(s: str) -> bool:
    """Detect strings that contain CP437 high-byte mojibake (box drawing, accented Latin, Greek)
    without legitimate CJK characters.
    """
    has_cjk = any(0x4E00 <= ord(ch) <= 0x9FFF for ch in s)
    if has_cjk:
        return False
    high_cp437 = sum(
        1 for ch in s
        if (0x0080 <= ord(ch) <= 0x024F) or (0x2500 <= ord(ch) <= 0x259F) or (0x0370 <= ord(ch) <= 0x03FF)
    )
    return high_cp437 >= 2


def repair_zip_filename(raw_name: str, flag_bits: int = 0) -> Tuple[str, str]:
    """Repair CP950/GBK/UTF-8 mojibake in zip member filenames.

    Handles:
    1. Standard non-UTF8 zip entries (`flag_bits & 0x800 == 0`) that Python's `zipfile` decoded as CP437.
    2. Re-encoded UTF-8-flagged entries whose bytes were originally CP437-garbled CP950/GBK.
    3. Pure ASCII and valid UTF-8 entries left untouched.
    """
    if not raw_name:
        return ("", "EMPTY")
    if all(ord(ch) < 128 for ch in raw_name):
        return (raw_name, "ASCII")

    is_utf8_flag = bool(flag_bits & 0x800)

    def _try_decode_bytes(raw_bytes: bytes, prefix: str) -> Optional[Tuple[str, str]]:
        # 1. Strict UTF-8 first
        try:
            u = raw_bytes.decode("utf-8")
            if _score_decoded_text(u) > 0 and not _has_cp437_mojibake_signature(u):
                return (u, f"{prefix}_UTF8")
        except UnicodeDecodeError:
            pass

        # 2. Compare CP950 (Taiwan Big5) vs GBK (Mainland)
        candidates: List[Tuple[float, str, str]] = []
        for enc, tag, pref in (("cp950", f"{prefix}_CP950", True), ("gbk", f"{prefix}_GBK", False)):
            try:
                dec = raw_bytes.decode(enc)
                sc = _score_decoded_text(dec, prefer_trad=pref)
                # Slight tiebreaker for CP950 on Traditional Chinese CAD archives
                if enc == "cp950":
                    sc += 0.25
                candidates.append((sc, dec, tag))
            except UnicodeDecodeError:
                continue

        if candidates:
            candidates.sort(key=lambda x: x[0], reverse=True)
            best_sc, best_dec, best_tag = candidates[0]
            if best_sc > _score_decoded_text(raw_name):
                return (best_dec, best_tag)
        return None

    if not is_utf8_flag:
        try:
            raw_bytes = raw_name.encode("cp437")
            repaired = _try_decode_bytes(raw_bytes, "REPAIRED")
            if repaired:
                return repaired
        except UnicodeEncodeError:
            pass
        return (raw_name, "FALLBACK_NON_UTF8")

    # UTF-8 flag is set: check if someone double-encoded CP437 mojibake into UTF-8
    if _has_cp437_mojibake_signature(raw_name):
        for interim_enc in ("cp437", "latin1"):
            try:
                raw_bytes = raw_name.encode(interim_enc)
                repaired = _try_decode_bytes(raw_bytes, "REPAIRED_MOJIBAKE")
                if repaired:
                    return repaired
            except UnicodeEncodeError:
                continue

    return (raw_name, "UTF8_FLAG")


def sanitize_relative_path(rel_path: str) -> List[str]:
    """Normalize a zip/archive member relative path into Windows-safe path components (preventing zip-slip)."""
    norm = rel_path.replace("\\", "/")
    parts: List[str] = []
    for seg in norm.split("/"):
        s = seg.strip()
        if not s or s == "." or s == "..":
            continue
        # Remove drive letter prefix if any
        if len(s) >= 2 and s[1] == ":" and s[0].isalpha():
            s = s[2:]
        s = _WINDOWS_ILLEGAL_CHARS.sub("_", s)
        # Windows forbids trailing dots/spaces in folder or filenames
        s = s.rstrip(". ")
        if not s:
            s = "_"
        # Windows reserved device names
        if s.upper().split(".")[0] in {"CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "LPT1", "LPT2"}:
            s = f"_{s}"
        parts.append(s)
    return parts


def build_safe_extract_path(root_dir: Path, rel_parts: Sequence[str], *, max_full_len: int = 235) -> Path:
    """Build a Windows-safe extraction destination under `root_dir`, deterministically compacting
    overly long intermediate paths while preserving filename & extension whenever possible.
    """
    parts = list(rel_parts)
    if not parts:
        return root_dir / "_unnamed"

    candidate = root_dir.joinpath(*parts)
    if len(str(candidate)) <= max_full_len:
        return candidate

    # Compact intermediate directories while keeping leaf filename intact
    leaf = parts[-1]
    parent_key = "/".join(parts[:-1])
    short_parent = hashlib.sha1(parent_key.encode("utf-8", errors="ignore")).hexdigest()[:12]
    # Keep top 1-2 folder names truncated + short hash
    head_parts = [p[:24] for p in parts[:2]] if len(parts) > 2 else [p[:24] for p in parts[:-1]]
    compact_parent = root_dir.joinpath(*head_parts, f"_p_{short_parent}") if head_parts else root_dir / f"_p_{short_parent}"

    # Also truncate leaf stem if leaf alone is huge
    p_leaf = Path(leaf)
    stem, ext = p_leaf.stem, p_leaf.suffix
    avail = max(16, max_full_len - len(str(compact_parent)) - len(ext) - 12)
    if len(stem) > avail:
        leaf_hash = hashlib.sha1(leaf.encode("utf-8", errors="ignore")).hexdigest()[:8]
        leaf = f"{stem[:avail]}_{leaf_hash}{ext}"

    return compact_parent / leaf


def _detect_archive_tools() -> Dict[str, Any]:
    """Detect available extraction utilities on the local workstation."""
    tools: Dict[str, Any] = {
        "zipfile": True,
        "tar": shutil.which("tar") or "",
        "7z": shutil.which("7z") or shutil.which("7za") or "",
        "unrar": shutil.which("unrar") or shutil.which("rar") or "",
        "py7zr": False,
        "rarfile": False,
    }
    if os.name == "nt":
        if not tools["7z"]:
            for cand in (Path(r"C:\Program Files\7-Zip\7z.exe"), Path(r"C:\Program Files (x86)\7-Zip\7z.exe")):
                if cand.is_file():
                    tools["7z"] = str(cand)
                    break
        if not tools["unrar"]:
            for cand in (
                Path(r"C:\Program Files\WinRAR\UnRAR.exe"),
                Path(r"C:\Program Files (x86)\WinRAR\UnRAR.exe"),
                Path(r"C:\Program Files\WinRAR\Rar.exe"),
            ):
                if cand.is_file():
                    tools["unrar"] = str(cand)
                    break
    for mod in ("py7zr", "rarfile"):
        try:
            __import__(mod)
            tools[mod] = True
        except Exception:
            pass
    return tools


# =============================================================================
# Step A: Stream-Unpack 5 Split Zips + All 236 Primary Nested Archives
# =============================================================================

def _stream_extract_zip(
    zip_path: Path,
    dest_root: Path,
    *,
    skip_existing: bool = True,
) -> Dict[str, Any]:
    """Stream-extract a zip archive with CP950/GBK/UTF-8 filename repair and safe pathing."""
    extracted = 0
    skipped = 0
    repaired_names = 0
    repair_modes: Counter[str] = Counter()
    errors: List[str] = []
    out_files: List[Path] = []

    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            repaired_rel, mode = repair_zip_filename(info.filename, info.flag_bits)
            repair_modes[mode] += 1
            if mode.startswith("REPAIRED"):
                repaired_names += 1

            parts = sanitize_relative_path(repaired_rel)
            if not parts:
                continue
            dst = build_safe_extract_path(dest_root, parts)
            try:
                if skip_existing and dst.is_file() and dst.stat().st_size == info.file_size:
                    skipped += 1
                    out_files.append(dst)
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src_fh, dst.open("wb") as dst_fh:
                    shutil.copyfileobj(src_fh, dst_fh, length=1024 * 1024)
                extracted += 1
                out_files.append(dst)
            except Exception as exc:
                errors.append(f"{repaired_rel}: {type(exc).__name__}: {exc}")

    return {
        "extracted": extracted,
        "skipped": skipped,
        "repaired_names": repaired_names,
        "repair_modes": dict(repair_modes),
        "errors": errors,
        "files": out_files,
    }


def _repair_extracted_tree_mojibake(root: Path) -> int:
    """Rename any CP437-mojibake filenames produced by external unpackers (e.g. bsdtar on legacy RAR/7z)."""
    repaired = 0
    # Bottom-up so renaming files happens before renaming parent folders
    all_paths = sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True)
    for p in all_paths:
        if not p.exists():
            continue
        name = p.name
        if not _has_cp437_mojibake_signature(name):
            continue
        new_name, mode = repair_zip_filename(name, flag_bits=0x800)
        if mode.startswith("REPAIRED") and new_name != name:
            safe_parts = sanitize_relative_path(new_name)
            if safe_parts:
                target = p.parent / safe_parts[-1]
                if not target.exists():
                    try:
                        p.rename(target)
                        repaired += 1
                    except OSError:
                        pass
    return repaired


def _extract_single_nested_archive(
    archive_path: Path,
    out_dir: Path,
    tools: Dict[str, Any],
    *,
    skip_existing: bool = True,
) -> Dict[str, Any]:
    """Extract a single nested `.zip`, `.rar`, or `.7z` archive into `out_dir`."""
    ext = archive_path.suffix.lower()
    marker = out_dir / ".extracted_ok.json"
    if skip_existing and marker.is_file():
        try:
            prev = json.loads(marker.read_text(encoding="utf-8"))
            if prev.get("source_size") == archive_path.stat().st_size:
                return {**prev, "resumed": True}
        except Exception:
            pass

    out_dir.mkdir(parents=True, exist_ok=True)
    tool_used = ""
    status = "FAILED"
    error = ""
    repaired_names = 0

    if ext == ".zip":
        try:
            res = _stream_extract_zip(archive_path, out_dir, skip_existing=skip_existing)
            tool_used = "python_zipfile"
            repaired_names = int(res["repaired_names"])
            if res["errors"]:
                # Try bsdtar fallback if python zipfile failed (e.g. Deflate64 / LZMA compression inside zip)
                if tools.get("tar"):
                    r = subprocess.run(
                        [tools["tar"], "-xf", str(archive_path), "-C", str(out_dir)],
                        capture_output=True,
                        text=True,
                        timeout=300,
                    )
                    if r.returncode == 0:
                        tool_used = "python_zipfile+bsdtar"
                        status = "OK"
                        repaired_names += _repair_extracted_tree_mojibake(out_dir)
                    else:
                        status = "PARTIAL" if (res["extracted"] + res["skipped"]) > 0 else "FAILED"
                        error = "; ".join(res["errors"][:3]) + f" | tar: {r.stderr[:200]}"
                else:
                    status = "PARTIAL" if (res["extracted"] + res["skipped"]) > 0 else "FAILED"
                    error = "; ".join(res["errors"][:3])
            else:
                status = "OK"
        except Exception as exc:
            # Fallback to bsdtar for exotic zip compression methods (e.g. Deflate64 / PPMd / LZMA)
            if tools.get("tar"):
                r = subprocess.run(
                    [tools["tar"], "-xf", str(archive_path), "-C", str(out_dir)],
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                if r.returncode == 0:
                    tool_used = "bsdtar_fallback"
                    status = "OK"
                    repaired_names += _repair_extracted_tree_mojibake(out_dir)
                else:
                    error = f"zipfile={exc}; tar={r.stderr[:240]}"
            else:
                error = f"{type(exc).__name__}: {exc}"
    elif ext in (".rar", ".7z"):
        # Stage to ASCII temp copy if path is long or non-ASCII (avoids Windows C-runtime locale issues)
        with tempfile.TemporaryDirectory(prefix="v4_arc_") as tmp_s:
            tmp_dir = Path(tmp_s)
            staged_arc = tmp_dir / f"archive{ext}"
            staged_out = tmp_dir / "out"
            staged_out.mkdir()
            shutil.copy2(archive_path, staged_arc)

            extracted_ok = False
            errs: List[str] = []

            if tools.get("tar"):
                r = subprocess.run(
                    [tools["tar"], "-xf", str(staged_arc), "-C", str(staged_out)],
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                if r.returncode == 0 and any(p.is_file() for p in staged_out.rglob("*")):
                    tool_used = "bsdtar"
                    extracted_ok = True
                else:
                    errs.append(f"bsdtar(rc={r.returncode}): {(r.stderr or r.stdout)[:200]}")

            if not extracted_ok and tools.get("7z"):
                r = subprocess.run(
                    [tools["7z"], "x", "-y", f"-o{staged_out}", str(staged_arc)],
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                if r.returncode == 0 and any(p.is_file() for p in staged_out.rglob("*")):
                    tool_used = "7z"
                    extracted_ok = True
                else:
                    errs.append(f"7z(rc={r.returncode}): {(r.stderr or r.stdout)[:200]}")

            if not extracted_ok and ext == ".rar" and tools.get("unrar"):
                r = subprocess.run(
                    [tools["unrar"], "x", "-y", str(staged_arc), str(staged_out) + os.sep],
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                if r.returncode == 0 and any(p.is_file() for p in staged_out.rglob("*")):
                    tool_used = "unrar"
                    extracted_ok = True
                else:
                    errs.append(f"unrar(rc={r.returncode}): {(r.stderr or r.stdout)[:200]}")

            if extracted_ok:
                repaired_names += _repair_extracted_tree_mojibake(staged_out)
                # Copy into final safe destination
                for fp in staged_out.rglob("*"):
                    if not fp.is_file():
                        continue
                    rel_parts = sanitize_relative_path(str(fp.relative_to(staged_out)))
                    dst = build_safe_extract_path(out_dir, rel_parts)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(fp, dst)
                status = "OK"
            else:
                status = "FAILED"
                error = " | ".join(errs) if errs else "NO_EXTRACTOR_AVAILABLE"

    files_now = [p for p in out_dir.rglob("*") if p.is_file() and p.name != ".extracted_ok.json"]
    steps_now = [p for p in files_now if p.suffix.lower() in STEP_EXTS]
    dwgs_now = [p for p in files_now if p.suffix.lower() == ".dwg"]
    inner_arcs = [p for p in files_now if p.suffix.lower() in ARCHIVE_EXTS]

    rec = {
        "archive_path": str(archive_path),
        "archive_ext": ext,
        "source_size": archive_path.stat().st_size,
        "out_dir": str(out_dir),
        "tool_used": tool_used,
        "status": status,
        "repaired_names": repaired_names,
        "files_extracted": len(files_now),
        "steps_extracted": len(steps_now),
        "dwgs_extracted": len(dwgs_now),
        "inner_archives_found": len(inner_arcs),
        "error": error,
        "resumed": False,
    }
    if status == "OK":
        marker.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    return rec


def _inspect_legacy_zip(zip_path: Path) -> Dict[str, Any]:
    """Read zip central directory of a legacy batch archive without blindly merging into primary raw tree."""
    ext_counts: Counter[str] = Counter()
    total_files = 0
    total_bytes = 0
    non_utf8 = 0
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                total_files += 1
                total_bytes += info.file_size
                if not (info.flag_bits & 0x800):
                    non_utf8 += 1
                ext = Path(info.filename).suffix.lower()
                ext_counts[ext] += 1
        return {
            "archive_path": str(zip_path),
            "archive_name": zip_path.name,
            "archive_role": "LEGACY_BATCH_ARCHIVE",
            "compressed_bytes": zip_path.stat().st_size,
            "uncompressed_bytes": total_bytes,
            "total_files": total_files,
            "non_utf8_flag_entries": non_utf8,
            "extensions": dict(ext_counts.most_common(20)),
            "status": "INVENTORIED_SEPARATE",
        }
    except Exception as exc:
        return {
            "archive_path": str(zip_path),
            "archive_name": zip_path.name,
            "archive_role": "LEGACY_BATCH_ARCHIVE",
            "status": "INSPECT_FAILED",
            "error": f"{type(exc).__name__}: {exc}",
        }


def run_stage_unpack(
    source_dir: Path = DEFAULT_SOURCE_DIR,
    staging_dir: Path = DEFAULT_STAGING_DIR,
    *,
    skip_existing: bool = True,
) -> Dict[str, Any]:
    """Stage 1: Stream-extract all split zips + ALL primary nested archives (`.zip`/`.rar`/`.7z`)
    while separating and inventorying legacy batch archives (`舊批次` / `legacy_batch`).
    """
    t0 = time.time()
    raw_dir = staging_dir / "raw"
    nested_dir = staging_dir / "nested_extracted"
    raw_dir.mkdir(parents=True, exist_ok=True)
    nested_dir.mkdir(parents=True, exist_ok=True)

    tools = _detect_archive_tools()
    split_zips = sorted(source_dir.glob("*.zip"))
    if not split_zips:
        raise FileNotFoundError(f"No .zip files found under {source_dir}")

    split_reports: List[Dict[str, Any]] = []
    for zp in split_zips:
        print(f"[Stage 1] Stream-extracting {zp.name} ...", flush=True)
        r = _stream_extract_zip(zp, raw_dir, skip_existing=skip_existing)
        split_reports.append(
            {
                "zip_name": zp.name,
                "extracted": r["extracted"],
                "skipped": r["skipped"],
                "repaired_names": r["repaired_names"],
                "repair_modes": r["repair_modes"],
                "error_count": len(r["errors"]),
                "errors": r["errors"][:10],
            }
        )

    # Discover all nested archives inside `raw/`
    all_raw_archives = sorted(
        p for p in raw_dir.rglob("*")
        if p.is_file() and p.suffix.lower() in ARCHIVE_EXTS
    )

    legacy_archives: List[Path] = []
    primary_archives: List[Path] = []
    for ap in all_raw_archives:
        rel_str = str(ap.relative_to(raw_dir))
        if "舊批次" in rel_str or "legacy_batch" in rel_str.lower():
            legacy_archives.append(ap)
        else:
            primary_archives.append(ap)

    print(
        f"[Stage 1] Found {len(all_raw_archives)} nested archives: "
        f"{len(primary_archives)} primary + {len(legacy_archives)} legacy batch archives.",
        flush=True,
    )

    legacy_reports = [_inspect_legacy_zip(ap) for ap in legacy_archives]

    # Extract all primary nested archives (+ recursive inner archives up to depth 3)
    primary_reports: List[Dict[str, Any]] = []
    recursive_reports: List[Dict[str, Any]] = []
    processed_inner: Set[str] = set()

    for idx, ap in enumerate(primary_archives, start=1):
        rel = ap.relative_to(raw_dir)
        slug_hash = hashlib.sha1(str(rel).encode("utf-8", errors="ignore")).hexdigest()[:10]
        stem_safe = re.sub(r"[^A-Za-z0-9_\u4e00-\u9fff-]+", "_", ap.stem)[:36]
        out_dir = nested_dir / f"{idx:03d}_{stem_safe}_{slug_hash}"
        rec = _extract_single_nested_archive(ap, out_dir, tools, skip_existing=skip_existing)
        rec["archive_rel"] = str(rel)
        rec["archive_role"] = "PRIMARY_MODEL_ARCHIVE"
        primary_reports.append(rec)

        if idx % 25 == 0 or idx == len(primary_archives):
            ok_so_far = sum(1 for x in primary_reports if x["status"] == "OK")
            steps_so_far = sum(int(x["steps_extracted"]) for x in primary_reports)
            print(
                f"  [Nested {idx}/{len(primary_archives)}] OK={ok_so_far}, steps_recovered={steps_so_far}",
                flush=True,
            )

        # Recursively unpack inner archives (up to depth 3)
        queue_inner = [
            (p, 1) for p in out_dir.rglob("*")
            if p.is_file() and p.suffix.lower() in ARCHIVE_EXTS
        ]
        while queue_inner:
            inner_p, depth = queue_inner.pop(0)
            key = str(inner_p.resolve())
            if key in processed_inner or depth > 3:
                continue
            processed_inner.add(key)
            in_hash = hashlib.sha1(key.encode("utf-8", errors="ignore")).hexdigest()[:8]
            in_out = inner_p.parent / f"_unpacked_{in_hash}"
            irec = _extract_single_nested_archive(inner_p, in_out, tools, skip_existing=skip_existing)
            irec["parent_archive_rel"] = str(rel)
            irec["archive_role"] = f"RECURSIVE_DEPTH_{depth}"
            recursive_reports.append(irec)
            for nxt in in_out.rglob("*"):
                if nxt.is_file() and nxt.suffix.lower() in ARCHIVE_EXTS:
                    queue_inner.append((nxt, depth + 1))

    # Count standalone STEPs and DWGs under 01_原始資料
    raw_01_files = [
        p for p in raw_dir.rglob("*")
        if p.is_file() and "01_原始資料" in str(p.relative_to(raw_dir))
    ]
    standalone_steps = [p for p in raw_01_files if p.suffix.lower() in STEP_EXTS]
    standalone_dwgs = [p for p in raw_01_files if p.suffix.lower() == ".dwg"]
    nested_steps = [
        p for p in nested_dir.rglob("*")
        if p.is_file() and p.suffix.lower() in STEP_EXTS
    ]
    nested_dwgs = [
        p for p in nested_dir.rglob("*")
        if p.is_file() and p.suffix.lower() == ".dwg"
    ]

    failed_primary = [r for r in primary_reports if r["status"] != "OK"]
    failed_recursive = [r for r in recursive_reports if r["status"] != "OK"]

    report = {
        "schema_version": "v4.unpack_report.1.0",
        "generated_at": _utc_iso(),
        "elapsed_sec": round(time.time() - t0, 2),
        "tools_detected": tools,
        "split_zips": split_reports,
        "counts": {
            "split_zips_total": len(split_zips),
            "nested_archives_total": len(all_raw_archives),
            "primary_nested_archives_total": len(primary_archives),
            "primary_nested_archives_ok": len(primary_archives) - len(failed_primary),
            "primary_nested_archives_failed": len(failed_primary),
            "recursive_inner_archives_total": len(recursive_reports),
            "recursive_inner_archives_ok": len(recursive_reports) - len(failed_recursive),
            "recursive_inner_archives_failed": len(failed_recursive),
            "legacy_batch_archives_separated": len(legacy_archives),
            "standalone_steps_in_01_raw": len(standalone_steps),
            "nested_steps_recovered": len(nested_steps),
            "total_steps_recovered": len(standalone_steps) + len(nested_steps),
            "standalone_dwgs_in_01_raw": len(standalone_dwgs),
            "nested_dwgs_recovered": len(nested_dwgs),
        },
        "legacy_batch_archives": legacy_reports,
        "primary_nested_archives": primary_reports,
        "recursive_inner_archives": recursive_reports,
        "failed_archives": failed_primary + failed_recursive,
    }
    out_path = staging_dir / "unpack_report.json"
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[Stage 1] Unpack report written -> {out_path}", flush=True)
    return report


# =============================================================================
# Step B: Complete 3D / 2D / BOM Pairing Manifest
# =============================================================================

def _classify_asset_category(
    rel_path: str,
    *,
    product_code: str = "",
    bom_family: str = "",
) -> str:
    """Assign each asset to one mutually exclusive domain category (zero double-counting)."""
    s = rel_path.replace("\\", "/")
    fam = (bom_family or "").strip().upper()

    if "液水冷" in s or "液冷" in s or "liquid" in s.lower() or fam == "LIQUID":
        return "LIQUID_COOLING"
    if "NON NB" in s.upper() or "NON_NB" in s.upper() or fam == "NONNB":
        return "NON_NB_MODULE"
    if "NB模組" in s or "NB_MODULE" in s.upper() or fam == "NB":
        return "NB_MODULE"
    if "/FAN/" in s.upper() or "\\FAN\\" in rel_path.upper() or fam == "FAN":
        return "FAN"
    if product_code:
        pc = product_code.upper()
        if re.match(r"^[CI]\d{5}$", pc):
            return "LIQUID_COOLING"
        if re.match(r"^[TR]\d{5}$", pc):
            return "NON_NB_MODULE"
        if re.match(r"^M\d{5}$", pc):
            return "NB_MODULE"
    if "Maildir" in s or fam == "MODULE":
        # Distinguish FAN vs Thermal Module inside mail archive by folder hints
        if any(tok in s for tok in ("風扇", "軸流扇", "單出風", "雙出風", "底座組合", "上蓋組合", "FAN")):
            return "FAN"
        return "NB_MODULE"
    return "OTHER"


def _infer_product_code_from_path(
    file_path: Path,
    rel_hint: str,
    part_no: str,
    pno_to_model: Dict[str, List[str]],
) -> str:
    """Resolve product_code cleanly from part_no -> BOM pno_index -> folder hierarchy."""
    if part_no and part_no in pno_to_model and pno_to_model[part_no]:
        return pno_to_model[part_no][0]
    pc = extract_product_code(part_no, allow_head_4=False)
    if pc:
        return pc
    pc = extract_product_code(file_path.stem, allow_head_4=True)
    if pc:
        return pc
    # Walk path folders bottom-up (e.g. X00001-module, M00002, DEMO-housing)
    parts = [p for p in rel_hint.replace("\\", "/").split("/") if p]
    for seg in reversed(parts[:-1]):
        if seg.upper() in {"3D", "2D", "BOM", "MAILDIR", "FAN"}:
            continue
        if seg.isalpha() and len(seg) <= 3:
            continue
        if any(tok in seg for tok in ("圖檔", "模組", "產品", "補件", "傳檔")):
            continue
        if re.match(r"^\d{6,8}$", seg):
            continue
        pc = extract_product_code(seg, allow_head_4=True)
        if pc:
            return pc
    return ""


def _load_baseline_v3_db_index(main_db: Path) -> Dict[str, Any]:
    """Read baseline v3_historical_tolerances.db in strict READ-ONLY mode."""
    conn = sqlite3.connect(f"file:{main_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT drawing_file, part_number, drawing_domain, part_family, file_sha256 FROM drawings"
        ).fetchall()
    finally:
        conn.close()

    drawing_files: Set[str] = set()
    part_revs: Set[Tuple[str, str]] = set()
    part_nos: Set[str] = set()
    product_codes: Counter[str] = Counter()
    shas: Set[str] = set()
    dwgs_by_pc: Dict[str, List[str]] = defaultdict(list)

    for r in rows:
        df = str(r["drawing_file"] or "")
        drawing_files.add(df.lower())
        drawing_files.add(Path(df).stem.lower())
        if r["file_sha256"]:
            shas.add(str(r["file_sha256"]).lower())
        pno, rev = extract_part_no_and_rev(df)
        if not pno:
            pno, rev = extract_part_no_and_rev(str(r["part_number"] or ""))
        if pno:
            part_nos.add(pno)
            if rev:
                part_revs.add((pno, rev))
            pc = extract_product_code(pno, allow_head_4=False)
            if pc:
                product_codes[pc] += 1
                dwgs_by_pc[pc].append(df)

    return {
        "total_drawings": len(rows),
        "drawing_files": drawing_files,
        "part_revs": part_revs,
        "part_nos": part_nos,
        "product_codes": dict(product_codes),
        "dwgs_by_pc": dict(dwgs_by_pc),
        "shas": shas,
    }


def _find_extracted_file(raw_dir: Path, suffix_pattern: str) -> Optional[Path]:
    hits = sorted(raw_dir.rglob(suffix_pattern))
    return hits[0] if hits else None


def _find_bom_index_json(raw_dir: Path) -> Optional[Path]:
    """Locate structured BOM `index.json` under extracted staging root."""
    hits = sorted(raw_dir.rglob("index.json"))
    for p in hits:
        if "bom" in p.parent.name.lower():
            return p
    return hits[0] if hits else None


def run_stage_manifest(
    staging_dir: Path = DEFAULT_STAGING_DIR,
    main_db: Path = DEFAULT_MAIN_V3_DB,
) -> Dict[str, Any]:
    """Stage 2: Build complete 3D / 2D / BOM pairing_manifest.json + pairing_manifest.csv."""
    t0 = time.time()
    raw_dir = staging_dir / "raw"
    nested_dir = staging_dir / "nested_extracted"
    unpack_report_path = staging_dir / "unpack_report.json"
    unpack_report = json.loads(unpack_report_path.read_text(encoding="utf-8")) if unpack_report_path.is_file() else {}

    # Map each nested extraction directory back to its exact original archive relative path
    nested_dir_to_archive: Dict[str, str] = {}
    for ar in unpack_report.get("primary_nested_archives") or []:
        nested_dir_to_archive[str(Path(ar["out_dir"]).resolve())] = str(ar.get("archive_rel") or ar.get("archive_path"))

    # Load structured BOM index.json and optional bom_export_latest.json
    bom_index_path = _find_bom_index_json(raw_dir)
    if not bom_index_path or not bom_index_path.is_file():
        raise FileNotFoundError(f"Structured BOM index.json not found under {raw_dir}")
    bom_records: List[Dict[str, Any]] = json.loads(bom_index_path.read_text(encoding="utf-8"))

    bom_export_path = _find_extracted_file(raw_dir, "bom_export_latest.json")
    pno_to_model: Dict[str, List[str]] = {}
    if bom_export_path and bom_export_path.is_file():
        be = json.loads(bom_export_path.read_text(encoding="utf-8"))
        pno_to_model = {k.upper(): [str(x).upper() for x in v] for k, v in (be.get("pno_index") or {}).items()}

    v3_idx = _load_baseline_v3_db_index(main_db)

    # 1. Build BOM entries + BOM part relationships
    bom_entries: List[Dict[str, Any]] = []
    bom_by_part_no: Dict[str, List[str]] = defaultdict(list)
    bom_by_product_code: Dict[str, List[str]] = defaultdict(list)
    bom_id_to_parts: Dict[str, Set[str]] = defaultdict(set)
    part_to_sibling_bom_parts: Dict[str, Set[str]] = defaultdict(set)

    for rec in bom_records:
        from .bom_store import parse_bom_document_hierarchy

        parsed = parse_bom_document_hierarchy(rec)
        d = parsed["document"]
        items = parsed["items"]
        bid = d["bom_id"]
        pc = d["product_code"]
        cat = _classify_asset_category(d["case_name"], product_code=pc, bom_family=d["family"])
        parts_in_bom: Set[str] = set()
        if d["product_no"]:
            parts_in_bom.add(d["product_no"])
            bom_by_part_no[d["product_no"]].append(bid)
        for it in items:
            pno = it["part_no_norm"]
            if pno and pno[:2] not in ("6S", "7S", "8S", "8L", "9S"):
                parts_in_bom.add(pno)
                if bid not in bom_by_part_no[pno]:
                    bom_by_part_no[pno].append(bid)
        bom_id_to_parts[bid] = parts_in_bom
        if pc:
            bom_by_product_code[pc].append(bid)

        # Link root/assembly parts to all mechanical parts in the same BOM
        for pno in parts_in_bom:
            part_to_sibling_bom_parts[pno].update(parts_in_bom)

        bom_entries.append(
            {
                "entry_id": f"BOM_{bid}",
                "asset_type": "BOM",
                "bom_id": bid,
                "source_path": str(bom_index_path),
                "filename": d["filename"],
                "archive_origin": "BOM_DATABASE_358",
                "part_no": d["product_no"],
                "revision": d["revision"],
                "product_code": pc,
                "category": cat,
                "bom_family": d["family"],
                "case_name": d["case_name"],
                "n_rows": d["n_rows"],
                "sha256": hashlib.sha256(f"{bid}|{d['filename']}|{d['product_no']}|{d['revision']}".encode("utf-8")).hexdigest(),
                "duplicate_of": None,
                "pairing_basis": "UNPAIRED",
                "paired_dwgs": [],
                "paired_steps": [],
                "paired_boms": [bid],
                "unpaired_reason": "",
                "already_in_v3_db": "NONE",
            }
        )

    # 2. Collect ALL STEP & DWG files from `raw/01_原始資料` AND `nested_extracted/`
    raw_01_root_candidates = list(raw_dir.rglob("01_原始資料"))
    raw_01_root = raw_01_root_candidates[0] if raw_01_root_candidates else raw_dir

    raw_step_files = sorted(p for p in raw_01_root.rglob("*") if p.is_file() and p.suffix.lower() in STEP_EXTS)
    raw_dwg_files = sorted(p for p in raw_01_root.rglob("*") if p.is_file() and p.suffix.lower() == ".dwg")
    raw_excel_files = sorted(p for p in raw_01_root.rglob("*") if p.is_file() and p.suffix.lower() in BOM_EXCEL_EXTS)

    nested_step_files = sorted(p for p in nested_dir.rglob("*") if p.is_file() and p.suffix.lower() in STEP_EXTS)
    nested_dwg_files = sorted(p for p in nested_dir.rglob("*") if p.is_file() and p.suffix.lower() == ".dwg")

    def _resolve_nested_archive_origin(fp: Path) -> str:
        fp_r = fp.resolve()
        for parent in fp_r.parents:
            hit = nested_dir_to_archive.get(str(parent))
            if hit:
                return hit
        return f"NESTED:{fp.relative_to(nested_dir).parts[0]}"

    print(
        f"[Stage 2] Hashing & inventorying {len(raw_step_files)}+{len(nested_step_files)} STEPs, "
        f"{len(raw_dwg_files)}+{len(nested_dwg_files)} DWGs, {len(bom_entries)} BOMs ...",
        flush=True,
    )

    step_entries: List[Dict[str, Any]] = []
    dwg_entries: List[Dict[str, Any]] = []

    # Build STEP entries
    all_step_sources: List[Tuple[Path, str, str]] = []
    for fp in raw_step_files:
        all_step_sources.append((fp, "STANDALONE", str(fp.relative_to(raw_dir))))
    for fp in nested_step_files:
        origin = _resolve_nested_archive_origin(fp)
        all_step_sources.append((fp, origin, f"{origin}::{fp.name}"))

    sha_first_step: Dict[str, str] = {}
    for idx, (fp, origin, rel_hint) in enumerate(all_step_sources, start=1):
        sha = _file_sha256(fp)
        pno, rev = extract_part_no_and_rev(fp.stem)
        if not pno and origin != "STANDALONE":
            # Also try parent archive filename (e.g. `M00001-3D-A01.7z` or `X00002-3D-A00.rar`)
            pno, rev_arc = extract_part_no_and_rev(Path(origin).stem)
            rev = rev or rev_arc
        pc = _infer_product_code_from_path(fp, rel_hint, pno, pno_to_model)
        cat = _classify_asset_category(rel_hint, product_code=pc)
        eid = f"STEP_{idx:05d}"
        dup_of = sha_first_step.get(sha)
        if dup_of is None:
            sha_first_step[sha] = eid

        v3_status = "NONE"
        if pno and rev and (pno, rev) in v3_idx["part_revs"]:
            v3_status = "EXACT_PART_REV"
        elif pno and pno in v3_idx["part_nos"]:
            v3_status = "PART_NO_ANY_REV"

        step_entries.append(
            {
                "entry_id": eid,
                "asset_type": "STEP",
                "source_path": str(fp),
                "filename": fp.name,
                "archive_origin": origin,
                "part_no": pno,
                "revision": rev,
                "product_code": pc,
                "category": cat,
                "file_size": fp.stat().st_size,
                "sha256": sha,
                "duplicate_of": dup_of,
                "pairing_basis": "UNPAIRED",
                "paired_dwgs": [],
                "paired_steps": [],
                "paired_boms": [],
                "unpaired_reason": "",
                "already_in_v3_db": v3_status,
            }
        )

    # Build DWG entries
    all_dwg_sources: List[Tuple[Path, str, str]] = []
    for fp in raw_dwg_files:
        all_dwg_sources.append((fp, "STANDALONE", str(fp.relative_to(raw_dir))))
    for fp in nested_dwg_files:
        origin = _resolve_nested_archive_origin(fp)
        all_dwg_sources.append((fp, origin, f"{origin}::{fp.name}"))

    sha_first_dwg: Dict[str, str] = {}
    for idx, (fp, origin, rel_hint) in enumerate(all_dwg_sources, start=1):
        sha = _file_sha256(fp)
        pno, rev = extract_part_no_and_rev(fp.stem)
        pc = _infer_product_code_from_path(fp, rel_hint, pno, pno_to_model)
        cat = _classify_asset_category(rel_hint, product_code=pc)
        eid = f"DWG_{idx:05d}"
        dup_of = sha_first_dwg.get(sha)
        if dup_of is None:
            sha_first_dwg[sha] = eid

        v3_status = "NONE"
        if sha.lower() in v3_idx["shas"]:
            v3_status = "SHA256"
        elif pno and rev and (pno, rev) in v3_idx["part_revs"]:
            v3_status = "EXACT_PART_REV"
        elif fp.stem.lower() in v3_idx["drawing_files"] or f"{pno}-{rev}".lower() in v3_idx["drawing_files"]:
            v3_status = "DRAWING_FILE_MATCH"
        elif pno and pno in v3_idx["part_nos"]:
            v3_status = "PART_NO_ANY_REV"

        dwg_entries.append(
            {
                "entry_id": eid,
                "asset_type": "DWG",
                "source_path": str(fp),
                "filename": fp.name,
                "archive_origin": origin,
                "part_no": pno,
                "revision": rev,
                "product_code": pc,
                "category": cat,
                "file_size": fp.stat().st_size,
                "sha256": sha,
                "duplicate_of": dup_of,
                "pairing_basis": "UNPAIRED",
                "paired_dwgs": [],
                "paired_steps": [],
                "paired_boms": [],
                "unpaired_reason": "",
                "already_in_v3_db": v3_status,
            }
        )

    # 3. Build pairing indices over canonical (or all) DWGs & STEPs
    dwg_by_part_rev: Dict[Tuple[str, str], List[str]] = defaultdict(list)
    dwg_by_part: Dict[str, List[str]] = defaultdict(list)
    dwg_by_pc: Dict[str, List[str]] = defaultdict(list)
    for d in dwg_entries:
        eid = d["entry_id"]
        if d["part_no"] and d["revision"]:
            dwg_by_part_rev[(d["part_no"], d["revision"])].append(eid)
        if d["part_no"]:
            dwg_by_part[d["part_no"]].append(eid)
        if d["product_code"]:
            dwg_by_pc[d["product_code"]].append(eid)

    step_by_part_rev: Dict[Tuple[str, str], List[str]] = defaultdict(list)
    step_by_part: Dict[str, List[str]] = defaultdict(list)
    step_by_pc: Dict[str, List[str]] = defaultdict(list)
    for s in step_entries:
        eid = s["entry_id"]
        if s["part_no"] and s["revision"]:
            step_by_part_rev[(s["part_no"], s["revision"])].append(eid)
        if s["part_no"]:
            step_by_part[s["part_no"]].append(eid)
        if s["product_code"]:
            step_by_pc[s["product_code"]].append(eid)

    # Pair STEP -> DWG + BOM
    for s in step_entries:
        pno, rev, pc = s["part_no"], s["revision"], s["product_code"]
        boms = list(dict.fromkeys(bom_by_part_no.get(pno, []) + (bom_by_product_code.get(pc, []) if pc else [])))
        s["paired_boms"] = boms[:20]

        if pno and rev and (pno, rev) in dwg_by_part_rev:
            s["pairing_basis"] = "EXACT_PART_REV"
            s["paired_dwgs"] = dwg_by_part_rev[(pno, rev)][:20]
        elif pno and pno in dwg_by_part:
            s["pairing_basis"] = "PART_NO_ANY_REV"
            s["paired_dwgs"] = dwg_by_part[pno][:20]
        else:
            # Check BOM parent-child / assembly siblings
            bom_dwgs: List[str] = []
            if pno and pno in part_to_sibling_bom_parts:
                for sib in sorted(part_to_sibling_bom_parts[pno]):
                    if sib in dwg_by_part:
                        bom_dwgs.extend(dwg_by_part[sib])
            elif pc and pc in bom_by_product_code:
                for bid in bom_by_product_code[pc]:
                    for bp in sorted(bom_id_to_parts.get(bid, set())):
                        if bp in dwg_by_part:
                            bom_dwgs.extend(dwg_by_part[bp])
            bom_dwgs = list(dict.fromkeys(bom_dwgs))
            if bom_dwgs:
                s["pairing_basis"] = "BOM_PARENT_CHILD"
                s["paired_dwgs"] = bom_dwgs[:25]
            elif pc and pc in dwg_by_pc:
                s["pairing_basis"] = "PRODUCT_CODE_ONLY"
                s["paired_dwgs"] = dwg_by_pc[pc][:25]
            else:
                s["pairing_basis"] = "UNPAIRED"
                if not pno and not pc:
                    s["unpaired_reason"] = "NO_PART_NO_OR_PRODUCT_CODE"
                elif not pc:
                    s["unpaired_reason"] = "NO_DWG_FOR_PART_NO"
                else:
                    s["unpaired_reason"] = f"NO_DWG_FOR_PRODUCT_CODE:{pc}"

    # Pair DWG -> STEP + BOM
    for d in dwg_entries:
        pno, rev, pc = d["part_no"], d["revision"], d["product_code"]
        boms = list(dict.fromkeys(bom_by_part_no.get(pno, []) + (bom_by_product_code.get(pc, []) if pc else [])))
        d["paired_boms"] = boms[:20]

        if pno and rev and (pno, rev) in step_by_part_rev:
            d["pairing_basis"] = "EXACT_PART_REV"
            d["paired_steps"] = step_by_part_rev[(pno, rev)][:20]
        elif pno and pno in step_by_part:
            d["pairing_basis"] = "PART_NO_ANY_REV"
            d["paired_steps"] = step_by_part[pno][:20]
        else:
            bom_steps: List[str] = []
            if pno and pno in part_to_sibling_bom_parts:
                for sib in sorted(part_to_sibling_bom_parts[pno]):
                    if sib in step_by_part:
                        bom_steps.extend(step_by_part[sib])
            elif pc and pc in bom_by_product_code:
                for bid in bom_by_product_code[pc]:
                    for bp in sorted(bom_id_to_parts.get(bid, set())):
                        if bp in step_by_part:
                            bom_steps.extend(step_by_part[bp])
            bom_steps = list(dict.fromkeys(bom_steps))
            if bom_steps:
                d["pairing_basis"] = "BOM_PARENT_CHILD"
                d["paired_steps"] = bom_steps[:20]
            elif pc and pc in step_by_pc:
                d["pairing_basis"] = "PRODUCT_CODE_ONLY"
                d["paired_steps"] = step_by_pc[pc][:20]
            else:
                d["pairing_basis"] = "UNPAIRED"
                if not pno and not pc:
                    d["unpaired_reason"] = "NO_PART_NO_OR_PRODUCT_CODE"
                else:
                    d["unpaired_reason"] = f"NO_3D_STEP_FOR_PRODUCT_CODE:{pc or pno}"

    # Pair BOM -> STEP + DWG
    for b in bom_entries:
        bid, pno, pc = b["bom_id"], b["part_no"], b["product_code"]
        parts = bom_id_to_parts.get(bid, set())
        p_dwgs: List[str] = []
        p_steps: List[str] = []
        for bp in sorted(parts):
            if bp in dwg_by_part:
                p_dwgs.extend(dwg_by_part[bp])
            if bp in step_by_part:
                p_steps.extend(step_by_part[bp])
        if not p_dwgs and pc in dwg_by_pc:
            p_dwgs.extend(dwg_by_pc[pc])
        if not p_steps and pc in step_by_pc:
            p_steps.extend(step_by_pc[pc])
        b["paired_dwgs"] = list(dict.fromkeys(p_dwgs))[:30]
        b["paired_steps"] = list(dict.fromkeys(p_steps))[:30]
        if b["paired_dwgs"] and b["paired_steps"]:
            b["pairing_basis"] = "BOM_PARENT_CHILD"
        elif b["paired_dwgs"] or b["paired_steps"]:
            b["pairing_basis"] = "PRODUCT_CODE_ONLY"
        else:
            b["pairing_basis"] = "UNPAIRED"
            b["unpaired_reason"] = f"NO_CAD_FOR_BOM_PRODUCT:{pc or pno}"

    # Summary & Reconciliation (mutually exclusive category counts)
    def _summarize(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
        uniq = [e for e in entries if e["duplicate_of"] is None]
        return {
            "raw_total": len(entries),
            "unique_sha256": len(uniq),
            "duplicates": len(entries) - len(uniq),
            "by_origin_type": dict(Counter("STANDALONE" if e["archive_origin"] == "STANDALONE" else "NESTED_ARCHIVE" for e in entries)),
            "by_category_raw": dict(Counter(e["category"] for e in entries)),
            "by_category_unique": dict(Counter(e["category"] for e in uniq)),
            "by_pairing_basis_raw": dict(Counter(e["pairing_basis"] for e in entries)),
            "by_pairing_basis_unique": dict(Counter(e["pairing_basis"] for e in uniq)),
            "by_v3_db_overlap_unique": dict(Counter(e["already_in_v3_db"] for e in uniq)),
            "distinct_product_codes": len({e["product_code"] for e in entries if e["product_code"]}),
        }

    # Verify sum of mutually exclusive categories equals total (zero cross-category double counting)
    step_sum = _summarize(step_entries)
    dwg_sum = _summarize(dwg_entries)
    bom_sum = _summarize(bom_entries)
    assert sum(step_sum["by_category_raw"].values()) == step_sum["raw_total"]
    assert sum(dwg_sum["by_category_raw"].values()) == dwg_sum["raw_total"]
    assert sum(bom_sum["by_category_raw"].values()) == bom_sum["raw_total"]

    manifest = {
        "schema_version": "v4.pairing_manifest.1.0",
        "generated_at": _utc_iso(),
        "elapsed_sec": round(time.time() - t0, 2),
        "reconciliation": {
            "steps": step_sum,
            "dwgs": dwg_sum,
            "boms_structured_358": bom_sum,
            "raw_excel_files_in_01_raw": len(raw_excel_files),
            "legacy_batch_archives_separated": len(unpack_report.get("legacy_batch_archives") or []),
            "baseline_v3_db_drawings": v3_idx["total_drawings"],
            "zero_cross_category_double_counting_verified": True,
        },
        "legacy_batch_archives": unpack_report.get("legacy_batch_archives") or [],
        "steps": step_entries,
        "dwgs": dwg_entries,
        "boms": bom_entries,
    }

    manifest_json = staging_dir / "pairing_manifest.json"
    manifest_csv = staging_dir / "pairing_manifest.csv"
    manifest_json.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    csv_fields = [
        "entry_id", "asset_type", "category", "product_code", "part_no", "revision",
        "archive_origin", "pairing_basis", "already_in_v3_db", "duplicate_of",
        "paired_dwg_count", "paired_step_count", "paired_bom_count",
        "unpaired_reason", "sha256", "source_path",
    ]
    with manifest_csv.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=csv_fields)
        w.writeheader()
        for e in step_entries + dwg_entries + bom_entries:
            w.writerow(
                {
                    "entry_id": e["entry_id"],
                    "asset_type": e["asset_type"],
                    "category": e["category"],
                    "product_code": e["product_code"],
                    "part_no": e["part_no"],
                    "revision": e["revision"],
                    "archive_origin": e["archive_origin"],
                    "pairing_basis": e["pairing_basis"],
                    "already_in_v3_db": e["already_in_v3_db"],
                    "duplicate_of": e["duplicate_of"] or "",
                    "paired_dwg_count": len(e.get("paired_dwgs") or []),
                    "paired_step_count": len(e.get("paired_steps") or []),
                    "paired_bom_count": len(e.get("paired_boms") or []),
                    "unpaired_reason": e.get("unpaired_reason") or "",
                    "sha256": e["sha256"],
                    "source_path": e["source_path"],
                }
            )

    print(
        f"[Stage 2] Manifest saved -> {manifest_json} & {manifest_csv}\n"
        f"  STEPs: raw={step_sum['raw_total']} (unique={step_sum['unique_sha256']}), "
        f"DWGs: raw={dwg_sum['raw_total']} (unique={dwg_sum['unique_sha256']}), "
        f"BOMs: {bom_sum['raw_total']}",
        flush=True,
    )
    return manifest


# =============================================================================
# Step C: Pre-Import Independent Blind Hold-Out Split (Twin-Aware & Leakage-Free)
# =============================================================================

def _compute_step_bbox_mm(step_path: Path, *, max_file_mb: float = 25.0) -> Optional[List[float]]:
    """Fast OpenCASCADE bounding-box dimensions sorted [L, W, H] in mm for geometric twin detection."""
    try:
        if not step_path.is_file() or step_path.stat().st_size > max_file_mb * 1024 * 1024:
            return None
        from OCC.Core.Bnd import Bnd_Box
        from OCC.Core.BRepBndLib import brepbndlib
        from OCC.Core.IFSelect import IFSelect_RetDone
        from OCC.Core.STEPControl import STEPControl_Reader

        reader = STEPControl_Reader()
        status = reader.ReadFile(str(step_path))
        if status != IFSelect_RetDone:
            return None
        reader.TransferRoots()
        shape = reader.OneShape()
        if shape.IsNull():
            return None
        bbox = Bnd_Box()
        brepbndlib.Add(shape, bbox)
        xmin, ymin, zmin, xmax, ymax, zmax = bbox.Get()
        dims = sorted([abs(xmax - xmin), abs(ymax - ymin), abs(zmax - zmin)], reverse=True)
        if dims[0] <= 1e-3:
            return None
        return [round(d, 2) for d in dims]
    except Exception:
        return None


def _bbox_is_twin(b1: Sequence[float], b2: Sequence[float], *, rel_tol: float = 0.015) -> bool:
    """Return True if two sorted 3D bounding boxes [L, W, H] match within `rel_tol` on all 3 axes."""
    if len(b1) != 3 or len(b2) != 3:
        return False
    for a, b in zip(b1, b2):
        denom = max(abs(a), abs(b), 1.0)
        if abs(a - b) / denom > rel_tol:
            return False
    return True


def run_stage_freeze_blind_split(
    staging_dir: Path = DEFAULT_STAGING_DIR,
    main_db: Path = DEFAULT_MAIN_V3_DB,
    *,
    target_product_codes: int = 20,
    compute_bbox_twins: bool = True,
    protected_blind_parts: Optional[Iterable[str]] = None,
    protected_parts_file: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Stage 3: Freeze `blind_holdout_split.json` strictly BEFORE any V4 DB import.

    Guarantees:
    - Grouped strictly by `product_code` + twin clusters (shared SHA256, shared mechanical part_no,
      or B-Rep bounding-box similarity <= 1.5% across all 3 axes).
    - Zero selected hold-out `product_code`s overlap baseline `v3_historical_tolerances.db`
      (or if a domain has 0 brand-new unseen product_codes, falls back strictly to unseen part_nos
      and flags that explicitly).
    - Balanced across FAN, NB_MODULE, NON_NB_MODULE, LIQUID_COOLING.
    - Explicitly preserves and protects any runtime-configured legacy blind part numbers.
    """
    t0 = time.time()
    manifest_path = staging_dir / "pairing_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    v3_idx = _load_baseline_v3_db_index(main_db)

    protected_parts = load_protected_blind_parts(
        protected_parts_file=protected_parts_file,
        extra_parts=protected_blind_parts,
    )
    # Verify protected legacy blind models are NOT in baseline main DB
    legacy_in_main = [p for p in sorted(protected_parts) if p in v3_idx["part_nos"]]

    steps = manifest["steps"]
    dwgs = manifest["dwgs"]
    boms = manifest["boms"]

    dwg_by_id = {d["entry_id"]: d for d in dwgs}
    step_by_id = {s["entry_id"]: s for s in steps}

    # Group assets by product_code
    pc_steps: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    pc_dwgs: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    pc_boms: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    pc_cats: Dict[str, Counter[str]] = defaultdict(Counter)

    for s in steps:
        pc = s.get("product_code") or ""
        if pc and s["duplicate_of"] is None:
            pc_steps[pc].append(s)
            pc_cats[pc][s["category"]] += 1
    for d in dwgs:
        pc = d.get("product_code") or ""
        if pc and d["duplicate_of"] is None:
            pc_dwgs[pc].append(d)
            pc_cats[pc][d["category"]] += 1
    for b in boms:
        pc = b.get("product_code") or ""
        if pc:
            pc_boms[pc].append(b)
            pc_cats[pc][b["category"]] += 1

    # Candidate product_codes that have BOTH 3D STEP and 2D DWG
    all_paired_pcs = sorted(set(pc_steps.keys()) & set(pc_dwgs.keys()))

    # Union-Find for twin / near-duplicate clustering across ALL product_codes in manifest
    all_pcs = sorted(set(pc_steps.keys()) | set(pc_dwgs.keys()) | set(pc_boms.keys()))
    parent_uf: Dict[str, str] = {pc: pc for pc in all_pcs}
    twin_reasons: List[Dict[str, Any]] = []

    def uf_find(x: str) -> str:
        while parent_uf[x] != x:
            parent_uf[x] = parent_uf[parent_uf[x]]
            x = parent_uf[x]
        return x

    def uf_union(a: str, b: str, reason: str) -> None:
        ra, rb = uf_find(a), uf_find(b)
        if ra != rb:
            if ra < rb:
                parent_uf[rb] = ra
            else:
                parent_uf[ra] = rb
            twin_reasons.append({"pc_a": a, "pc_b": b, "reason": reason})

    # Twin Signal 1: Shared SHA256 across product codes
    sha_to_pcs: Dict[str, Set[str]] = defaultdict(set)
    for e in steps + dwgs:
        if e.get("product_code") and e.get("sha256"):
            sha_to_pcs[e["sha256"]].add(e["product_code"])
    for sha, pcs in sha_to_pcs.items():
        if len(pcs) > 1:
            pl = sorted(pcs)
            for other in pl[1:]:
                uf_union(pl[0], other, f"SHARED_SHA256:{sha[:12]}")

    # Twin Signal 2: Shared mechanical part_no across product codes (excluding raw materials/hardware)
    pno_to_pcs: Dict[str, Set[str]] = defaultdict(set)
    for e in steps + dwgs:
        pno = e.get("part_no") or ""
        pc = e.get("product_code") or ""
        if pno and pc and pno[:2] not in ("6S", "7S", "8S", "8L", "9S", "AS", "BS"):
            pno_to_pcs[pno].add(pc)
    for pno, pcs in pno_to_pcs.items():
        if 1 < len(pcs) <= 6:  # ignore ultra-generic standard part shared by >6 unrelated products
            pl = sorted(pcs)
            for other in pl[1:]:
                uf_union(pl[0], other, f"SHARED_PART_NO:{pno}")

    # Twin Signal 3: Geometric B-Rep Bnd_Box check on representative STEPs of candidate paired product codes
    pc_rep_bboxes: Dict[str, List[Tuple[str, List[float]]]] = defaultdict(list)
    if compute_bbox_twins:
        print(f"[Stage 3] Running B-Rep bounding-box twin check across {len(all_paired_pcs)} paired product_codes ...", flush=True)
        for pc in all_paired_pcs:
            # Prefer exact part-paired or smallest clean STEPs (up to 3 per product_code)
            cands = sorted(
                pc_steps[pc],
                key=lambda s: (
                    0 if s["pairing_basis"] in ("EXACT_PART_REV", "PART_NO_ANY_REV") else 1,
                    s.get("file_size", 0),
                ),
            )[:3]
            for s in cands:
                bb = _compute_step_bbox_mm(Path(s["source_path"]))
                if bb:
                    pc_rep_bboxes[pc].append((s["entry_id"], bb))

        # Compare bboxes across pairs of product codes in the same category
        pc_primary_cat = {pc: pc_cats[pc].most_common(1)[0][0] for pc in all_pcs}
        paired_list = list(pc_rep_bboxes.keys())
        for i in range(len(paired_list)):
            pa = paired_list[i]
            for j in range(i + 1, len(paired_list)):
                pb = paired_list[j]
                if pc_primary_cat.get(pa) != pc_primary_cat.get(pb):
                    continue
                for eid_a, bb_a in pc_rep_bboxes[pa]:
                    matched = False
                    for eid_b, bb_b in pc_rep_bboxes[pb]:
                        if _bbox_is_twin(bb_a, bb_b, rel_tol=0.015):
                            uf_union(pa, pb, f"BREP_BBOX_TWIN:{eid_a}({bb_a})~{eid_b}({bb_b})")
                            matched = True
                            break
                    if matched:
                        break

    # Build twin clusters
    clusters: Dict[str, List[str]] = defaultdict(list)
    for pc in all_pcs:
        clusters[uf_find(pc)].append(pc)

    # Evaluate each twin cluster for eligibility as a completely unseen blind hold-out
    v3_pc_counts = v3_idx["product_codes"]
    v3_pnos = v3_idx["part_nos"]

    cluster_infos: List[Dict[str, Any]] = []
    for root_pc, members in sorted(clusters.items()):
        paired_members = [m for m in members if m in set(all_paired_pcs)]
        if not paired_members:
            continue

        # Check overlap with baseline v3_historical_tolerances.db across the ENTIRE cluster
        v3_overlap_dwgs = sum(int(v3_pc_counts.get(m, 0)) for m in members)
        cluster_dwgs = [d for m in members for d in pc_dwgs.get(m, [])]
        cluster_steps = [s for m in members for s in pc_steps.get(m, [])]
        cluster_boms = [b for m in members for b in pc_boms.get(m, [])]
        v3_overlap_parts = sum(1 for d in cluster_dwgs if d["already_in_v3_db"] != "NONE")

        # Count high-quality paired STEP->DWG pairs in this cluster
        direct_pairs = [
            s for s in cluster_steps
            if s["pairing_basis"] in ("EXACT_PART_REV", "PART_NO_ANY_REV") and s["paired_dwgs"]
        ]
        bom_or_pc_pairs = [
            s for s in cluster_steps
            if s["pairing_basis"] in ("BOM_PARENT_CHILD", "PRODUCT_CODE_ONLY") and s["paired_dwgs"]
        ]

        cat_ctr = Counter()
        for m in members:
            cat_ctr.update(pc_cats[m])
        primary_cat = cat_ctr.most_common(1)[0][0] if cat_ctr else "OTHER"

        # Detect Non-NB sub-domain hint (Server / Network / Projector / Drone / Car / AR / PCH)
        sub_domain = primary_cat
        case_blob = " ".join(
            [str(b.get("case_name") or "") for b in cluster_boms]
            + [str(s.get("source_path") or "") for s in cluster_steps[:3]]
        )
        for lbl, kw in (
            ("SERVER", ("伺服器", "server")),
            ("NETWORK", ("網通", "switch", "network")),
            ("PROJECTOR", ("投影機", "projector")),
            ("DRONE", ("無人機", "drone")),
            ("AUTOMOTIVE", ("車用",)),
            ("AR_WEARABLE", ("AR眼鏡",)),
            ("PCH_CHIP", ("PCH", "晶片")),
            ("COLDPLATE", ("冷板", "水冷", "液冷", "coldplate")),
            ("MANIFOLD", ("歧管", "分流", "manifold")),
        ):
            if any(k in case_blob for k in kw):
                sub_domain = f"{primary_cat}:{lbl}"
                break
        if sub_domain == primary_cat and primary_cat == "LIQUID_COOLING":
            if any(re.match(r"^I\d{5}$", m) for m in members):
                sub_domain = "LIQUID_COOLING:MANIFOLD"
            elif any(re.match(r"^C\d{5}$", m) for m in members):
                sub_domain = "LIQUID_COOLING:COLDPLATE"

        has_mech_dwg = any(
            not any(tok in d["filename"] for tok in ("標籤", "條碼", "外箱", "格盤", "紙箱"))
            for d in cluster_dwgs
        )

        cluster_infos.append(
            {
                "cluster_id": f"CL_{root_pc}",
                "root_pc": root_pc,
                "members": sorted(members),
                "paired_members": sorted(paired_members),
                "category": primary_cat,
                "sub_domain": sub_domain,
                "unseen_in_v3_db": (v3_overlap_dwgs == 0 and v3_overlap_parts == 0),
                "v3_overlap_dwgs": v3_overlap_dwgs,
                "v3_overlap_parts": v3_overlap_parts,
                "has_mech_dwg": has_mech_dwg,
                "n_steps": len(cluster_steps),
                "n_dwgs": len(cluster_dwgs),
                "n_boms": len(cluster_boms),
                "n_direct_pairs": len(direct_pairs),
                "n_bom_or_pc_pairs": len(bom_or_pc_pairs),
            }
        )

    # Stratified selection across all 4 domains:
    # Target ~15-22 hold-out product_codes (~25-40 paired 3D+2D models), prioritizing:
    # 1. 100% unseen_in_v3_db == True (ZERO leakage from baseline 3,090 DB!)
    # 2. Twin clusters kept strictly atomic (never split across train vs blind!)
    # 3. Never starve V4 training DB: cap NB_MODULE & LIQUID_COOLING at <=50% of unseen clusters
    # 4. Direct part-level 3D+2D pairs, mechanical (non-label) DWGs, BOM presence, sub-domain diversity
    quotas = {
        "FAN": 2,
        "NB_MODULE": 2,
        "NON_NB_MODULE": 8,
        "LIQUID_COOLING": 3,
    }
    selected_clusters: List[Dict[str, Any]] = []
    selected_cluster_ids: Set[str] = set()
    domain_selection_notes: Dict[str, str] = {}

    for cat in ("LIQUID_COOLING", "NON_NB_MODULE", "NB_MODULE", "FAN"):
        unseen_cands = [
            c for c in cluster_infos
            if c["category"] == cat and c["unseen_in_v3_db"] and len(c["members"]) <= 4
        ]
        q = quotas[cat]
        if cat in ("NB_MODULE", "LIQUID_COOLING") and len(unseen_cands) >= 2:
            q = min(q, max(1, len(unseen_cands) // 2))
        # Sort for mechanical DWGs + sub-domain diversity + direct pairs + BOM + moderate DWG size
        unseen_cands.sort(
            key=lambda c: (
                -1 if c["has_mech_dwg"] else 0,
                -1 if c["n_direct_pairs"] > 0 else 0,
                -1 if c["n_boms"] > 0 else 0,
                -min(c["n_direct_pairs"], 8),
                c["n_dwgs"],  # prefer moderate-size models so training corpus retains abundant DWGs
                c["root_pc"],
            )
        )

        chosen_for_cat: List[Dict[str, Any]] = []
        seen_subdomains: Set[str] = set()

        # Pass 1: pick one per distinct sub_domain first for maximum domain coverage
        for c in unseen_cands:
            if len(chosen_for_cat) >= q:
                break
            if c["sub_domain"] not in seen_subdomains:
                chosen_for_cat.append(c)
                seen_subdomains.add(c["sub_domain"])

        # Pass 2: fill remaining quota for this domain from unseen_cands
        for c in unseen_cands:
            if len(chosen_for_cat) >= q:
                break
            if c not in chosen_for_cat:
                chosen_for_cat.append(c)

        # Track whether domain had enough 100% unseen product_codes
        if len(chosen_for_cat) == 0:
            # Inspect if there are unseen individual parts (part_no not in baseline v3 DB) in this domain
            domain_selection_notes[cat] = (
                f"0 fully-unseen product_codes available in {cat} (all {cat} product_codes already partially "
                f"exist in baseline v3 DB; configured legacy blind parts remain protected)"
            )
        else:
            domain_selection_notes[cat] = (
                f"Selected {len(chosen_for_cat)} fully-unseen twin clusters "
                f"({sum(len(c['members']) for c in chosen_for_cat)} product_codes) with 0 baseline v3 DB overlap."
            )

        for c in chosen_for_cat:
            if c["cluster_id"] not in selected_cluster_ids:
                selected_clusters.append(c)
                selected_cluster_ids.add(c["cluster_id"])

    # Also check for brand-new FAN individual parts (if FAN had 0 unseen product_codes) whose part_no is NOT in baseline v3 DB
    holdout_part_only_models: List[Dict[str, Any]] = []
    if not any(c["category"] == "FAN" for c in selected_clusters):
        fan_unseen_steps = [
            s for s in steps
            if s["category"] == "FAN"
            and s["duplicate_of"] is None
            and s["part_no"]
            and s["part_no"] not in v3_pnos
            and s["part_no"] not in protected_parts
            and s["pairing_basis"] in ("EXACT_PART_REV", "PART_NO_ANY_REV")
            and s["paired_dwgs"]
        ]
        # Pick up to 3 distinct FAN parts whose DWG is NOT yet in baseline v3 DB
        seen_fan_pno: Set[str] = set()
        for s in fan_unseen_steps:
            pno = s["part_no"]
            if pno in seen_fan_pno:
                continue
            unseen_dwgs = [dwg_by_id[did] for did in s["paired_dwgs"] if did in dwg_by_id and dwg_by_id[did]["already_in_v3_db"] == "NONE"]
            if not unseen_dwgs:
                continue
            seen_fan_pno.add(pno)
            bb = _compute_step_bbox_mm(Path(s["source_path"])) if compute_bbox_twins else None
            holdout_part_only_models.append(
                {
                    "holdout_scope": "PART_LEVEL_UNSEEN_FAN",
                    "product_code": s["product_code"],
                    "category": "FAN",
                    "sub_domain": "FAN:UNSEEN_PART",
                    "part_no": pno,
                    "revision": s["revision"],
                    "step_entry_id": s["entry_id"],
                    "step_path": s["source_path"],
                    "step_sha256": s["sha256"],
                    "pairing_basis": s["pairing_basis"],
                    "paired_dwg_paths": [d["source_path"] for d in unseen_dwgs],
                    "paired_dwg_sha256s": [d["sha256"] for d in unseen_dwgs],
                    "paired_bom_ids": s["paired_boms"],
                    "bbox_mm": bb,
                    "in_v3_baseline_db": False,
                }
            )
            if len(holdout_part_only_models) >= 3:
                break

    # Assemble full hold-out model list + complete exclusion sets for V4 DB import
    holdout_pcs: Set[str] = set()
    excluded_part_nos: Set[str] = set(protected_parts)
    excluded_dwg_shas: Set[str] = set()
    excluded_dwg_paths: Set[str] = set()
    holdout_models: List[Dict[str, Any]] = []

    for cl in selected_clusters:
        for pc in cl["members"]:
            holdout_pcs.add(pc)
            for d in pc_dwgs.get(pc, []):
                excluded_dwg_shas.add(d["sha256"])
                excluded_dwg_paths.add(d["source_path"])
                if d["part_no"]:
                    excluded_part_nos.add(d["part_no"])
            # Also exclude every raw/duplicate copy matching this product_code
            for d in dwgs:
                if d.get("product_code") == pc:
                    excluded_dwg_shas.add(d["sha256"])
                    excluded_dwg_paths.add(d["source_path"])
                    if d["part_no"]:
                        excluded_part_nos.add(d["part_no"])

            # Select up to 3 representative paired 3D+2D models per hold-out product_code
            cand_steps = sorted(
                [s for s in pc_steps.get(pc, []) if s["paired_dwgs"]],
                key=lambda s: (
                    0 if s["pairing_basis"] == "EXACT_PART_REV" else (1 if s["pairing_basis"] == "PART_NO_ANY_REV" else 2),
                    s.get("file_size", 0),
                ),
            )[:3]
            for s in cand_steps:
                if s["part_no"]:
                    excluded_part_nos.add(s["part_no"])
                p_dwgs = [dwg_by_id[did] for did in s["paired_dwgs"] if did in dwg_by_id]
                bb = None
                for eid, bval in pc_rep_bboxes.get(pc, []):
                    if eid == s["entry_id"]:
                        bb = bval
                        break
                holdout_models.append(
                    {
                        "holdout_scope": "PRODUCT_CODE_CLUSTER",
                        "cluster_id": cl["cluster_id"],
                        "product_code": pc,
                        "category": cl["category"],
                        "sub_domain": cl["sub_domain"],
                        "part_no": s["part_no"],
                        "revision": s["revision"],
                        "step_entry_id": s["entry_id"],
                        "step_path": s["source_path"],
                        "step_sha256": s["sha256"],
                        "pairing_basis": s["pairing_basis"],
                        "paired_dwg_paths": [d["source_path"] for d in p_dwgs[:10]],
                        "paired_dwg_sha256s": [d["sha256"] for d in p_dwgs[:10]],
                        "paired_bom_ids": s["paired_boms"],
                        "bbox_mm": bb,
                        "in_v3_baseline_db": False,
                    }
                )

    for pm in holdout_part_only_models:
        holdout_models.append(pm)
        excluded_part_nos.add(pm["part_no"])
        excluded_dwg_shas.update(pm["paired_dwg_sha256s"])
        excluded_dwg_paths.update(pm["paired_dwg_paths"])

    # Also add any DWG matching an excluded part_no or protected_parts
    for d in dwgs:
        if d["part_no"] in excluded_part_nos:
            excluded_dwg_shas.add(d["sha256"])
            excluded_dwg_paths.add(d["source_path"])

    split_doc = {
        "schema_version": "v4.blind_holdout_split.1.0",
        "frozen_at": _utc_iso(),
        "elapsed_sec": round(time.time() - t0, 2),
        "frozen_before_db_import": True,
        "legacy_blind_protected": {
            "parts": sorted(protected_parts),
            "found_in_baseline_v3_db": legacy_in_main,
            "verified_clean_in_baseline": len(legacy_in_main) == 0,
        },
        "summary": {
            "total_paired_product_codes_in_manifest": len(all_paired_pcs),
            "total_unseen_paired_clusters": sum(1 for c in cluster_infos if c["unseen_in_v3_db"]),
            "selected_clusters": len(selected_clusters),
            "holdout_product_codes_count": len(holdout_pcs),
            "holdout_models_count": len(holdout_models),
            "holdout_models_by_category": dict(Counter(m["category"] for m in holdout_models)),
            "holdout_models_by_subdomain": dict(Counter(m["sub_domain"] for m in holdout_models)),
            "excluded_part_nos_count": len(excluded_part_nos),
            "excluded_dwg_sha256_count": len(excluded_dwg_shas),
            "twin_links_detected": len(twin_reasons),
            "domain_selection_notes": domain_selection_notes,
        },
        "holdout_product_codes": sorted(holdout_pcs),
        "selected_clusters": selected_clusters,
        "holdout_models": holdout_models,
        "excluded_from_v4_db": {
            "product_codes": sorted(holdout_pcs),
            "part_nos": sorted(excluded_part_nos),
            "dwg_sha256s": sorted(excluded_dwg_shas),
            "dwg_paths": sorted(excluded_dwg_paths),
        },
        "twin_links_audit": twin_reasons[:200],
    }

    out_path = staging_dir / "blind_holdout_split.json"
    out_path.write_text(json.dumps(split_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[Stage 3] FROZEN blind hold-out split -> {out_path}\n"
        f"  Hold-out product_codes={len(holdout_pcs)}, hold-out models={len(holdout_models)}, "
        f"by_category={split_doc['summary']['holdout_models_by_category']}, "
        f"excluded_dwg_shas={len(excluded_dwg_shas)}",
        flush=True,
    )
    return split_doc


# =============================================================================
# Step D: Isolated V4 Sandbox DB Ingestion + ODA Conversion + Notes Backfill
# =============================================================================

def _apply_v4_domain_enrichment(ctx: Any, category: str, orig_stem: str, base_code: str) -> None:
    """Apply existing filename domain guard plus V4 Liquid Cooling / Thermal Module refinements."""
    _apply_filename_domain_guard(ctx, orig_stem, base_code)

    blob = f"{ctx.title_raw or ''} {orig_stem or ''} {ctx.notes_excerpt or ''}".lower()
    if ctx.drawing_domain in ("UNKNOWN", "") or (
        category == "LIQUID_COOLING" and ctx.drawing_domain == "UNKNOWN"
    ):
        if any(tok in blob for tok in _V4_LIQUID_COLDPLATE_TOKENS):
            if ctx.part_family in ("GENERAL", "UNKNOWN", ""):
                ctx.part_family = "HEATSINK"
                ctx.part_family_confidence = max(float(ctx.part_family_confidence or 0.0), 0.85)
            ctx.drawing_domain = "CORE_MECHANICAL"
            ctx.drawing_domain_reason = f"V4液冷/熱管理核心機構件識別 ({ctx.part_family})"


def _batch_convert_dwgs_oda(
    dwg_jobs: List[Dict[str, Any]],
    dxf_out_dir: Path,
    oda_path: str,
    xvfb_available: bool = False,
    *,
    chunk_size: int = 80,
) -> Dict[str, Any]:
    """Convert non-blind brand-new DWGs to DXFs via ODAFileConverter using safe ASCII staging & caching."""
    dxf_out_dir.mkdir(parents=True, exist_ok=True)
    cached = 0
    to_convert: List[Dict[str, Any]] = []

    for job in dwg_jobs:
        target_dxf = dxf_out_dir / job["clean_bn"]
        if target_dxf.is_file() and target_dxf.stat().st_size > 100:
            job["dxf_path"] = str(target_dxf)
            cached += 1
        else:
            to_convert.append(job)

    converted_ok = 0
    failed = 0
    print(
        f"[Stage 4/ODA] {len(dwg_jobs)} non-blind new DWGs: {cached} cached DXFs, {len(to_convert)} to convert via ODA ...",
        flush=True,
    )

    if to_convert:
        with tempfile.TemporaryDirectory(prefix="v4_oda_stage_", ignore_cleanup_errors=True) as tmp_s:
            tmp_root = Path(tmp_s)
            for b_idx in range(0, len(to_convert), chunk_size):
                chunk = to_convert[b_idx : b_idx + chunk_size]
                in_dir = tmp_root / f"in_{b_idx}"
                out_dir = tmp_root / f"out_{b_idx}"
                in_dir.mkdir(parents=True, exist_ok=True)
                out_dir.mkdir(parents=True, exist_ok=True)

                key_map: Dict[str, Dict[str, Any]] = {}
                for i, job in enumerate(chunk):
                    safe_stem = f"D{i:04d}"
                    shutil.copy2(job["src_path"], in_dir / f"{safe_stem}.dwg")
                    key_map[safe_stem] = job

                cmd = [oda_path, str(in_dir), str(out_dir), "ACAD2018", "DXF", "0", "1", "*.dwg"]
                env = dict(os.environ)
                if os.name != "nt" and xvfb_available:
                    cmd = ["xvfb-run", "-a", *cmd]
                elif os.name != "nt":
                    env.setdefault("QT_QPA_PLATFORM", "offscreen")

                print(
                    f"  [ODA batch {b_idx + 1}-{b_idx + len(chunk)} / {len(to_convert)}] running ODAFileConverter ...",
                    flush=True,
                )
                subprocess.run(cmd, check=False, timeout=900, env=env, capture_output=True)

                for safe_stem, job in key_map.items():
                    produced = out_dir / f"{safe_stem}.dxf"
                    if produced.is_file() and produced.stat().st_size > 100:
                        final_dxf = dxf_out_dir / job["clean_bn"]
                        shutil.copy2(produced, final_dxf)
                        job["dxf_path"] = str(final_dxf)
                        converted_ok += 1
                    else:
                        job["dxf_path"] = ""
                        job["oda_error"] = "ODA produced no valid DXF"
                        failed += 1

    return {"total": len(dwg_jobs), "cached": cached, "converted_ok": converted_ok, "failed": failed}


def _worker_parse_single_dxf_full(job: Dict[str, Any]) -> Dict[str, Any]:
    """Worker function: parse one converted DXF into drawing dict, tolerance cases, and full notes items."""
    dxf_path = job.get("dxf_path") or ""
    clean_bn = job["clean_bn"]
    if not dxf_path or not os.path.isfile(dxf_path):
        return {"ok": False, "clean_bn": clean_bn, "error": job.get("oda_error") or "DXF missing"}
    try:
        parser = DxfParserV3()
        doc, ctx, dims = parser.parse_file(dxf_path, step_path=job.get("step_path") or "")
        _apply_v4_domain_enrichment(ctx, job.get("category") or "OTHER", job["orig_stem"], job["part_no"])
        msp = doc.modelspace()
        infer2d = Geometry2DInferV3(msp, ctx, dims=dims)
        notes_items = extract_dxf_notes_items(doc=doc)

        is_retrievable_domain = ctx.drawing_domain in ("CORE_MECHANICAL", "ASSEMBLY_MODULE")
        cases: List[Dict[str, Any]] = []
        elig_cnt = 0
        for d_idx, dim in enumerate(dims):
            has_tol = (dim.tol_mode != "NONE") and (not dim.is_reference)
            if (not has_tol) and (not is_retrievable_domain):
                continue
            inf = infer2d.infer_dimension(dim, all_dims=dims)
            conf = float(inf["confidence"])
            if not is_retrievable_domain:
                tier = f"EXCLUDED_{ctx.drawing_domain}"
                elig = False
            elif conf >= 0.80:
                tier = "AUTO_2D_HIGH"
                elig = has_tol
            elif conf >= 0.65:
                tier = "AUTO_2D_MEDIUM"
                elig = has_tol
            else:
                tier = "UNRESOLVED_LOW"
                elig = False
            if elig:
                elig_cnt += 1
            cases.append(
                {
                    "case_id": _make_case_id(clean_bn, dim.entity_handle, d_idx, dim.nominal_value),
                    "drawing_file": clean_bn,
                    "entity_handle": dim.entity_handle,
                    "dim_type": dim.dim_type,
                    "dimension_category": dim.dimension_category,
                    "nominal_value": dim.nominal_value,
                    "prefix": dim.prefix,
                    "pattern_count": dim.pattern_count,
                    "raw_text": dim.raw_text,
                    "is_reference": dim.is_reference,
                    "is_critical_cpk": dim.is_critical_cpk,
                    "cpk_marker": dim.cpk_marker,
                    "cpk_symbol": getattr(dim, "cpk_symbol", ""),
                    "tol_mode": dim.tol_mode,
                    "fit_class": dim.fit_class,
                    "upper_dev": dim.upper_dev,
                    "lower_dev": dim.lower_dev,
                    "tol_span": dim.tol_span,
                    "tol_source": dim.tol_source,
                    "is_explicit_tol": has_tol,
                    "drawing_domain": ctx.drawing_domain,
                    "part_family": ctx.part_family,
                    "material_process": ctx.material_process,
                    "feature_role": inf["feature_role"],
                    "feature_subtype": inf["feature_subtype"],
                    "view_type": inf.get("view_type", "ORTHO"),
                    "placement_side": inf.get("placement_side"),
                    "clock_angle_deg": inf.get("clock_angle_deg"),
                    "dim_orientation": getattr(dim, "dim_orientation", ""),
                    "decimal_places": getattr(dim, "decimal_places", 2),
                    "evidence_tier": tier,
                    "confidence": conf,
                    "retrieval_eligible": elig,
                    "evidence": list(inf.get("evidence") or []),
                    "aag_match": {},
                    "geometry_2d": inf.get("geometry_2d") or {},
                    "batch_id": job["batch_id"],
                    "scheme_id": "COMPANY_MAIN",
                }
            )

        drawing_dict = {
            "drawing_file": clean_bn,
            "dxf_path": str(Path(dxf_path).resolve()),
            "step_path": job.get("step_path") or "",
            "svg_path": "",
            "part_number": ctx.part_number or job["part_no"] or Path(clean_bn).stem,
            "title_raw": ctx.title_raw,
            "drawing_domain": ctx.drawing_domain,
            "drawing_domain_reason": ctx.drawing_domain_reason,
            "part_family": ctx.part_family,
            "part_family_confidence": ctx.part_family_confidence,
            "material_raw": ctx.material_raw,
            "material_process": ctx.material_process,
            "drawn_by": ctx.drawn_by,
            "has_cpk_notes": ctx.has_cpk_notes,
            "view_count": len(getattr(infer2d, "views", []) or []),
            "dim_count": len(dims),
            "notes_excerpt": ctx.notes_excerpt,
            "process_callouts": list(ctx.process_callouts or []),
            "view_topology": infer2d.get_view_topology(),
            "general_tolerance_table": list(ctx.general_tolerance_table or []),
            "batch_id": job["batch_id"],
            "scheme_id": "COMPANY_MAIN",
            "file_sha256": job["sha256"],
        }
        return {
            "ok": True,
            "clean_bn": clean_bn,
            "drawing": drawing_dict,
            "cases": cases,
            "notes_items": notes_items,
            "is_core": is_core,
            "eligible_cases": elig_cnt,
        }
    except Exception as exc:
        return {"ok": False, "clean_bn": clean_bn, "error": f"{type(exc).__name__}: {exc}"}


def _worker_extract_notes_only(args: Tuple[str, str]) -> Tuple[str, List[Dict[str, Any]], str]:
    """Worker function for fast parallel Notes backfill over existing 3,090 DXF files."""
    drawing_file, dxf_path = args
    if not dxf_path or not os.path.isfile(dxf_path):
        return (drawing_file, [], "FILE_MISSING")
    try:
        items = extract_dxf_notes_items(dxf_path)
        return (drawing_file, items, "")
    except Exception as exc:
        return (drawing_file, [], f"{type(exc).__name__}: {exc}")


def run_stage_ingest_v4_db(
    *,
    source_dir: Path = DEFAULT_SOURCE_DIR,
    staging_dir: Path = DEFAULT_STAGING_DIR,
    main_db: Path = DEFAULT_MAIN_V3_DB,
    v4_db: Path = DEFAULT_V4_DB,
    notes_stats_json: Path = DEFAULT_NOTES_STATS_JSON,
    reset_db: bool = True,
    max_workers: int = 6,
    dwg_batch_id: str = "v4_new_new_data_dwgs_20261219",
    notes_backfill_batch_id: str = "v4_notes_backfill_initial_3090",
    bom_batch_id: str = "v4_bom_corpus_358",
    protected_blind_parts: Optional[Iterable[str]] = None,
    protected_parts_file: Optional[str | Path] = None,
    extra_redact_terms: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Stage 4 + Stage 5:
    1. Copy baseline `v3_historical_tolerances.db` -> isolated `exp_v4_sandbox/v4_historical_tolerances.db`.
    2. Convert & ingest ONLY deduplicated, non-blind, brand-new DWGs with `import_batch_id`.
    3. Backfill full per-item `drawing_notes_items` for ALL existing baseline drawings.
    4. Ingest ALL structured parent-child BOMs (tagging blind hold-out BOMs `is_blind_holdout=1`).
    5. Verify ZERO leakage of blind hold-out models or configured protected blind parts.
    6. Compute and export sanitized `notes_corpus_stats.json`.
    """
    t0 = time.time()
    _assert_safe_paths(source_dir=source_dir, staging_dir=staging_dir, main_db=main_db, v4_db=v4_db)

    manifest_path = staging_dir / "pairing_manifest.json"
    split_path = staging_dir / "blind_holdout_split.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Run manifest stage first: missing {manifest_path}")
    if not split_path.is_file():
        raise FileNotFoundError(f"CRITICAL: Run freeze_blind_split BEFORE DB import: missing {split_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    blind_split = json.loads(split_path.read_text(encoding="utf-8"))

    # Verify main DB integrity before & after
    main_sha_before = _file_sha256(main_db)

    v4_db.parent.mkdir(parents=True, exist_ok=True)
    if reset_db or not v4_db.is_file():
        for ext_wal in ("-wal", "-shm"):
            p_wal = Path(str(v4_db) + ext_wal)
            if p_wal.is_file():
                p_wal.unlink()
        shutil.copy2(main_db, v4_db)
        print(f"[Stage 4] Copied baseline DB -> isolated V4 sandbox DB: {v4_db}", flush=True)

    bom_store = BomAndNotesStoreV4(v4_db)
    hist_store = bom_store.hist_store

    # Load exclusion sets from frozen blind_holdout_split.json + runtime protected blind parts
    protected_parts = load_protected_blind_parts(
        protected_parts_file=protected_parts_file,
        extra_parts=protected_blind_parts,
    )
    excl = blind_split["excluded_from_v4_db"]
    excl_pcs = {c.upper() for c in excl["product_codes"]}
    excl_pnos = {p.upper() for p in excl["part_nos"]} | protected_parts
    excl_shas = {s.lower() for s in excl["dwg_sha256s"]}

    # Existing keys in v4_db (from baseline copy)
    existing_keys, existing_hashes = hist_store.existing_drawing_keys()
    v3_idx = _load_baseline_v3_db_index(main_db)

    # Map non-blind STEP paths for linking to drawings
    step_by_id = {s["entry_id"]: s for s in manifest["steps"]}

    # Filter deduplicated, non-blind, brand-new DWGs
    dwg_jobs: List[Dict[str, Any]] = []
    skipped_dup_manifest = 0
    skipped_blind = 0
    skipped_already_in_db = 0
    seen_clean_bn: Set[str] = set()

    for d in manifest["dwgs"]:
        if d["duplicate_of"] is not None:
            skipped_dup_manifest += 1
            continue

        pc = (d.get("product_code") or "").upper()
        pno = (d.get("part_no") or "").upper()
        rev = (d.get("revision") or "").upper()
        sha = (d.get("sha256") or "").lower()

        # STRICT BLIND HOLD-OUT GATE
        if (pc and pc in excl_pcs) or (pno and pno in excl_pnos) or (sha and sha in excl_shas):
            skipped_blind += 1
            continue

        # Derive clean drawing_file basename consistent with V3 conventions
        orig_stem = Path(d["source_path"]).stem
        if pno and rev:
            clean_bn = f"{pno}-{rev}.dxf"
        elif pno:
            clean_bn = f"{pno}.dxf"
        else:
            safe_s = re.sub(r"[^A-Za-z0-9_\-.]+", "_", orig_stem).strip("_")[:48] or f"DWG_{sha[:10]}"
            clean_bn = f"{safe_s}_{sha[:6]}.dxf"

        # Skip if already present in baseline v3 DB or already queued
        if (
            clean_bn.lower() in existing_keys
            or Path(clean_bn).stem.lower() in existing_keys
            or orig_stem.lower() in existing_keys
            or sha in existing_hashes
            or (pno and rev and (pno, rev) in v3_idx["part_revs"])
            or clean_bn.lower() in seen_clean_bn
        ):
            skipped_already_in_db += 1
            continue

        seen_clean_bn.add(clean_bn.lower())
        # Optional non-blind paired STEP path
        paired_step_path = ""
        for sid in d.get("paired_steps") or []:
            st = step_by_id.get(sid)
            if st and (st.get("product_code") or "").upper() not in excl_pcs and (st.get("part_no") or "").upper() not in excl_pnos:
                paired_step_path = st["source_path"]
                break

        dwg_jobs.append(
            {
                "src_path": d["source_path"],
                "clean_bn": clean_bn,
                "orig_stem": orig_stem,
                "part_no": pno,
                "revision": rev,
                "product_code": pc,
                "category": d["category"],
                "sha256": d["sha256"],
                "step_path": paired_step_path,
                "batch_id": dwg_batch_id,
            }
        )

    print(
        f"[Stage 4] DWG filter summary: selected_new_non_blind={len(dwg_jobs)}, "
        f"skipped_blind={skipped_blind}, skipped_already_in_v3={skipped_already_in_db}, "
        f"skipped_manifest_dups={skipped_dup_manifest}",
        flush=True,
    )

    # Locate ODAFileConverter and convert non-blind new DWGs
    oda_status = detect_oda_converter()
    if not oda_status["available"] and dwg_jobs:
        raise RuntimeError(f"ODAFileConverter not found: {oda_status['message']}")

    dxf_conv_dir = staging_dir / "_dxf_converted"
    oda_report = _batch_convert_dwgs_oda(
        dwg_jobs,
        dxf_conv_dir,
        str(oda_status["path"]),
        bool(oda_status.get("xvfb_available")),
        chunk_size=80,
    )

    # Idempotently clear any previous run of `dwg_batch_id` before inserting
    bom_store.ensure_batch_record(
        dwg_batch_id,
        batch_name="V4 new_new_data Non-Blind DWG Ingestion",
        source_folder=str(dxf_conv_dir),
        notes=f"Non-blind brand-new DWGs from new_new_data (blind hold-out excluded: {len(excl_pcs)} PCs)",
    )
    with bom_store._connect() as conn:
        conn.execute("DELETE FROM drawing_notes_items WHERE batch_id = ?", (dwg_batch_id,))
        conn.execute("DELETE FROM tolerance_cases WHERE batch_id = ?", (dwg_batch_id,))
        conn.execute("DELETE FROM drawings WHERE batch_id = ?", (dwg_batch_id,))

    # Parse converted DXFs in parallel, then write serially to SQLite
    ingested_ok = 0
    core_cnt = 0
    quarantined_cnt = 0
    failed_parse = 0
    new_total_cases = 0
    new_eligible_cases = 0
    new_notes_items_cnt = 0
    parse_errors: List[str] = []

    if dwg_jobs:
        workers = max(1, min(int(max_workers), os.cpu_count() or 4))
        print(f"[Stage 4] Parsing {len(dwg_jobs)} converted DXFs (workers={workers}) ...", flush=True)
        parsed_results: List[Dict[str, Any]] = []
        with ProcessPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_worker_parse_single_dxf_full, job) for job in dwg_jobs]
            for done_i, fut in enumerate(as_completed(futs), start=1):
                parsed_results.append(fut.result())
                if done_i % 100 == 0 or done_i == len(dwg_jobs):
                    print(f"  [Parse new DXFs] {done_i}/{len(dwg_jobs)}", flush=True)

        for res in parsed_results:
            if not res.get("ok"):
                failed_parse += 1
                parse_errors.append(f"{res.get('clean_bn')}: {res.get('error')}")
                continue
            hist_store.upsert_drawing(res["drawing"])
            hist_store.upsert_cases_batch(res["cases"])
            n_notes = bom_store.upsert_drawing_notes(
                res["drawing"]["drawing_file"],
                res["notes_items"],
                batch_id=dwg_batch_id,
            )
            ingested_ok += 1
            if res["is_core"]:
                core_cnt += 1
            else:
                quarantined_cnt += 1
            new_total_cases += len(res["cases"])
            new_eligible_cases += int(res["eligible_cases"])
            new_notes_items_cnt += n_notes

    dwg_batch_summary = {
        "batch_id": dwg_batch_id,
        "oda_report": oda_report,
        "ingested_drawings": ingested_ok,
        "core_drawings": core_cnt,
        "quarantined_drawings": quarantined_cnt,
        "failed_files": failed_parse,
        "skipped_blind": skipped_blind,
        "skipped_already_in_v3": skipped_already_in_db,
        "skipped_manifest_duplicates": skipped_dup_manifest,
        "total_cases": new_total_cases,
        "eligible_cases": new_eligible_cases,
        "notes_items_inserted": new_notes_items_cnt,
        "sample_errors": parse_errors[:20],
    }
    hist_store.update_batch(
        dwg_batch_id,
        status="COMPLETED",
        total_files=len(dwg_jobs),
        ingested_drawings=ingested_ok,
        core_drawings=core_cnt,
        quarantined_drawings=quarantined_cnt,
        skipped_duplicates=skipped_already_in_db + skipped_dup_manifest,
        failed_files=failed_parse,
        total_cases=new_total_cases,
        eligible_cases=new_eligible_cases,
        summary_json=dwg_batch_summary,
    )

    # Backfill full per-item Notes for ALL existing 3,090 baseline drawings
    bom_store.ensure_batch_record(
        notes_backfill_batch_id,
        batch_name="V4 Full Notes Backfill (Existing 3,090 Baseline Drawings)",
        source_folder="INITIAL_CORPUS_DXF_PATHS",
        notes="Backfills drawing_notes_items from existing baseline DXF files on disk",
    )
    with bom_store._connect() as conn:
        baseline_rows = conn.execute(
            """
            SELECT drawing_file, dxf_path
            FROM drawings
            WHERE COALESCE(batch_id, 'INITIAL_CORPUS') = 'INITIAL_CORPUS'
            ORDER BY drawing_file
            """
        ).fetchall()

    backfill_args = [(str(r["drawing_file"]), str(r["dxf_path"] or "")) for r in baseline_rows]
    workers = max(1, min(int(max_workers), os.cpu_count() or 4))
    print(f"[Stage 4] Backfilling full Notes for {len(backfill_args)} baseline drawings (workers={workers}) ...", flush=True)

    backfill_dwgs_with_notes = 0
    backfill_total_items = 0
    backfill_errors = 0
    backfill_results: List[Tuple[str, List[Dict[str, Any]], str]] = []

    with ProcessPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_worker_extract_notes_only, arg) for arg in backfill_args]
        for done_i, fut in enumerate(as_completed(futs), start=1):
            backfill_results.append(fut.result())
            if done_i % 500 == 0 or done_i == len(backfill_args):
                print(f"  [Notes backfill] {done_i}/{len(backfill_args)}", flush=True)

    with bom_store._connect() as conn:
        conn.execute("DELETE FROM drawing_notes_items WHERE batch_id = ?", (notes_backfill_batch_id,))
        for df, items, err in backfill_results:
            if err:
                backfill_errors += 1
                continue
            if items:
                backfill_dwgs_with_notes += 1
                backfill_total_items += bom_store.upsert_drawing_notes(
                    df, items, batch_id=notes_backfill_batch_id, conn=conn
                )

    backfill_summary = {
        "batch_id": notes_backfill_batch_id,
        "baseline_drawings_scanned": len(backfill_args),
        "drawings_with_notes": backfill_dwgs_with_notes,
        "notes_items_inserted": backfill_total_items,
        "errors": backfill_errors,
    }
    hist_store.update_batch(
        notes_backfill_batch_id,
        status="COMPLETED",
        total_files=len(backfill_args),
        summary_json=backfill_summary,
    )

    # Ingest ALL structured BOMs (tagging blind hold-out BOMs with is_blind_holdout=1)
    raw_dir = staging_dir / "raw"
    bom_index_path = _find_bom_index_json(raw_dir)
    if not bom_index_path or not bom_index_path.is_file():
        raise FileNotFoundError(f"Structured BOM index.json not found under {raw_dir}")
    bom_records = json.loads(bom_index_path.read_text(encoding="utf-8"))
    print(f"[Stage 4] Ingesting {len(bom_records)} structured BOMs into {v4_db} ...", flush=True)
    bom_summary = bom_store.ingest_bom_records(
        bom_records,
        batch_id=bom_batch_id,
        batch_name="V4 Structured BOM Corpus",
        source_folder=str(bom_index_path.parent),
        blind_product_codes=excl_pcs,
        blind_part_nos=excl_pnos,
        link_to_drawings=True,
    )

    # Post-import ZERO-LEAKAGE audit on v4_historical_tolerances.db
    with bom_store._connect() as conn:
        all_v4_dwgs = conn.execute("SELECT drawing_file, part_number, file_sha256, batch_id FROM drawings").fetchall()
        leaked_dwgs: List[Dict[str, str]] = []
        for r in all_v4_dwgs:
            df = str(r["drawing_file"] or "")
            pno, _ = extract_part_no_and_rev(df)
            if not pno:
                pno, _ = extract_part_no_and_rev(str(r["part_number"] or ""))
            pc = extract_product_code(pno, allow_head_4=False) if pno else ""
            sha = str(r["file_sha256"] or "").lower()
            reason = ""
            if pno in protected_parts:
                reason = f"LEGACY_BLIND_PART:{pno}"
            elif pno and pno in excl_pnos:
                reason = f"HOLDOUT_PART_NO:{pno}"
            elif pc and pc in excl_pcs:
                reason = f"HOLDOUT_PRODUCT_CODE:{pc}"
            elif sha and sha in excl_shas:
                reason = f"HOLDOUT_SHA256:{sha[:12]}"
            if reason:
                leaked_dwgs.append({"drawing_file": df, "batch_id": str(r["batch_id"]), "reason": reason})

        db_totals = {
            "drawings_total": int(conn.execute("SELECT COUNT(*) FROM drawings").fetchone()[0]),
            "drawings_core": int(conn.execute("SELECT COUNT(*) FROM drawings WHERE drawing_domain = 'CORE_MECHANICAL'").fetchone()[0]),
            "tolerance_cases_total": int(conn.execute("SELECT COUNT(*) FROM tolerance_cases").fetchone()[0]),
            "tolerance_cases_eligible": int(conn.execute("SELECT COUNT(*) FROM tolerance_cases WHERE retrieval_eligible = 1").fetchone()[0]),
            "drawing_notes_items_total": int(conn.execute("SELECT COUNT(*) FROM drawing_notes_items").fetchone()[0]),
            "drawings_with_notes_total": int(conn.execute("SELECT COUNT(DISTINCT drawing_file) FROM drawing_notes_items").fetchone()[0]),
            "bom_documents_total": int(conn.execute("SELECT COUNT(*) FROM bom_documents").fetchone()[0]),
            "bom_documents_non_blind": int(conn.execute("SELECT COUNT(*) FROM bom_documents WHERE is_blind_holdout = 0").fetchone()[0]),
            "bom_documents_blind_tagged": int(conn.execute("SELECT COUNT(*) FROM bom_documents WHERE is_blind_holdout = 1").fetchone()[0]),
            "bom_items_total": int(conn.execute("SELECT COUNT(*) FROM bom_items").fetchone()[0]),
            "bom_assembly_edges_total": int(conn.execute("SELECT COUNT(*) FROM bom_assembly_edges").fetchone()[0]),
            "bom_drawing_links_total": int(conn.execute("SELECT COUNT(*) FROM bom_drawing_links").fetchone()[0]),
        }

    # Verify main DB untouched
    main_sha_after = _file_sha256(main_db)
    if main_sha_before != main_sha_after:
        raise RuntimeError("CRITICAL INVARIANT VIOLATION: main v3 DB checksum changed!")
    if leaked_dwgs:
        raise RuntimeError(f"CRITICAL BLIND LEAKAGE DETECTED ({len(leaked_dwgs)} drawings): {leaked_dwgs[:5]}")

    # Stage 5: Compute sanitized empirical Notes frequency statistics
    print(f"[Stage 5] Computing sanitized Notes corpus statistics -> {notes_stats_json} ...", flush=True)
    notes_stats = bom_store.compute_notes_corpus_stats(
        output_json_path=notes_stats_json,
        extra_redact_terms=extra_redact_terms,
    )

    ingest_report = {
        "schema_version": "v4.db_ingest_report.1.0",
        "generated_at": _utc_iso(),
        "elapsed_sec": round(time.time() - t0, 2),
        "v4_db_path": str(v4_db),
        "notes_stats_json_path": str(notes_stats_json),
        "main_db_untouched_verified": True,
        "blind_leakage_audit": {
            "leaked_drawings_count": len(leaked_dwgs),
            "legacy_blind_protected_verified": True,
            "blind_holdout_excluded_verified": True,
        },
        "new_dwg_batch": dwg_batch_summary,
        "notes_backfill_batch": backfill_summary,
        "bom_batch": bom_summary,
        "v4_db_totals": db_totals,
        "notes_stats_global": notes_stats["global"],
    }
    report_path = staging_dir / "v4_ingest_report.json"
    report_path.write_text(json.dumps(ingest_report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[Stage 4+5 DONE] V4 DB totals: drawings={db_totals['drawings_total']} "
        f"(core={db_totals['drawings_core']}), eligible_cases={db_totals['tolerance_cases_eligible']}, "
        f"notes_items={db_totals['drawing_notes_items_total']} across {db_totals['drawings_with_notes_total']} drawings, "
        f"boms={db_totals['bom_documents_total']} (items={db_totals['bom_items_total']}, links={db_totals['bom_drawing_links_total']}). "
        f"Zero blind leakage verified!",
        flush=True,
    )
    return ingest_report


# =============================================================================
# CLI Entry Point
# =============================================================================

def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="V4 CAD Archive Unpack, Pairing, Blind Split & Sandbox DB Ingest Pipeline")
    ap.add_argument(
        "--stage",
        choices=("all", "unpack", "manifest", "blind_split", "ingest_db", "notes_stats"),
        default="all",
        help="Pipeline stage to run",
    )
    ap.add_argument("--source-dir", type=Path, default=DEFAULT_SOURCE_DIR)
    ap.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    ap.add_argument("--main-db", type=Path, default=DEFAULT_MAIN_V3_DB)
    ap.add_argument("--v4-db", type=Path, default=DEFAULT_V4_DB)
    ap.add_argument("--notes-stats-json", type=Path, default=DEFAULT_NOTES_STATS_JSON)
    ap.add_argument("--protected-parts-file", type=Path, default=None, help="JSON/text file listing legacy blind parts to protect")
    ap.add_argument("--redact-terms", type=str, default="", help="Comma-separated extra terms to redact from exported notes stats")
    ap.add_argument("--no-reset-db", action="store_true", help="Reuse existing v4_db instead of fresh copy from main_db")
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args(argv)

    extra_redacts = [t.strip() for t in re.split(r"[,;]+", args.redact_terms) if t.strip()]

    if args.stage == "notes_stats":
        bom_store = BomAndNotesStoreV4(args.v4_db)
        stats = bom_store.compute_notes_corpus_stats(
            output_json_path=args.notes_stats_json,
            extra_redact_terms=extra_redacts,
        )
        g = stats["global"]
        print(
            f"[Stage 5] Regenerated sanitized notes_corpus_stats -> {args.notes_stats_json} "
            f"(drawings={g['total_drawings']}, with_notes={g['drawings_with_notes']}, items={g['total_note_items']})",
            flush=True,
        )
        return 0

    _assert_safe_paths(
        source_dir=args.source_dir,
        staging_dir=args.staging_dir,
        main_db=args.main_db,
        v4_db=args.v4_db,
    )

    if args.stage in ("all", "unpack"):
        run_stage_unpack(source_dir=args.source_dir, staging_dir=args.staging_dir)
    if args.stage in ("all", "manifest"):
        run_stage_manifest(staging_dir=args.staging_dir, main_db=args.main_db)
    if args.stage in ("all", "blind_split"):
        run_stage_freeze_blind_split(
            staging_dir=args.staging_dir,
            main_db=args.main_db,
            protected_parts_file=args.protected_parts_file,
        )
    if args.stage in ("all", "ingest_db"):
        run_stage_ingest_v4_db(
            source_dir=args.source_dir,
            staging_dir=args.staging_dir,
            main_db=args.main_db,
            v4_db=args.v4_db,
            notes_stats_json=args.notes_stats_json,
            reset_db=not args.no_reset_db,
            max_workers=args.workers,
            protected_parts_file=args.protected_parts_file,
            extra_redact_terms=extra_redacts,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
