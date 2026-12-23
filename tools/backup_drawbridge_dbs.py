#!/usr/bin/env python3
"""Atomic online SQLite & engineer-saved-drawing backup tool for DrawBridge.

Features:
- Uses SQLite's official Online Backup API (`sqlite3.Connection.backup`) so live
  engineers are NEVER blocked and backups are guaranteed transaction-consistent.
- Runs `PRAGMA quick_check` / `integrity_check` on every copied DB before accepting it.
- Supports two tiers:
    * `hourly`: Fast (<1s) backup of `v3_personal_memory.db` (engineer-saved drawings,
      customer groups, personal tolerances, habits, render history) + `identity.db`,
      plus incremental mirror of all active snapshot DXF/SVG/PNG render files.
    * `daily`: Full backup including `v5_historical_tolerances.db` (gzip-compressed)
      + `/data/drawbridge/inbox` submissions + secondary-disk disaster-recovery mirror
      of the small critical DBs (`v3_personal_memory.db` & `identity.db`).
- Automatic retention pruning (`--keep-hourly`, `--keep-daily`, `--keep-dr`).
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _atomic_sqlite_backup(src_db: Path, dst_db: Path, *, verify: bool = True) -> dict[str, Any]:
    if not src_db.is_file():
        return {"source": str(src_db), "status": "missing"}

    dst_db.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = dst_db.with_name(f".{dst_db.name}.{os.getpid()}.tmp")
    t0 = time.perf_counter()

    # Open source read-only via URI if possible (never mutates source mtime or WAL!)
    try:
        src_uri = f"file:{src_db.resolve().as_posix()}?mode=ro"
        src_conn = sqlite3.connect(src_uri, uri=True, timeout=30.0)
    except Exception:
        src_conn = sqlite3.connect(str(src_db), timeout=30.0)

    try:
        dst_conn = sqlite3.connect(str(tmp_db))
        try:
            src_conn.backup(dst_conn, pages=256, sleep=0.01)
            dst_conn.commit()
        finally:
            dst_conn.close()
    finally:
        src_conn.close()

    integrity = "skipped"
    if verify:
        chk = sqlite3.connect(str(tmp_db))
        try:
            row = chk.execute("PRAGMA quick_check;").fetchone()
            integrity = str(row[0]) if row else "unknown"
        finally:
            chk.close()
        if integrity.lower() != "ok":
            tmp_db.unlink(missing_ok=True)
            raise RuntimeError(f"Backup integrity check FAILED for {src_db}: {integrity}")

    os.replace(str(tmp_db), str(dst_db))
    os.chmod(dst_db, 0o600)
    return {
        "source": str(src_db),
        "dest": str(dst_db),
        "status": "ok",
        "size_bytes": dst_db.stat().st_size,
        "sha256": _sha256_file(dst_db),
        "integrity": integrity,
        "elapsed_sec": round(time.perf_counter() - t0, 3),
    }


def _gzip_file_and_remove(src_path: Path) -> dict[str, Any]:
    gz_path = Path(f"{src_path}.gz")
    tmp_gz = gz_path.with_name(f".{gz_path.name}.{os.getpid()}.tmp")
    with src_path.open("rb") as f_in, gzip.open(tmp_gz, "wb", compresslevel=5) as f_out:
        shutil.copyfileobj(f_in, f_out, length=1024 * 1024)
    os.replace(str(tmp_gz), str(gz_path))
    os.chmod(gz_path, 0o600)
    src_path.unlink(missing_ok=True)
    return {
        "dest": str(gz_path),
        "size_bytes": gz_path.stat().st_size,
        "sha256": _sha256_file(gz_path),
    }


def _collect_personal_db_stats(personal_db: Path) -> dict[str, int]:
    stats: dict[str, int] = {}
    if not personal_db.is_file():
        return stats
    conn = sqlite3.connect(str(personal_db))
    try:
        for key, sql in [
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
                stats[key] = int(conn.execute(sql).fetchone()[0])
            except Exception:
                stats[key] = -1
    finally:
        conn.close()
    return stats


def _collect_identity_db_stats(identity_db: Path) -> dict[str, int]:
    stats: dict[str, int] = {}
    if not identity_db.is_file():
        return stats
    conn = sqlite3.connect(str(identity_db))
    try:
        for key, sql in [
            ("users", "SELECT COUNT(*) FROM users"),
            ("audit_events", "SELECT COUNT(*) FROM audit_events"),
        ]:
            try:
                stats[key] = int(conn.execute(sql).fetchone()[0])
            except Exception:
                stats[key] = -1
    finally:
        conn.close()
    return stats


def _mirror_saved_render_files(
    personal_db_copy: Path,
    output_root: Path,
    mirror_root: Path,
) -> dict[str, Any]:
    """Incrementally mirror DXF/SVG/PNG files for all saved engineer/customer/company snapshots.

    Ensures that even if an engineer deletes a model from Home later, the rendered artifacts
    linked to saved reference snapshots remain safely archived on disk.
    """
    if not personal_db_copy.is_file() or not output_root.is_dir():
        return {"mirrored_dirs": 0, "copied_files": 0, "skipped_existing": 0}

    mirror_root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(personal_db_copy))
    conn.row_factory = sqlite3.Row
    rel_dirs: set[str] = set()
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT rh.output_dir_rel
            FROM v3_render_history rh
            LEFT JOIN v3_drawing_snapshots ds
              ON ds.snapshot_id = rh.saved_snapshot_id
            WHERE (rh.saved_snapshot_id != '' AND rh.output_dir_rel != '')
               OR (ds.is_active = 1 AND rh.output_dir_rel != '')
            """
        ).fetchall()
        for r in rows:
            rel = str(r["output_dir_rel"] or "").strip().lstrip("/\\")
            if rel:
                rel_dirs.add(rel)
    except Exception:
        pass
    finally:
        conn.close()

    mirrored_dirs = 0
    copied_files = 0
    skipped_existing = 0
    out_resolved = output_root.resolve()
    for rel in sorted(rel_dirs):
        src_dir = (output_root / rel).resolve()
        try:
            src_dir.relative_to(out_resolved)
        except ValueError:
            continue
        if not src_dir.is_dir():
            continue
        dst_dir = mirror_root / rel
        dst_dir.mkdir(parents=True, exist_ok=True)
        mirrored_dirs += 1
        for f in src_dir.iterdir():
            if not f.is_file():
                continue
            dst_f = dst_dir / f.name
            if dst_f.is_file() and dst_f.stat().st_size == f.stat().st_size:
                skipped_existing += 1
                continue
            shutil.copy2(f, dst_f)
            copied_files += 1

    return {
        "mirrored_dirs": mirrored_dirs,
        "copied_files": copied_files,
        "skipped_existing": skipped_existing,
    }


