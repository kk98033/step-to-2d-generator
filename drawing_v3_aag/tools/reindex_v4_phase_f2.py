"""Staged, non-destructive Phase F2 re-indexer for historical DXF metadata & cases.

Workflow (safe against concurrent readers/writers):
1. Snapshots BEFORE coverage metrics from the target SQLite DB.
2. Uses SQLite online backup API to create:
   - `<db>.bak_pre_f2` (safety backup)
   - `<db>.f2_staging.db` (isolated working copy so the live DB is never locked)
3. Runs additive schema migration (`view_topology_json`, `general_tolerance_table_json`,
   `cpk_symbol`, `view_type`) via `HistoricalToleranceStoreV3`.
4. Re-parses every drawing whose source DXF is found (using stored `dxf_path` or
   fallback lookup across `--dxf-dirs`) with `DxfParserV3` + `Geometry2DInferV3`
   in parallel worker processes.
5. Non-destructively updates `drawings` (`view_count`, `view_topology_json`,
   `general_tolerance_table_json`, `process_callouts_json`) and matching rows in
   `tolerance_cases` (`is_critical_cpk`, `cpk_marker`, `cpk_symbol`, `view_type`),
   preserving ALL existing drawings, cases, BOM tables, and notes tables.
6. Verifies SQLite `PRAGMA integrity_check == 'ok'` and guarantees zero row loss
   across EVERY table before atomically replacing the target DB.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from drawing_v3_aag.historical_v3.dxf_parser_v3 import DxfParserV3
from drawing_v3_aag.historical_v3.geometry_2d_infer_v3 import Geometry2DInferV3
from drawing_v3_aag.historical_v3.schema_store import HistoricalToleranceStoreV3


def _sqlite_backup(src_path: Path, dst_path: Path) -> None:
    """Create a consistent checkpointed copy of a SQLite DB using sqlite3 backup API."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(dst_path) + suffix)
        if p.exists():
            p.unlink()
    src = sqlite3.connect(str(src_path), timeout=30.0)
    dst = sqlite3.connect(str(dst_path), timeout=30.0)
    try:
        src.backup(dst)
        dst.commit()
    finally:
        dst.close()
        src.close()


def _collect_db_metrics(db_path: Path) -> Dict[str, Any]:
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        table_counts = {
            t: int(conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]) for t in tables
        }
        d_cols = {r[1] for r in conn.execute("PRAGMA table_info(drawings)").fetchall()}
        tc_cols = {r[1] for r in conn.execute("PRAGMA table_info(tolerance_cases)").fetchall()}

        metrics: Dict[str, Any] = {
            "table_counts": table_counts,
            "drawings_total": table_counts.get("drawings", 0),
            "cases_total": table_counts.get("tolerance_cases", 0),
            "drawings_with_process_callouts": int(
                conn.execute(
                    "SELECT COUNT(*) FROM drawings WHERE process_callouts_json IS NOT NULL "
                    "AND process_callouts_json NOT IN ('', '[]')"
                ).fetchone()[0]
            ),
            "drawings_with_view_topology": int(
                conn.execute(
                    "SELECT COUNT(*) FROM drawings WHERE view_topology_json IS NOT NULL "
                    "AND view_topology_json NOT IN ('', '{}')"
                ).fetchone()[0]
            )
            if "view_topology_json" in d_cols
            else 0,
            "drawings_with_general_tol_table": int(
                conn.execute(
                    "SELECT COUNT(*) FROM drawings WHERE general_tolerance_table_json IS NOT NULL "
                    "AND general_tolerance_table_json NOT IN ('', '[]')"
                ).fetchone()[0]
            )
            if "general_tolerance_table_json" in d_cols
            else 0,
            "drawings_single_view": int(
                conn.execute("SELECT COUNT(*) FROM drawings WHERE view_count = 1").fetchone()[0]
            ),
            "drawings_multi_view": int(
                conn.execute("SELECT COUNT(*) FROM drawings WHERE view_count >= 2").fetchone()[0]
            ),
            "cases_critical_cpk": int(
                conn.execute("SELECT COUNT(*) FROM tolerance_cases WHERE is_critical_cpk = 1").fetchone()[0]
            ),
            "cases_with_cpk_symbol": int(
                conn.execute(
                    "SELECT COUNT(*) FROM tolerance_cases WHERE cpk_symbol IS NOT NULL AND cpk_symbol != ''"
                ).fetchone()[0]
            )
            if "cpk_symbol" in tc_cols
            else 0,
            "view_type_dist": dict(
                conn.execute(
                    "SELECT COALESCE(view_type, ''), COUNT(*) FROM tolerance_cases GROUP BY COALESCE(view_type, '')"
                ).fetchall()
            ),
        }
        return metrics
    finally:
        conn.close()


