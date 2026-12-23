"""Admin-managed atomic SQLite & engineer-saved-drawing backup manager.

Bridges `tools/backup_drawbridge_dbs.py`, `identity_store.db_backup_settings()`,
Linux cron synchronization (VM108), and admin web API overview / download / trigger.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BACKUP_LOCK = threading.Lock()
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_ALLOWED_DOWNLOAD_FILES = {
    "v3_personal_memory.db",
    "identity.db",
    "v5_historical_tolerances.db",
    "v5_historical_tolerances.db.gz",
    "manifest.json",
}


def _resolve_paths(store: Any) -> Dict[str, Any]:
    """Resolve live DB & backup paths cleanly across VM108 production and local dev."""
    on_vm_layout = Path("/data/drawbridge").is_dir()

    output_dir = Path(
        os.environ.get("CAD_OUTPUT_DIR")
        or ("/data/drawbridge/output" if on_vm_layout else str(_REPO_ROOT / "web_app" / "backend" / "data" / "output"))
    )
    backup_root = Path(
        os.environ.get("CAD_BACKUP_ROOT")
        or ("/data/drawbridge/backups/auto_db" if on_vm_layout else str(output_dir.parent / "_db_backups"))
    )
    dr_root_raw = os.environ.get("CAD_BACKUP_DR_ROOT")
    if dr_root_raw is not None:
        dr_root: Optional[Path] = Path(dr_root_raw) if dr_root_raw.strip() else None
    elif on_vm_layout:
        dr_root = Path("/home/ncku-install/drawbridge-db-dr-backups")
    else:
        dr_root = None

    personal_db = Path(
        os.environ.get("CAD_V3_PERSONAL_DB")
        or ("/data/drawbridge/db/v3_personal_memory.db" if on_vm_layout else str(output_dir.parent / "v4_personal_memory.db"))
    )
    if not personal_db.is_file():
        alt = _REPO_ROOT / "web_app" / "backend" / "data" / "exp_v4_sandbox" / "v4_personal_memory.db"
        if alt.is_file():
            personal_db = alt

    identity_db_str = ""
    try:
        identity_db_str = str(getattr(store, "db_path", "") or "")
    except Exception:
        pass
    identity_db = Path(
        identity_db_str
        or os.environ.get("CAD_IDENTITY_DB")
        or ("/data/drawbridge/db/identity.db" if on_vm_layout else str(output_dir.parent / "v4_lab_identity.db"))
    )

    historical_db = Path(
        os.environ.get("CAD_V3_HISTORICAL_DB")
        or (
            "/data/drawbridge/v3_historical/v5_historical_tolerances.db"
            if on_vm_layout
            else str(_REPO_ROOT / "web_app" / "backend" / "data" / "exp_v4_sandbox" / "v5_historical_tolerances.db")
        )
    )
    inbox_dir = Path(
        os.environ.get("CAD_INBOX_DIR")
        or ("/data/drawbridge/inbox" if on_vm_layout else str(output_dir.parent / "inbox"))
    )
    vm_script = Path("/data/drawbridge/backup_drawbridge_dbs.py")
    script_path = vm_script if vm_script.is_file() else (_REPO_ROOT / "tools" / "backup_drawbridge_dbs.py")

    return {
        "on_vm_layout": on_vm_layout,
        "output_dir": output_dir,
        "backup_root": backup_root,
        "dr_root": dr_root,
        "personal_db": personal_db,
        "identity_db": identity_db,
        "historical_db": historical_db,
        "inbox_dir": inbox_dir,
        "script_path": script_path,
    }


def _dir_size_and_files(path: Path) -> tuple[int, int]:
    if not path.is_dir():
        return 0, 0
    total_b = 0
    count = 0
    for root_d, _dirs, files in os.walk(path):
        for fn in files:
            p = Path(root_d) / fn
            try:
                total_b += p.stat().st_size
                count += 1
            except OSError:
                pass
    return total_b, count


def _live_personal_stats(personal_db: Path) -> Dict[str, int]:
    out: Dict[str, int] = {}
    if not personal_db.is_file():
        return out
    try:
        uri = f"file:{personal_db.resolve().as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        try:
            for k, sql in [
                ("active_snapshots", "SELECT COUNT(*) FROM v3_drawing_snapshots WHERE is_active = 1"),
                ("personal_snapshots", "SELECT COUNT(*) FROM v3_drawing_snapshots WHERE is_active = 1 AND target_db = 'personal'"),
                ("customer_snapshots", "SELECT COUNT(*) FROM v3_drawing_snapshots WHERE is_active = 1 AND target_db = 'customer'"),
                ("company_snapshots", "SELECT COUNT(*) FROM v3_drawing_snapshots WHERE is_active = 1 AND target_db = 'company'"),
                ("active_personal_cases", "SELECT COUNT(*) FROM v3_personal_cases WHERE is_active = 1"),
                ("demonstration_rules", "SELECT COUNT(*) FROM v3_demonstration_rules"),
                ("customers", "SELECT COUNT(*) FROM v3_customers"),
                ("render_history", "SELECT COUNT(*) FROM v3_render_history"),
            ]:
                try:
                    out[k] = int(conn.execute(sql).fetchone()[0])
                except Exception:
                    out[k] = 0
        finally:
            conn.close()
    except Exception:
        pass
    return out


def _read_crontab_status() -> Dict[str, Any]:
    if os.name == "nt" or not shutil.which("crontab"):
        return {"supported": False, "active": False, "entries": []}
    try:
        proc = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=5)
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if "backup_drawbridge_dbs.py" in ln]
        return {"supported": True, "active": len(lines) > 0, "entries": lines}
    except Exception:
        return {"supported": True, "active": False, "entries": []}


def sync_linux_crontab(settings: Dict[str, Any], store: Any) -> Dict[str, Any]:
    """Synchronize VM108 crontab with admin backup settings (safe no-op on Windows)."""
    if os.name == "nt" or not shutil.which("crontab"):
        return {"synced": False, "reason": "non_linux_environment"}
    paths = _resolve_paths(store)
    script_path: Path = paths["script_path"]
    if not script_path.is_file():
        return {"synced": False, "reason": f"script_missing:{script_path}"}

    py_exe = sys.executable
    log_path = "/data/drawbridge/logs/backup.log" if paths["on_vm_layout"] else str(paths["backup_root"] / "backup.log")
    keep_hourly = int(settings.get("keep_hourly", 48))
    keep_daily = int(settings.get("keep_daily", 30))
    keep_dr = int(settings.get("keep_dr", 7))
    h_min = int(settings.get("hourly_minute", 5))
    d_hour = int(settings.get("daily_hour", 3))
    d_min = int(settings.get("daily_minute", 15))

    extra_daily_flags: List[str] = []
    if not settings.get("compress_historical", True):
        extra_daily_flags.append("--no-compress-historical")
    if not settings.get("dr_enabled", True):
        extra_daily_flags.append('--dr-root ""')
    if not settings.get("include_historical_daily", True):
        extra_daily_flags.append('--historical-db ""')
    if not settings.get("mirror_saved_renders", True):
        extra_daily_flags.append('--output-root ""')

    extra_hourly_flags: List[str] = []
    if not settings.get("mirror_saved_renders", True):
        extra_hourly_flags.append('--output-root ""')

    try:
        cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=5)
        kept = [
            ln.rstrip("\r")
            for ln in (cur.stdout or "").splitlines()
            if "backup_drawbridge_dbs.py" not in ln and "# DrawBridge Auto DB Backup" not in ln and ln.strip()
        ]
        new_lines = list(kept)
        if settings.get("enabled", True):
            new_lines.append("# DrawBridge Auto DB Backup (managed by Admin Settings)")
            if settings.get("hourly_enabled", True):
                h_flags = " ".join(extra_hourly_flags)
                new_lines.append(
                    f"{h_min} * * * * {py_exe} {script_path} --tier hourly --keep-hourly {keep_hourly} {h_flags} >> {log_path} 2>&1".replace("  ", " ")
                )
            if settings.get("daily_enabled", True):
                d_flags = " ".join(extra_daily_flags)
                new_lines.append(
                    f"{d_min} {d_hour} * * * {py_exe} {script_path} --tier daily --keep-daily {keep_daily} --keep-dr {keep_dr} {d_flags} >> {log_path} 2>&1".replace("  ", " ")
                )
        payload = ("\n".join(new_lines) + "\n") if new_lines else ""
        proc = subprocess.run(["crontab", "-"], input=payload, capture_output=True, text=True, timeout=5)
        if proc.returncode != 0:
            return {"synced": False, "reason": proc.stderr.strip() or f"exit_{proc.returncode}"}
        return {"synced": True, "entries": [ln for ln in new_lines if "backup_drawbridge_dbs.py" in ln]}
    except Exception as exc:
        return {"synced": False, "reason": str(exc)}


def _scan_tier_snapshots(tier_dir: Path, tier: str) -> List[Dict[str, Any]]:
    if not tier_dir.is_dir():
        return []
    out: List[Dict[str, Any]] = []
    for sub in sorted(
        [p for p in tier_dir.iterdir() if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")],
        key=lambda p: p.name,
        reverse=True,
    ):
        manifest_path = sub / "manifest.json"
        manifest: Dict[str, Any] = {}
        if manifest_path.is_file():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except Exception:
                manifest = {}
        files: List[Dict[str, Any]] = []
        total_bytes = 0
        for f in sorted(sub.iterdir(), key=lambda x: x.name):
            if not f.is_file() or f.name not in _ALLOWED_DOWNLOAD_FILES:
                continue
            sz = f.stat().st_size
            total_bytes += sz
            db_key = f.name.replace(".db.gz", "").replace(".db", "")
            db_meta = (manifest.get("databases") or {}).get(db_key) or {}
            files.append({
                "name": f.name,
                "size_bytes": sz,
                "integrity": db_meta.get("integrity") or ("ok" if f.name == "manifest.json" else "unknown"),
                "sha256": db_meta.get("sha256"),
            })
        dbs = manifest.get("databases") or {}
        integrity_ok = bool(dbs) and all(
            (v.get("integrity") == "ok" and v.get("status") == "ok")
            for v in dbs.values()
            if isinstance(v, dict) and v.get("status") != "missing"
        )
        out.append({
            "tier": tier,
            "snapshot_id": sub.name,
            "timestamp_utc": manifest.get("timestamp_utc") or sub.name,
            "integrity_ok": integrity_ok,
            "total_bytes": total_bytes,
            "files": files,
            "personal_db_stats": manifest.get("personal_db_stats") or {},
            "identity_db_stats": manifest.get("identity_db_stats") or {},
            "saved_renders_mirror": manifest.get("saved_renders_mirror") or None,
            "dr_secondary_disk": manifest.get("dr_secondary_disk") or None,
        })
    return out


def get_backup_overview(store: Any) -> Dict[str, Any]:
    settings = store.db_backup_settings()
    paths = _resolve_paths(store)
    backup_root: Path = paths["backup_root"]
    dr_root: Optional[Path] = paths["dr_root"]

    hourly_snaps = _scan_tier_snapshots(backup_root / "hourly", "hourly")
    daily_snaps = _scan_tier_snapshots(backup_root / "daily", "daily")
    all_snaps = sorted(
        hourly_snaps + daily_snaps,
        key=lambda s: str(s.get("timestamp_utc") or s.get("snapshot_id")),
        reverse=True,
    )

    total_backup_bytes, _ = _dir_size_and_files(backup_root)
    mirror_bytes, mirror_files = _dir_size_and_files(backup_root / "saved_renders_mirror")
    dr_count = 0
    dr_bytes = 0
    if dr_root and dr_root.is_dir():
        dr_count = sum(1 for p in dr_root.iterdir() if p.is_dir() and not p.name.startswith("."))
        dr_bytes, _ = _dir_size_and_files(dr_root)

    disk_free = 0
    disk_total = 0
    try:
        probe = backup_root if backup_root.exists() else backup_root.parent
        while probe and not probe.exists():
            probe = probe.parent
        if probe and probe.exists():
            du = shutil.disk_usage(probe)
            disk_free = int(du.free)
            disk_total = int(du.total)
    except OSError:
        pass

    return {
        "status": "ok",
        "settings": settings,
        "scheduler": _read_crontab_status(),
        "live_db": {
            "personal_db_bytes": paths["personal_db"].stat().st_size if paths["personal_db"].is_file() else 0,
            "identity_db_bytes": paths["identity_db"].stat().st_size if paths["identity_db"].is_file() else 0,
            "historical_db_bytes": paths["historical_db"].stat().st_size if paths["historical_db"].is_file() else 0,
            "personal_stats": _live_personal_stats(paths["personal_db"]),
        },
        "paths": {
            "backup_root": str(backup_root),
            "dr_root": str(dr_root) if dr_root else None,
            "disk_free_bytes": disk_free,
            "disk_total_bytes": disk_total,
        },
        "summary": {
            "hourly_count": len(hourly_snaps),
            "daily_count": len(daily_snaps),
            "dr_count": dr_count,
            "dr_bytes": dr_bytes,
            "total_backup_bytes": total_backup_bytes,
            "saved_renders_mirror_files": mirror_files,
            "saved_renders_mirror_bytes": mirror_bytes,
            "latest_hourly": hourly_snaps[0] if hourly_snaps else None,
            "latest_daily": daily_snaps[0] if daily_snaps else None,
        },
        "snapshots": all_snaps[:80],
    }


def trigger_backup_now(store: Any, tier: str, actor_user_id: str) -> Dict[str, Any]:
    clean_tier = str(tier or "hourly").strip().lower()
    if clean_tier not in ("hourly", "daily"):
        raise ValueError("tier must be 'hourly' or 'daily'")
    settings = store.db_backup_settings()
    paths = _resolve_paths(store)

    # Import shared atomic runner from tools/backup_drawbridge_dbs.py
    tools_dir = str(_REPO_ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import backup_drawbridge_dbs as runner  # type: ignore

    ns = argparse.Namespace(
        tier=clean_tier,
        backup_root=str(paths["backup_root"]),
        personal_db=str(paths["personal_db"]),
        identity_db=str(paths["identity_db"]),
        historical_db=str(paths["historical_db"]) if settings.get("include_historical_daily", True) else "",
        output_root=str(paths["output_dir"]) if settings.get("mirror_saved_renders", True) else "",
        inbox_dir=str(paths["inbox_dir"]),
        dr_root=str(paths["dr_root"]) if (paths["dr_root"] and settings.get("dr_enabled", True)) else "",
        keep_hourly=int(settings.get("keep_hourly", 48)),
        keep_daily=int(settings.get("keep_daily", 30)),
        keep_dr=int(settings.get("keep_dr", 7)),
        no_compress_historical=not bool(settings.get("compress_historical", True)),
    )
    with _BACKUP_LOCK:
        manifest = runner.run_backup(ns)

    try:
        store.record_audit(
            actor_user_id,
            "DB_BACKUP_MANUAL_TRIGGERED",
            "SYSTEM",
            manifest.get("snapshot_dir"),
            {
                "tier": clean_tier,
                "personal_db_stats": manifest.get("personal_db_stats"),
                "saved_renders_mirror": manifest.get("saved_renders_mirror"),
            },
        )
    except Exception:
        pass
    return manifest


def resolve_backup_download(store: Any, tier: str, snapshot_id: str, filename: str) -> Path:
    if tier not in ("hourly", "daily"):
        raise ValueError("Invalid backup tier")
    if not _SAFE_TOKEN_RE.match(snapshot_id or ""):
        raise ValueError("Invalid snapshot_id")
    if filename not in _ALLOWED_DOWNLOAD_FILES:
        raise ValueError("File not allowed for download")
    paths = _resolve_paths(store)
    root = (paths["backup_root"] / tier).resolve()
    target = (root / snapshot_id / filename).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError("Invalid backup path") from exc
    if not target.is_file():
        raise FileNotFoundError("Backup file not found")
    return target