def _prune_old_dirs(parent_dir: Path, keep_count: int) -> list[str]:
    if keep_count <= 0 or not parent_dir.is_dir():
        return []
    subdirs = sorted(
        [p for p in parent_dir.iterdir() if p.is_dir() and not p.name.startswith(".")],
        key=lambda p: p.name,
        reverse=True,
    )
    removed: list[str] = []
    for old in subdirs[keep_count:]:
        shutil.rmtree(old, ignore_errors=True)
        removed.append(old.name)
    return removed


def run_backup(args: argparse.Namespace) -> dict[str, Any]:
    now_utc = datetime.now(timezone.utc)
    stamp = now_utc.strftime("%Y%m%d_%H%M%SZ")
    tier = args.tier
    backup_root = Path(args.backup_root)
    tier_dir = backup_root / tier
    snap_dir = tier_dir / stamp
    snap_dir.mkdir(parents=True, exist_ok=True)

    personal_db = Path(args.personal_db)
    identity_db = Path(args.identity_db)
    historical_db = Path(args.historical_db) if args.historical_db else None
    output_root = Path(args.output_root) if args.output_root else None
    inbox_dir = Path(args.inbox_dir) if args.inbox_dir else None
    dr_root = Path(args.dr_root) if args.dr_root else None

    manifest: dict[str, Any] = {
        "tier": tier,
        "timestamp_utc": now_utc.isoformat(),
        "snapshot_dir": str(snap_dir),
        "databases": {},
    }

    # 1. Always back up engineer personal/customer DB & identity DB atomically
    p_dst = snap_dir / "v3_personal_memory.db"
    i_dst = snap_dir / "identity.db"
    manifest["databases"]["v3_personal_memory"] = _atomic_sqlite_backup(personal_db, p_dst, verify=True)
    manifest["databases"]["identity"] = _atomic_sqlite_backup(identity_db, i_dst, verify=True)
    manifest["personal_db_stats"] = _collect_personal_db_stats(p_dst)
    manifest["identity_db_stats"] = _collect_identity_db_stats(i_dst)

    # 2. Mirror rendered files (DXF/SVG/PNG) referenced by saved engineer/customer/company snapshots
    if output_root and output_root.is_dir():
        mirror_root = backup_root / "saved_renders_mirror"
        manifest["saved_renders_mirror"] = _mirror_saved_render_files(p_dst, output_root, mirror_root)

    # 3. Daily tier: also back up company historical DB (compressed) + inbox submissions + secondary-disk DR copy
    if tier == "daily":
        if historical_db and historical_db.is_file():
            h_raw_dst = snap_dir / "v5_historical_tolerances.db"
            h_meta = _atomic_sqlite_backup(historical_db, h_raw_dst, verify=True)
            if h_meta.get("status") == "ok" and not args.no_compress_historical:
                gz_meta = _gzip_file_and_remove(h_raw_dst)
                h_meta["compressed"] = True
                h_meta["raw_size_bytes"] = h_meta["size_bytes"]
                h_meta.update(gz_meta)
            manifest["databases"]["v5_historical_tolerances"] = h_meta

        if inbox_dir and inbox_dir.is_dir():
            inbox_mirror = backup_root / "inbox_mirror"
            inbox_mirror.mkdir(parents=True, exist_ok=True)
            copied_inbox = 0
            for root_d, _dirs, files in os.walk(inbox_dir):
                rel_d = Path(root_d).relative_to(inbox_dir)
                target_d = inbox_mirror / rel_d
                target_d.mkdir(parents=True, exist_ok=True)
                for fn in files:
                    sf = Path(root_d) / fn
                    df = target_d / fn
                    if not df.is_file() or df.stat().st_size != sf.stat().st_size:
                        shutil.copy2(sf, df)
                        copied_inbox += 1
            manifest["inbox_mirror"] = {"dest": str(inbox_mirror), "copied_files": copied_inbox}

        # Secondary physical disk DR copy (protects engineer drawings & accounts even if /data disk dies!)
        if dr_root:
            dr_snap = dr_root / stamp
            dr_snap.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p_dst, dr_snap / "v3_personal_memory.db")
            shutil.copy2(i_dst, dr_snap / "identity.db")
            os.chmod(dr_snap / "v3_personal_memory.db", 0o600)
            os.chmod(dr_snap / "identity.db", 0o600)
            pruned_dr = _prune_old_dirs(dr_root, args.keep_dr)
            manifest["dr_secondary_disk"] = {
                "dest": str(dr_snap),
                "pruned": pruned_dr,
            }

    # 4. Write manifest & update `latest` symlink
    manifest_path = snap_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(manifest_path, 0o600)

    latest_link = tier_dir / "latest"
    try:
        if latest_link.is_symlink() or latest_link.exists():
            latest_link.unlink()
        latest_link.symlink_to(snap_dir.name)
    except OSError:
        pass

    # 5. Retention pruning
    keep = args.keep_hourly if tier == "hourly" else args.keep_daily
    manifest["pruned_snapshots"] = _prune_old_dirs(tier_dir, keep)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def main() -> int:
    ap = argparse.ArgumentParser(description="DrawBridge atomic SQLite & saved-drawing backup runner")
    ap.add_argument("--tier", choices=("hourly", "daily"), default="hourly")
    ap.add_argument("--backup-root", default="/data/drawbridge/backups/auto_db")
    ap.add_argument("--personal-db", default="/data/drawbridge/db/v3_personal_memory.db")
    ap.add_argument("--identity-db", default="/data/drawbridge/db/identity.db")
    ap.add_argument("--historical-db", default="/data/drawbridge/v3_historical/v5_historical_tolerances.db")
    ap.add_argument("--output-root", default="/data/drawbridge/output")
    ap.add_argument("--inbox-dir", default="/data/drawbridge/inbox")
    ap.add_argument("--dr-root", default="/home/ncku-install/drawbridge-db-dr-backups")
    ap.add_argument("--keep-hourly", type=int, default=48)
    ap.add_argument("--keep-daily", type=int, default=30)
    ap.add_argument("--keep-dr", type=int, default=7)
    ap.add_argument("--no-compress-historical", action="store_true")
    args = ap.parse_args()

    try:
        res = run_backup(args)
        print(json.dumps(res, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "error", "tier": args.tier, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