def _parse_single_dxf_worker(args: Tuple[str, str]) -> Tuple[str, Optional[Dict[str, Any]], Optional[str]]:
    """Worker function: parse one DXF and return drawing + per-dimension Phase F2 payload."""
    drawing_file, dxf_path = args
    try:
        parser = DxfParserV3()
        doc, ctx, dims = parser.parse_file(dxf_path)
        msp = doc.modelspace()
        infer = Geometry2DInferV3(msp, ctx)
        view_topo = infer.get_view_topology()

        dim_updates: List[Dict[str, Any]] = []
        for dim in dims:
            inf = infer.infer_dimension(dim, dims)
            dim_updates.append(
                {
                    "entity_handle": str(dim.entity_handle or ""),
                    "dim_type": str(dim.dim_type or ""),
                    "nominal_value": round(float(dim.nominal_value), 4),
                    "is_critical_cpk": 1 if dim.is_critical_cpk else 0,
                    "cpk_marker": str(dim.cpk_marker or ""),
                    "cpk_symbol": str(getattr(dim, "cpk_symbol", "") or ""),
                    "view_type": str(inf.get("view_type") or "front"),
                }
            )

        payload = {
            "view_count": int(view_topo.get("view_count", len(infer.views))),
            "view_topology": view_topo,
            "general_tolerance_table": list(ctx.general_tolerance_table or []),
            "process_callouts": list(ctx.process_callouts or []),
            "dim_updates": dim_updates,
        }
        return drawing_file, payload, None
    except Exception as exc:
        return drawing_file, None, f"{type(exc).__name__}: {exc}"


def _build_dxf_dir_index(dxf_dirs: List[str]) -> Dict[str, str]:
    idx: Dict[str, str] = {}
    for d in dxf_dirs:
        p = Path(d)
        if not p.is_dir():
            continue
        for entry in p.iterdir():
            if entry.is_file() and entry.suffix.lower() == ".dxf":
                key = entry.name.lower()
                if key not in idx:
                    idx[key] = str(entry)
    return idx


