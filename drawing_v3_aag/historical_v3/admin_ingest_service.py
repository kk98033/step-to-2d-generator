"""Admin Folder Scanner & Async Batch Ingestion Service for V3 Historical Knowledge Base.

Supports both Windows workstations and Linux production servers:
- Native `.dxf` ingestion requires zero external tools (`ezdxf` + V3 2D/3D pipeline).
- `.dwg` ingestion automatically detects `ODAFileConverter` (Windows `.exe` or Linux binary/AppImage
  with `QT_QPA_PLATFORM=offscreen` / `xvfb-run`) and converts in safe ASCII-staged batches.
- Records every import as an auditable `import_batch` targeting a `corpus_scheme` (e.g. `COMPANY_MAIN`),
  supporting instant duplicate detection and 1-click batch rollback without fragmenting user recommendations.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, List, Optional

from .dxf_parser_v3 import (
    DxfParserV3,
    _DOMAIN_ASSEMBLY_MODULE_TOKENS,
    _DOMAIN_NON_MECHANICAL_TOKENS,
    _DOMAIN_STANDARD_HARDWARE_TOKENS,
    _TITLE_FAMILY_RULES,
)
from .geometry_2d_infer_v3 import Geometry2DInferV3
from .schema_store import HistoricalToleranceStoreV3

CODE_RE = re.compile(r"([0-9][A-Z0-9]{6,11}(?:-[A-Z0-9]{2,4})?)")
MAX_SCAN_PREVIEW = 120

KB_ALLOWED_UPLOAD_EXTS = frozenset({".dxf", ".dwg", ".stp", ".step", ".xlsx", ".xls", ".zip"})
KB_ALLOWED_INNER_EXTS = frozenset({".dxf", ".dwg", ".stp", ".step", ".xlsx", ".xls"})
KB_MAX_SINGLE_FILE_BYTES = 200 * 1024 * 1024
KB_MAX_SUBMISSION_BYTES = 500 * 1024 * 1024
KB_MAX_SUBMISSION_FILES = 300
_SAFE_SUBMISSION_ID_RE = re.compile(r"^sub_[A-Za-z0-9_-]{6,64}$")


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(262144), b""):
            h.update(chunk)
    return h.hexdigest()


def _make_case_id(drawing_file: str, handle: str, idx: int, nominal: float) -> str:
    raw = f"{drawing_file}|{handle}|{idx}|{nominal:.4f}"
    return "V3C_" + hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:14].upper()


def _apply_filename_domain_guard(ctx: Any, orig_stem: str, base_code: str) -> None:
    """Enforce universal 4-tier domain quarantine & part-family refinement from original filename."""
    low = orig_stem.lower()
    if not ctx.title_raw or len(ctx.title_raw.strip()) <= 2:
        prefix = re.split(r"[-_ ]*[0-9][A-Z0-9]{6,}", orig_stem, maxsplit=1)[0].strip("-_ ")
        if prefix:
            ctx.title_raw = prefix

    if any(tok in low for tok in _DOMAIN_NON_MECHANICAL_TOKENS):
        ctx.drawing_domain = "NON_MECHANICAL"
        ctx.drawing_domain_reason = f"檔名隔離非機構件: {orig_stem[:40]}"
        return
    if any(tok in low for tok in _DOMAIN_STANDARD_HARDWARE_TOKENS):
        ctx.drawing_domain = "STANDARD_HARDWARE"
        ctx.drawing_domain_reason = f"檔名隔離標準件: {orig_stem[:40]}"
        return
    if any(tok in low for tok in _DOMAIN_ASSEMBLY_MODULE_TOKENS):
        ctx.drawing_domain = "ASSEMBLY_MODULE"
        ctx.drawing_domain_reason = f"檔名隔離模組/組合件: {orig_stem[:40]}"
        return

    if ctx.part_family in ("GENERAL", "UNKNOWN", ""):
        for fam, toks, conf in _TITLE_FAMILY_RULES:
            if fam == "ASSEMBLY":
                continue
            if any(tok in low for tok in toks):
                ctx.part_family = fam
                ctx.part_family_confidence = round(min(0.85, conf), 2)
                break
        if ctx.part_family in ("GENERAL", "UNKNOWN", ""):
            if base_code.endswith("5000H"):
                ctx.part_family = "BLADE_IMPELLER"
                ctx.part_family_confidence = 0.85
            elif base_code.endswith("6000H") or base_code.endswith("3010H"):
                ctx.part_family = "CASING"
                ctx.part_family_confidence = 0.85
            elif base_code.endswith(("1060H", "1061H", "8000H")):
                ctx.part_family = "COVER"
                ctx.part_family_confidence = 0.85
            elif base_code.startswith("1H"):
                ctx.part_family = "HEATSINK"
                ctx.part_family_confidence = 0.85

    if ctx.drawing_domain in ("UNKNOWN", "") and ctx.part_family not in ("GENERAL", "UNKNOWN", "", "ASSEMBLY"):
        ctx.drawing_domain = "CORE_MECHANICAL"
        ctx.drawing_domain_reason = f"檔名/料號識別核心機構零件族群 {ctx.part_family}"


def detect_oda_converter(configured_path: str = "") -> Dict[str, Any]:
    """Detect ODAFileConverter across Windows and Linux installations."""
    candidates: List[Path] = []
    if configured_path.strip():
        candidates.append(Path(configured_path.strip()).expanduser())
    env_oda = os.environ.get("CAD_ODA_CONVERTER_PATH", "").strip()
    if env_oda:
        candidates.append(Path(env_oda).expanduser())

    which_hit = shutil.which("ODAFileConverter")
    if which_hit:
        candidates.append(Path(which_hit))

    if os.name == "nt":
        for pf in (Path(r"C:\Program Files\ODA"), Path(r"C:\Program Files (x86)\ODA")):
            if pf.is_dir():
                for exe in sorted(pf.glob("ODAFileConverter*/ODAFileConverter.exe"), reverse=True):
                    candidates.append(exe)
    else:
        home = Path.home()
        for p in (
            Path("/usr/bin/ODAFileConverter"),
            Path("/usr/local/bin/ODAFileConverter"),
            home / "drawbridge-tools" / "ODAFileConverter",
            home / "drawbridge-tools" / "ODAFileConverter.AppImage",
            home / ".local" / "bin" / "ODAFileConverter",
        ):
            candidates.append(p)
        tools_dir = home / "drawbridge-tools"
        if tools_dir.is_dir():
            for hit in sorted(tools_dir.glob("ODAFileConverter*"), reverse=True):
                if hit.is_file():
                    candidates.append(hit)

    for cand in candidates:
        try:
            if cand.is_file():
                xvfb = shutil.which("xvfb-run") if os.name != "nt" else None
                return {
                    "available": True,
                    "path": str(cand.resolve()),
                    "xvfb_available": bool(xvfb),
                    "message": f"已偵測到 ODAFileConverter（{cand.name}），支援 .dwg 與 .dxf 全自動匯入。",
                }
        except OSError:
            continue

    return {
        "available": False,
        "path": "",
        "xvfb_available": bool(shutil.which("xvfb-run")) if os.name != "nt" else False,
        "message": (
            "未偵測到 ODAFileConverter：目前可直接匯入 .dxf 檔案；"
            "若需直接匯入 .dwg，請於伺服器安裝 ODAFileConverter 並於上方指定執行檔路徑。"
        ),
    }


class V3KnowledgeBaseAdminService:
    """Thread-safe folder scanner & background batch ingestion manager."""

    def __init__(
        self,
        store: HistoricalToleranceStoreV3,
        *,
        default_inbox_dir: Path,
        default_dxf_archive_dir: Path,
        on_dxf_updated: Optional[Callable[[], None]] = None,
    ) -> None:
        self.store = store
        self.config_path = self.store.db_path.parent / "kb_ingest_config.json"
        self.default_inbox_dir = Path(default_inbox_dir)
        self.default_dxf_archive_dir = Path(default_dxf_archive_dir)
        self.on_dxf_updated = on_dxf_updated
        self._lock = threading.RLock()
        self._job_state: Dict[str, Any] = {
            "status": "idle",
            "job_id": None,
            "batch_id": None,
            "stage": "",
            "current": 0,
            "total": 0,
            "message": "尚無執行中的匯入作業",
            "logs": [],
            "result": None,
        }

    def get_config(self) -> Dict[str, Any]:
        saved: Dict[str, Any] = {}
        if self.config_path.is_file():
            try:
                saved = json.loads(self.config_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                saved = {}
        inbox = str(saved.get("inbox_folder") or self.default_inbox_dir)
        archive = str(saved.get("dxf_archive_folder") or self.default_dxf_archive_dir)
        oda_override = str(saved.get("oda_converter_path") or "")
        return {
            "inbox_folder": inbox,
            "dxf_archive_folder": archive,
            "oda_converter_path": oda_override,
            "oda_status": detect_oda_converter(oda_override),
        }

    def update_config(
        self,
        *,
        inbox_folder: Optional[str] = None,
        dxf_archive_folder: Optional[str] = None,
        oda_converter_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        cur = self.get_config()
        next_cfg = {
            "inbox_folder": str(inbox_folder).strip() if inbox_folder is not None else cur["inbox_folder"],
            "dxf_archive_folder": str(dxf_archive_folder).strip() if dxf_archive_folder is not None else cur["dxf_archive_folder"],
            "oda_converter_path": str(oda_converter_path).strip() if oda_converter_path is not None else cur["oda_converter_path"],
        }
        if next_cfg["inbox_folder"]:
            Path(next_cfg["inbox_folder"]).expanduser().mkdir(parents=True, exist_ok=True)
        if next_cfg["dxf_archive_folder"]:
            Path(next_cfg["dxf_archive_folder"]).expanduser().mkdir(parents=True, exist_ok=True)
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(json.dumps(next_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        return self.get_config()

    def _discover_files(self, folder: Path) -> Dict[str, Any]:
        dxf_files: List[Path] = []
        dwg_files: List[Path] = []
        step_files: List[Path] = []
        bom_files: List[Path] = []
        step_by_stem: Dict[str, Path] = {}
        for fp in sorted(folder.rglob("*")):
            if not fp.is_file():
                continue
            if any(
                part.startswith(".") or part.startswith("~$") or part in ("__pycache__", "__MACOSX")
                for part in fp.relative_to(folder).parts
            ):
                continue
            ext = fp.suffix.lower()
            if ext == ".dxf":
                dxf_files.append(fp)
            elif ext == ".dwg":
                dwg_files.append(fp)
            elif ext in (".stp", ".step"):
                step_files.append(fp)
                step_by_stem.setdefault(fp.stem.lower(), fp)
                m = CODE_RE.search(fp.stem.upper())
                if m:
                    step_by_stem.setdefault(m.group(1).lower(), fp)
            elif ext in (".xlsx", ".xls"):
                bom_files.append(fp)
        return {
            "dxf": dxf_files,
            "dwg": dwg_files,
            "steps": step_by_stem,
            "step_files": step_files,
            "bom_files": bom_files,
        }

    @staticmethod
    def _derive_code(fp: Path, root: Path) -> tuple[str, str, str]:
        m = CODE_RE.search(fp.stem.upper())
        if m:
            code = m.group(1).upper()
        else:
            rel = fp.relative_to(root).as_posix()
            safe = re.sub(r"[^A-Za-z0-9._-]+", "_", fp.stem).strip("_")[:36]
            if not safe:
                safe = "DWG_" + hashlib.md5(rel.encode("utf-8", errors="ignore")).hexdigest()[:8].upper()
            code = safe
        base = code.split("-")[0]
        clean_bn = f"{code}.dxf"
        return code, base, clean_bn

    def scan_folder(self, folder_path: Optional[str] = None) -> Dict[str, Any]:
        cfg = self.get_config()
        target_str = (folder_path or cfg["inbox_folder"]).strip()
        target = Path(target_str).expanduser()
        if not target.exists():
            return {
                "folder": str(target),
                "exists": False,
                "oda_status": cfg["oda_status"],
                "new_dxf_count": 0,
                "new_dwg_count": 0,
                "already_ingested_count": 0,
                "paired_step_count": 0,
                "step_count": 0,
                "bom_count": 0,
                "total_cad_files": 0,
                "files": [],
                "step_files": [],
                "bom_files": [],
                "message": f"目錄不存在：{target}（可先按「儲存設定」自動建立，或確認伺服器路徑）",
            }
        if not target.is_dir():
            raise ValueError(f"指定路徑不是資料夾：{target}")

        disc = self._discover_files(target)
        existing_keys, _existing_hashes = self.store.existing_drawing_keys()
        oda_ok = bool(cfg["oda_status"]["available"])

        new_dxf = 0
        new_dwg = 0
        already = 0
        paired_steps = 0
        seen_in_scan: set[str] = set()
        preview: List[Dict[str, Any]] = []

        for kind, flist in (("dxf", disc["dxf"]), ("dwg", disc["dwg"])):
            for fp in flist:
                code, _base, clean_bn = self._derive_code(fp, target)
                is_dup = (
                    clean_bn.lower() in existing_keys
                    or code.lower() in existing_keys
                    or fp.name.lower() in existing_keys
                    or clean_bn.lower() in seen_in_scan
                )
                step_hit = disc["steps"].get(fp.stem.lower()) or disc["steps"].get(code.lower())
                if step_hit:
                    paired_steps += 1
                if is_dup:
                    already += 1
                    st = "ALREADY_IMPORTED"
                else:
                    seen_in_scan.add(clean_bn.lower())
                    if kind == "dxf":
                        new_dxf += 1
                        st = "NEW_DXF"
                    else:
                        new_dwg += 1
                        st = "NEW_DWG" if oda_ok else "NEEDS_ODA"
                if len(preview) < MAX_SCAN_PREVIEW:
                    preview.append(
                        {
                            "relative_path": fp.relative_to(target).as_posix(),
                            "filename": fp.name,
                            "ext": kind.upper(),
                            "derived_code": code,
                            "bytes": fp.stat().st_size,
                            "has_step": bool(step_hit),
                            "status": st,
                        }
                    )

        step_preview = [
            {
                "relative_path": sp.relative_to(target).as_posix(),
                "filename": sp.name,
                "bytes": sp.stat().st_size,
            }
            for sp in disc["step_files"][:MAX_SCAN_PREVIEW]
        ]
        bom_preview = [
            {
                "relative_path": bp.relative_to(target).as_posix(),
                "filename": bp.name,
                "bytes": bp.stat().st_size,
            }
            for bp in disc["bom_files"][:MAX_SCAN_PREVIEW]
        ]
        return {
            "folder": str(target.resolve()),
            "exists": True,
            "oda_status": cfg["oda_status"],
            "new_dxf_count": new_dxf,
            "new_dwg_count": new_dwg,
            "already_ingested_count": already,
            "paired_step_count": paired_steps,
            "step_count": len(disc["step_files"]),
            "bom_count": len(disc["bom_files"]),
            "total_cad_files": len(disc["dxf"]) + len(disc["dwg"]),
            "files": preview,
            "step_files": step_preview,
            "bom_files": bom_preview,
            "preview_truncated": (len(disc["dxf"]) + len(disc["dwg"])) > MAX_SCAN_PREVIEW,
        }

    def get_job_status(self) -> Dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._job_state, ensure_ascii=False))

    def _log(self, msg: str, **updates: Any) -> None:
        with self._lock:
            self._job_state.update(updates)
            logs: List[str] = list(self._job_state.get("logs") or [])
            logs.append(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")
            self._job_state["logs"] = logs[-80:]
            self._job_state["message"] = msg

    def start_ingest_job(
        self,
        *,
        folder_path: Optional[str] = None,
        batch_name: str = "",
        scheme_id: str = "COMPANY_MAIN",
        skip_duplicates: bool = True,
        notes: str = "",
        imported_by: str = "admin",
        on_job_finished: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        cfg = self.get_config()
        target = Path((folder_path or cfg["inbox_folder"]).strip()).expanduser()
        if not target.is_dir():
            raise ValueError(f"匯入資料夾不存在：{target}")

        with self._lock:
            if self._job_state.get("status") == "running":
                raise RuntimeError("目前已有匯入作業執行中，請等待完成後再啟動下一批。")
            job_id = f"kbjob_{uuid.uuid4().hex[:8]}"
            self._job_state = {
                "status": "running",
                "job_id": job_id,
                "batch_id": None,
                "stage": "SCANNING",
                "current": 0,
                "total": 0,
                "message": f"正在掃描資料夾 {target} ...",
                "logs": [f"[{datetime.now().strftime('%H:%M:%S')}] 啟動批次匯入：{batch_name or target.name}"],
                "result": None,
            }

        t = threading.Thread(
            target=self._run_ingest_worker,
            kwargs={
                "target": target.resolve(),
                "dxf_archive_dir": Path(cfg["dxf_archive_folder"]).expanduser().resolve(),
                "oda_status": cfg["oda_status"],
                "batch_name": batch_name.strip() or f"匯入_{datetime.now().strftime('%Y-%m-%d_%H%M')}",
                "scheme_id": scheme_id or "COMPANY_MAIN",
                "skip_duplicates": bool(skip_duplicates),
                "notes": notes,
                "imported_by": imported_by,
                "on_job_finished": on_job_finished,
            },
            daemon=True,
            name=f"v3-kb-ingest-{job_id}",
        )
        t.start()
        return self.get_job_status()

    def _convert_dwgs_with_oda(
        self,
        dwg_items: List[Dict[str, Any]],
        oda_path: str,
        xvfb_available: bool,
        tmp_root: Path,
    ) -> List[Dict[str, Any]]:
        converted: List[Dict[str, Any]] = []
        batch_size = 100
        for b_idx in range(0, len(dwg_items), batch_size):
            chunk = dwg_items[b_idx : b_idx + batch_size]
            in_dir = tmp_root / f"oda_in_{b_idx}"
            out_dir = tmp_root / f"oda_out_{b_idx}"
            in_dir.mkdir(parents=True, exist_ok=True)
            out_dir.mkdir(parents=True, exist_ok=True)

            key_map: Dict[str, Dict[str, Any]] = {}
            for i, it in enumerate(chunk):
                safe_name = f"D{i:04d}.dwg"
                shutil.copy2(it["src_path"], in_dir / safe_name)
                key_map[f"D{i:04d}"] = it

            cmd = [oda_path, str(in_dir), str(out_dir), "ACAD2018", "DXF", "0", "1", "*.dwg"]
            env = dict(os.environ)
            if os.name != "nt":
                if xvfb_available:
                    cmd = ["xvfb-run", "-a", *cmd]
                else:
                    env.setdefault("QT_QPA_PLATFORM", "offscreen")

            self._log(f"ODA 轉檔中（第 {b_idx + 1}~{b_idx + len(chunk)} / {len(dwg_items)} 份 .dwg）...", stage="ODA_CONVERT")
            subprocess.run(cmd, check=False, timeout=600, env=env, capture_output=True)

            for stem, it in key_map.items():
                out_dxf = out_dir / f"{stem}.dxf"
                if out_dxf.is_file() and out_dxf.stat().st_size > 100:
                    converted.append({**it, "dxf_ready": out_dxf})
                else:
                    converted.append({**it, "dxf_ready": None, "error": "ODA 轉檔未產出有效 DXF"})
        return converted

    def _run_ingest_worker(
        self,
        *,
        target: Path,
        dxf_archive_dir: Path,
        oda_status: Dict[str, Any],
        batch_name: str,
        scheme_id: str,
        skip_duplicates: bool,
        notes: str,
        imported_by: str,
        on_job_finished: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ) -> None:
        batch_id: Optional[str] = None
        try:
            dxf_archive_dir.mkdir(parents=True, exist_ok=True)
            disc = self._discover_files(target)
            existing_keys, existing_hashes = self.store.existing_drawing_keys()
            oda_ok = bool(oda_status.get("available"))

            # Archive uploaded 3D STEP reference models permanently alongside dxf_reference
            step_archive_dir = dxf_archive_dir.parent / "step_reference"
            archived_steps_map: Dict[str, Path] = {}
            archived_step_count = 0
            if disc["step_files"]:
                step_archive_dir.mkdir(parents=True, exist_ok=True)
                for sp in disc["step_files"]:
                    try:
                        dst_sp = step_archive_dir / sp.name
                        if dst_sp.resolve() != sp.resolve():
                            shutil.copy2(sp, dst_sp)
                        archived_steps_map[str(sp.resolve())] = dst_sp.resolve()
                        archived_step_count += 1
                    except OSError:
                        pass

            dxf_queue: List[Dict[str, Any]] = []
            dwg_queue: List[Dict[str, Any]] = []
            skipped_dup = 0
            skipped_no_oda = 0
            seen_codes: set[str] = set()

            for kind, flist in (("dxf", disc["dxf"]), ("dwg", disc["dwg"])):
                for fp in flist:
                    code, base, clean_bn = self._derive_code(fp, target)
                    sha = _file_sha256(fp)
                    is_dup = (
                        clean_bn.lower() in existing_keys
                        or code.lower() in existing_keys
                        or fp.name.lower() in existing_keys
                        or sha.lower() in existing_hashes
                        or clean_bn.lower() in seen_codes
                    )
                    if skip_duplicates and is_dup:
                        skipped_dup += 1
                        continue
                    seen_codes.add(clean_bn.lower())
                    step_hit = disc["steps"].get(fp.stem.lower()) or disc["steps"].get(code.lower())
                    rec = {
                        "src_path": fp,
                        "code": code,
                        "base": base,
                        "clean_bn": clean_bn,
                        "orig_stem": fp.stem,
                        "sha256": sha,
                        "step_path": str(step_hit.resolve()) if step_hit else "",
                    }
                    if kind == "dxf":
                        dxf_queue.append({**rec, "dxf_ready": fp})
                    elif oda_ok:
                        dwg_queue.append(rec)
                    else:
                        skipped_no_oda += 1

            total_work = len(dxf_queue) + len(dwg_queue)
            batch_rec = self.store.create_batch(
                batch_name=batch_name,
                scheme_id=scheme_id,
                source_folder=str(target),
                imported_by=imported_by,
                total_files=total_work,
                notes=notes,
            )
            batch_id = batch_rec["batch_id"]
            self._log(
                f"建立批次 {batch_id}：待解析 {total_work} 份（DXF {len(dxf_queue)} / DWG {len(dwg_queue)}，略過重複 {skipped_dup}）",
                batch_id=batch_id,
                total=total_work,
                current=0,
                stage="PARSING",
            )

            ingested_ok = 0
            core_cnt = 0
            quarantined_cnt = 0
            failed_cnt = 0
            total_cases = 0
            eligible_cases = 0
            errors: List[str] = []

            with tempfile.TemporaryDirectory(prefix="v3_kb_ingest_", ignore_cleanup_errors=True) as tmp_str:
                ready_items = list(dxf_queue)
                if dwg_queue:
                    ready_items.extend(
                        self._convert_dwgs_with_oda(
                            dwg_queue,
                            str(oda_status["path"]),
                            bool(oda_status.get("xvfb_available")),
                            Path(tmp_str),
                        )
                    )

                parser = DxfParserV3()
                for idx_f, item in enumerate(ready_items, start=1):
                    clean_bn = item["clean_bn"]
                    dxf_ready: Optional[Path] = item.get("dxf_ready")
                    if not dxf_ready or not dxf_ready.is_file():
                        failed_cnt += 1
                        errors.append(f"{clean_bn}: {item.get('error') or '檔案不可讀'}")
                        self._log(f"[{idx_f}/{total_work}] 失敗：{clean_bn}", current=idx_f)
                        continue

                    try:
                        # Archive DXF permanently so reference preview SVG works immediately
                        archived_dxf = dxf_archive_dir / clean_bn
                        if archived_dxf.resolve() != dxf_ready.resolve():
                            shutil.copy2(dxf_ready, archived_dxf)

                        step_path_str = str(item.get("step_path") or "")
                        if step_path_str:
                            resolved_sp = str(Path(step_path_str).resolve())
                            if resolved_sp in archived_steps_map:
                                step_path_str = str(archived_steps_map[resolved_sp])

                        doc, ctx, dims = parser.parse_file(str(archived_dxf), step_path=step_path_str)
                        _apply_filename_domain_guard(ctx, item["orig_stem"], item["base"])
                        msp = doc.modelspace()
                        infer2d = Geometry2DInferV3(msp, ctx, dims=dims)

                        is_core = ctx.drawing_domain == "CORE_MECHANICAL"
                        drawing_cases: List[Dict[str, Any]] = []
                        dwg_elig = 0
                        for d_idx, dim in enumerate(dims):
                            has_tol = (dim.tol_mode != "NONE") and (not dim.is_reference)
                            if (not has_tol) and (not is_core):
                                continue
                            inf = infer2d.infer_dimension(dim, all_dims=dims)
                            conf = float(inf["confidence"])
                            if not is_core:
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

                            drawing_cases.append(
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
                                    "batch_id": batch_id,
                                    "scheme_id": scheme_id,
                                }
                            )
                            if elig:
                                dwg_elig += 1

                        self.store.upsert_drawing(
                            {
                                "drawing_file": clean_bn,
                                "dxf_path": str(archived_dxf.resolve()),
                                "step_path": step_path_str,
                                "svg_path": "",
                                "part_number": ctx.part_number or item["code"],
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
                                "batch_id": batch_id,
                                "scheme_id": scheme_id,
                                "file_sha256": item["sha256"],
                            }
                        )
                        self.store.upsert_cases_batch(drawing_cases)

                        ingested_ok += 1
                        if is_core:
                            core_cnt += 1
                        else:
                            quarantined_cnt += 1
                        total_cases += len(drawing_cases)
                        eligible_cases += dwg_elig
                        if idx_f % 5 == 0 or idx_f == total_work:
                            self._log(
                                f"解析進度 {idx_f}/{total_work}（核心 {core_cnt} 張 / 隔離 {quarantined_cnt} 張 / 有效公差 {eligible_cases} 筆）",
                                current=idx_f,
                            )
                    except Exception as exc:
                        failed_cnt += 1
                        errors.append(f"{clean_bn}: {type(exc).__name__}: {exc}")
                        self._log(f"[{idx_f}/{total_work}] 解析錯誤 {clean_bn}: {exc}", current=idx_f)

            summary = {
                "batch_id": batch_id,
                "ingested_drawings": ingested_ok,
                "core_drawings": core_cnt,
                "quarantined_drawings": quarantined_cnt,
                "skipped_duplicates": skipped_dup,
                "skipped_without_oda": skipped_no_oda,
                "failed_files": failed_cnt,
                "archived_steps": archived_step_count,
                "total_cases": total_cases,
                "eligible_cases": eligible_cases,
                "errors": errors[:30],
            }
            self.store.update_batch(
                batch_id,
                status="COMPLETED",
                ingested_drawings=ingested_ok,
                core_drawings=core_cnt,
                quarantined_drawings=quarantined_cnt,
                skipped_duplicates=skipped_dup,
                failed_files=failed_cnt,
                total_cases=total_cases,
                eligible_cases=eligible_cases,
                summary_json=summary,
            )
            if self.on_dxf_updated:
                try:
                    self.on_dxf_updated()
                except Exception:
                    pass
            self._log(
                f"批次匯入完成：成功 {ingested_ok} 張（核心 {core_cnt} / 隔離 {quarantined_cnt}），"
                f"封存 3D STEP {archived_step_count} 份，新增 {eligible_cases} 筆可推薦顯式公差。",
                status="completed",
                stage="DONE",
                current=total_work,
                result=summary,
            )
            if on_job_finished:
                try:
                    on_job_finished("completed", summary)
                except Exception:
                    pass
        except Exception as exc:
            if batch_id:
                try:
                    self.store.update_batch(batch_id, status="FAILED", summary_json={"error": str(exc)})
                except Exception:
                    pass
            self._log(f"批次匯入發生異常：{type(exc).__name__}: {exc}", status="error", stage="FAILED")
            if on_job_finished:
                try:
                    on_job_finished("error", {"error": str(exc), "batch_id": batch_id})
                except Exception:
                    pass


def _sanitize_rel_path(raw_name: str) -> str:
    """Return a safe relative POSIX path with no traversal, drive prefix, or control chars."""
    cleaned = str(raw_name or "").replace("\\", "/").strip()
    parts: List[str] = []
    for part in PurePosixPath(cleaned).parts:
        if part in ("", "/", ".", ".."):
            continue
        if ":" in part:
            part = part.split(":")[-1]
        safe = re.sub(r"[\x00-\x1f<>:\"|?*]+", "_", part).strip()
        if safe and safe not in (".", ".."):
            parts.append(safe)
    if not parts:
        return f"upload_{uuid.uuid4().hex[:8]}"
    return "/".join(parts)


class KbStagingManager:
    """Thread-safe staged web-upload queue for company 2D drawings, 3D STEP models, and BOMs.

    Stores each submission under `<staging_root>/<submission_id>/files/` plus `manifest.json`.
    Engineers can upload freely into staging without risking corruption of `v5_historical_tolerances.db`;
    Admins review pre-flight scan reports and approve 1-click ingest (with full batch rollback support).
    """

    def __init__(self, staging_root: Path) -> None:
        self.staging_root = Path(staging_root)
        self.staging_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _sub_dir(self, submission_id: str) -> Path:
        sid = str(submission_id or "").strip()
        if not _SAFE_SUBMISSION_ID_RE.match(sid):
            raise ValueError(f"無效的投稿編號：{sid}")
        target = (self.staging_root / sid).resolve()
        root_res = self.staging_root.resolve()
        if root_res not in target.parents:
            raise ValueError("非法投稿路徑")
        return target

    def _read_manifest(self, sub_dir: Path) -> Optional[Dict[str, Any]]:
        mf = sub_dir / "manifest.json"
        if not mf.is_file():
            return None
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, json.JSONDecodeError):
            return None

    def _write_manifest(self, sub_dir: Path, data: Dict[str, Any]) -> None:
        mf = sub_dir / "manifest.json"
        tmp = mf.with_suffix(f".{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(tmp), str(mf))

    def _build_scan_summary(self, files_dir: Path, kb_service: V3KnowledgeBaseAdminService) -> Dict[str, Any]:
        scan = kb_service.scan_folder(folder_path=str(files_dir))
        return {
            "new_dxf_count": int(scan.get("new_dxf_count") or 0),
            "new_dwg_count": int(scan.get("new_dwg_count") or 0),
            "already_ingested_count": int(scan.get("already_ingested_count") or 0),
            "paired_step_count": int(scan.get("paired_step_count") or 0),
            "step_count": int(scan.get("step_count") or 0),
            "bom_count": int(scan.get("bom_count") or 0),
            "total_cad_files": int(scan.get("total_cad_files") or 0),
            "oda_available": bool((scan.get("oda_status") or {}).get("available")),
            "oda_message": str((scan.get("oda_status") or {}).get("message") or ""),
            "files": list(scan.get("files") or []),
            "step_files": list(scan.get("step_files") or []),
            "bom_files": list(scan.get("bom_files") or []),
            "preview_truncated": bool(scan.get("preview_truncated", False)),
        }

    def create_submission_from_uploads(
        self,
        uploaded_items: List[tuple[str, bytes]],
        *,
        title: str,
        notes: str,
        submitted_by_id: str,
        submitted_by_email: str,
        submitted_by_name: str,
        submitted_by_role: str,
        kb_service: V3KnowledgeBaseAdminService,
        target_scopes: Optional[List[str]] = None,
        customer_ids: Optional[List[str]] = None,
        customer_names: Optional[List[str]] = None,
        initial_status: str = "PENDING_REVIEW",
    ) -> Dict[str, Any]:
        if not uploaded_items:
            raise ValueError("請至少上傳 1 個檔案（支援 .dxf / .dwg / .stp / .step / .xlsx / .xls / .zip）")

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        sub_id = f"sub_{stamp}_{uuid.uuid4().hex[:6]}"
        sub_dir = self.staging_root / sub_id
        files_dir = sub_dir / "files"
        files_dir.mkdir(parents=True, exist_ok=True)

        total_bytes = 0
        saved_count = 0
        ignored_files: List[str] = []
        zip_count = 0

        try:
            files_root_res = files_dir.resolve()
            for raw_name, payload in uploaded_items:
                if len(payload) > KB_MAX_SINGLE_FILE_BYTES:
                    raise ValueError(f"檔案過大（上限 {KB_MAX_SINGLE_FILE_BYTES // (1024 * 1024)} MB）：{raw_name}")
                safe_rel = _sanitize_rel_path(raw_name)
                ext = Path(safe_rel).suffix.lower()
                if ext not in KB_ALLOWED_UPLOAD_EXTS:
                    ignored_files.append(f"{Path(safe_rel).name}（不支援的副檔名）")
                    continue

                if ext == ".zip":
                    zip_count += 1
                    tmp_zip = sub_dir / f"_in_{zip_count}.zip"
                    tmp_zip.write_bytes(payload)
                    try:
                        with zipfile.ZipFile(tmp_zip, "r") as zf:
                            for info in zf.infolist():
                                if info.is_dir():
                                    continue
                                member_name = info.filename
                                if (
                                    "__MACOSX" in member_name
                                    or Path(member_name).name.startswith(".")
                                    or Path(member_name).name.startswith("~$")
                                ):
                                    continue
                                inner_rel = _sanitize_rel_path(member_name)
                                inner_ext = Path(inner_rel).suffix.lower()
                                if inner_ext not in KB_ALLOWED_INNER_EXTS:
                                    ignored_files.append(f"{Path(inner_rel).name}（ZIP 內略過）")
                                    continue
                                if saved_count >= KB_MAX_SUBMISSION_FILES:
                                    raise ValueError(f"單次投稿最多支援 {KB_MAX_SUBMISSION_FILES} 個檔案")
                                if info.file_size > KB_MAX_SINGLE_FILE_BYTES:
                                    raise ValueError(f"ZIP 內單一檔案過大：{Path(inner_rel).name}")
                                dst = (files_dir / inner_rel).resolve()
                                if files_root_res not in dst.parents:
                                    raise ValueError(f"偵測到非法 ZIP 路徑：{member_name}")
                                dst.parent.mkdir(parents=True, exist_ok=True)
                                with zf.open(info, "r") as src_f, dst.open("wb") as out_f:
                                    while True:
                                        chunk = src_f.read(262144)
                                        if not chunk:
                                            break
                                        total_bytes += len(chunk)
                                        if total_bytes > KB_MAX_SUBMISSION_BYTES:
                                            raise ValueError(
                                                f"單次投稿總容量超過上限（{KB_MAX_SUBMISSION_BYTES // (1024 * 1024)} MB）"
                                            )
                                        out_f.write(chunk)
                                saved_count += 1
                    except zipfile.BadZipFile as exc:
                        raise ValueError(f"ZIP 壓縮檔損毀或格式錯誤：{Path(safe_rel).name}") from exc
                    finally:
                        tmp_zip.unlink(missing_ok=True)
                else:
                    if saved_count >= KB_MAX_SUBMISSION_FILES:
                        raise ValueError(f"單次投稿最多支援 {KB_MAX_SUBMISSION_FILES} 個檔案")
                    total_bytes += len(payload)
                    if total_bytes > KB_MAX_SUBMISSION_BYTES:
                        raise ValueError(
                            f"單次投稿總容量超過上限（{KB_MAX_SUBMISSION_BYTES // (1024 * 1024)} MB）"
                        )
                    dst = (files_dir / safe_rel).resolve()
                    if files_root_res not in dst.parents:
                        raise ValueError(f"非法檔名路徑：{raw_name}")
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(payload)
                    saved_count += 1

            if saved_count == 0:
                raise ValueError(
                    "沒有找到任何可入庫的支援檔案（請上傳 .dxf / .dwg / .stp / .step / .xlsx / .xls 或包含上述檔案的 .zip）"
                )

            scan_summary = self._build_scan_summary(files_dir, kb_service)
            clean_title = title.strip() or f"參考資料上傳_{datetime.now().strftime('%Y%m%d_%H%M')}"
            eff_scopes = list(target_scopes or ["company"])
            manifest: Dict[str, Any] = {
                "submission_id": sub_id,
                "title": clean_title,
                "notes": notes.strip(),
                "submitted_by_id": submitted_by_id,
                "submitted_by_email": submitted_by_email,
                "submitted_by_name": submitted_by_name,
                "submitted_by_role": submitted_by_role,
                "created_at": _utc_iso(),
                "status": initial_status,
                "target_scopes": eff_scopes,
                "customer_ids": list(customer_ids or []),
                "customer_names": list(customer_names or []),
                "private_ingest_result": None,
                "reviewed_by": None,
                "reviewed_at": None,
                "review_notes": "",
                "batch_id": None,
                "ingest_result": None,
                "bom_results": [],
                "saved_file_count": saved_count,
                "total_bytes": total_bytes,
                "ignored_files": ignored_files[:40],
                "ignored_count": len(ignored_files),
                "scan_summary": scan_summary,
            }
            with self._lock:
                self._write_manifest(sub_dir, manifest)
            return manifest
        except Exception:
            shutil.rmtree(sub_dir, ignore_errors=True)
            raise

    def get_submission(self, submission_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            try:
                sub_dir = self._sub_dir(submission_id)
            except ValueError:
                return None
            return self._read_manifest(sub_dir)

    def get_files_dir(self, submission_id: str) -> Path:
        sub_dir = self._sub_dir(submission_id)
        fdir = sub_dir / "files"
        if not fdir.is_dir():
            raise ValueError(f"找不到投稿暫存檔案目錄：{submission_id}")
        return fdir

    def list_submissions(
        self,
        *,
        owner_user_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            items: List[Dict[str, Any]] = []
            if not self.staging_root.is_dir():
                return items
            for child in self.staging_root.iterdir():
                if not child.is_dir() or not _SAFE_SUBMISSION_ID_RE.match(child.name):
                    continue
                mf = self._read_manifest(child)
                if not mf:
                    continue
                if owner_user_id and str(mf.get("submitted_by_id") or "") != str(owner_user_id):
                    continue
                if status and str(mf.get("status") or "").upper() != status.strip().upper():
                    continue
                items.append(mf)
            # Pending items first, then newest created_at
            status_order = {"PENDING_REVIEW": 0, "INGESTING": 1, "FAILED": 2, "APPROVED": 3, "REJECTED": 4}
            items.sort(
                key=lambda x: (
                    status_order.get(str(x.get("status") or ""), 9),
                    -(datetime.fromisoformat(x["created_at"]).timestamp() if x.get("created_at") else 0.0),
                )
            )
            return items

    def update_submission(self, submission_id: str, **updates: Any) -> Dict[str, Any]:
        with self._lock:
            sub_dir = self._sub_dir(submission_id)
            mf = self._read_manifest(sub_dir)
            if mf is None:
                raise KeyError(f"找不到投稿紀錄：{submission_id}")
            mf.update(updates)
            self._write_manifest(sub_dir, mf)
            return mf

    def rescan_submission(self, submission_id: str, kb_service: V3KnowledgeBaseAdminService) -> Dict[str, Any]:
        with self._lock:
            sub_dir = self._sub_dir(submission_id)
            mf = self._read_manifest(sub_dir)
            if mf is None:
                raise KeyError(f"找不到投稿紀錄：{submission_id}")
            fdir = sub_dir / "files"
            if not fdir.is_dir():
                raise ValueError("該投稿的暫存檔案已不存在")
            mf["scan_summary"] = self._build_scan_summary(fdir, kb_service)
            self._write_manifest(sub_dir, mf)
            return mf

    def delete_submission(self, submission_id: str) -> bool:
        with self._lock:
            sub_dir = self._sub_dir(submission_id)
            if not sub_dir.exists():
                return False
            shutil.rmtree(sub_dir, ignore_errors=True)
            return True