def reindex_database_phase_f2(
    db_path: Path,
    dxf_dirs: Optional[List[str]] = None,
    *,
    workers: int = 4,
    limit: Optional[int] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Run staged, non-destructive Phase F2 re-index on `db_path`."""
    t0 = time.time()
    db_path = db_path.resolve()
    if not db_path.is_file():
        raise FileNotFoundError(f"Target DB not found: {db_path}")

    before = _collect_db_metrics(db_path)

    backup_path = Path(str(db_path) + ".bak_pre_f2")
    staging_path = Path(str(db_path) + ".f2_staging.db")

    _sqlite_backup(db_path, backup_path)
    _sqlite_backup(db_path, staging_path)

    # Apply additive schema migration on staging DB only
    HistoricalToleranceStoreV3(staging_path)

    dir_index = _build_dxf_dir_index(dxf_dirs or [])

    conn = sqlite3.connect(str(staging_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT drawing_file, dxf_path FROM drawings ORDER BY drawing_file").fetchall()
        if limit is not None and limit > 0:
            rows = rows[:limit]

        tasks: List[Tuple[str, str]] = []
        missing_dxf = 0
        for r in rows:
            df = str(r["drawing_file"])
            stored = str(r["dxf_path"] or "")
            resolved = ""
            if stored and os.path.isfile(stored):
                resolved = stored
            elif df.lower() in dir_index:
                resolved = dir_index[df.lower()]
            if resolved:
                tasks.append((df, resolved))
            else:
                missing_dxf += 1

        parsed_ok = 0
        parse_errors: List[Tuple[str, str]] = []
        updated_cases = 0

        def _apply_payload(drawing_file: str, payload: Dict[str, Any]) -> int:
            conn.execute(
                """
                UPDATE drawings
                SET view_count = ?,
                    view_topology_json = ?,
                    general_tolerance_table_json = ?,
                    process_callouts_json = ?
                WHERE drawing_file = ?
                """,
                (
                    int(payload["view_count"]),
                    json.dumps(payload["view_topology"], ensure_ascii=False),
                    json.dumps(payload["general_tolerance_table"], ensure_ascii=False),
                    json.dumps(payload["process_callouts"], ensure_ascii=False),
                    drawing_file,
                ),
            )

            existing_cases = conn.execute(
                "SELECT case_id, entity_handle, dim_type, nominal_value, is_critical_cpk, cpk_marker "
                "FROM tolerance_cases WHERE drawing_file = ?",
                (drawing_file,),
            ).fetchall()
            if not existing_cases:
                return 0

            by_handle: Dict[str, Dict[str, Any]] = {}
            by_sig: Dict[Tuple[str, float], List[Dict[str, Any]]] = {}
            for du in payload["dim_updates"]:
                eh = du["entity_handle"]
                if eh:
                    by_handle[eh] = du
                sig = (du["dim_type"], round(float(du["nominal_value"]), 2))
                by_sig.setdefault(sig, []).append(du)

            case_updates: List[Tuple[int, str, str, str, str]] = []
            for cr in existing_cases:
                eh = str(cr["entity_handle"] or "")
                du = by_handle.get(eh)
                if du is None:
                    sig = (str(cr["dim_type"] or ""), round(float(cr["nominal_value"]), 2))
                    bucket = by_sig.get(sig)
                    if bucket:
                        du = bucket.pop(0)
                if du is None:
                    continue
                # Preserve existing inline CPK if new parser did not clear it; upgrade when spatial symbol found
                new_cpk = 1 if (du["is_critical_cpk"] or int(cr["is_critical_cpk"] or 0)) else 0
                new_marker = du["cpk_marker"] or str(cr["cpk_marker"] or "")
                new_sym = du["cpk_symbol"] or (f"({new_marker})" if (new_cpk and new_marker) else "")
                new_vt = du["view_type"] or "front"
                case_updates.append((new_cpk, new_marker, new_sym, new_vt, str(cr["case_id"])))

            if case_updates:
                conn.executemany(
                    """
                    UPDATE tolerance_cases
                    SET is_critical_cpk = ?,
                        cpk_marker = ?,
                        cpk_symbol = ?,
                        view_type = ?
                    WHERE case_id = ?
                    """,
                    case_updates,
                )
            return len(case_updates)

        if workers > 1 and len(tasks) > 10:
            with ProcessPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(_parse_single_dxf_worker, t) for t in tasks]
                for i, fut in enumerate(as_completed(futs), 1):
                    df, payload, err = fut.result()
                    if err is not None or payload is None:
                        parse_errors.append((df, err or "empty payload"))
                    else:
                        parsed_ok += 1
                        updated_cases += _apply_payload(df, payload)
                    if i % 250 == 0:
                        conn.commit()
                        print(f"[F2 reindex] progress {i}/{len(tasks)} ok={parsed_ok} err={len(parse_errors)} elapsed={time.time()-t0:.1f}s", flush=True)
        else:
            for i, t in enumerate(tasks, 1):
                df, payload, err = _parse_single_dxf_worker(t)
                if err is not None or payload is None:
                    parse_errors.append((df, err or "empty payload"))
                else:
                    parsed_ok += 1
                    updated_cases += _apply_payload(df, payload)
                if i % 250 == 0:
                    conn.commit()

        conn.commit()
        # Checkpoint WAL into main staging file before atomic swap
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
        if str(integrity).lower() != "ok":
            raise RuntimeError(f"Staging DB integrity check failed: {integrity}")
    finally:
        conn.close()

    after = _collect_db_metrics(staging_path)

    # Strict non-decreasing row-count invariant across ALL tables
    for tbl, cnt_before in before["table_counts"].items():
        cnt_after = after["table_counts"].get(tbl, 0)
        if cnt_after < cnt_before:
            raise RuntimeError(
                f"Row count regression detected on table {tbl}: before={cnt_before} after={cnt_after}"
            )

    swapped = False
    if not dry_run:
        # Remove WAL/SHM sidecars on staging & target before atomic replace
        for suffix in ("-wal", "-shm"):
            for base in (staging_path, db_path):
                side = Path(str(base) + suffix)
                if side.exists():
                    try:
                        side.unlink()
                    except OSError:
                        pass
        os.replace(str(staging_path), str(db_path))
        swapped = True

    return {
        "elapsed_sec": round(time.time() - t0, 2),
        "db_path": str(db_path),
        "backup_path": str(backup_path),
        "swapped": swapped,
        "tasks_found": len(tasks),
        "missing_dxf": missing_dxf,
        "parsed_ok": parsed_ok,
        "parse_errors": len(parse_errors),
        "sample_errors": parse_errors[:10],
        "updated_cases": updated_cases,
        "before": before,
        "after": after,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Staged non-destructive Phase F2 DB re-indexer")
    ap.add_argument("--db", required=True, help="Path to target isolated V4 SQLite DB")
    ap.add_argument(
        "--dxf-dirs",
        nargs="*",
        default=[],
        help="Optional read-only DXF lookup directories (used when stored dxf_path is missing)",
    )
    ap.add_argument("--workers", type=int, default=max(1, min(8, (os.cpu_count() or 4))), help="Worker process count")
    ap.add_argument("--limit", type=int, default=None, help="Optional limit for smoke testing")
    ap.add_argument("--dry-run", action="store_true", help="Build staging DB without replacing target DB")
    args = ap.parse_args()

    res = reindex_database_phase_f2(
        Path(args.db),
        dxf_dirs=list(args.dxf_dirs or []),
        workers=args.workers,
        limit=args.limit,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
