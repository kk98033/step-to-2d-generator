#!/usr/bin/env python3
"""Static AST & Regex Generality Invariant Gate for V5+ CAD Drawing Engine.

Enforces core engineering invariants:
  1. Zero hardcoded company part numbers / benchmark model identifiers in executable
     AST string literals inside `drawing_v3_aag/engine/` and `drawing_v3_aag/historical_v3/`.
  2. Zero hardcoded local workstation paths (e.g. `D:\\School`, `C:\\Users\\`) in engine code.
  3. Zero hardcoded 3D model center coordinates (e.g. `[0, -12.05, 0]`).
  4. Optional Git check (`--check-legacy`) verifying Legacy Engine files
     (`auto_2d_drawing/dimension_engine.py`, `auto_2d_drawing/extractors/`) have zero diff.

Docstrings and comments are intentionally excluded so engineering rationale notes
never trigger false positives, while executable strings (comparisons, dict keys,
regexes, branches, defaults) are strictly inspected.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple


REPO_ROOT = Path(__file__).resolve().parents[1]

DEFAULT_SCAN_DIRS = (
    "drawing_v3_aag/engine",
    "drawing_v3_aag/historical_v3",
)

# Specific company / benchmark model identifiers that must NEVER appear in executable logic
FORBIDDEN_PART_CODE_RE = re.compile(
    r"(?:"
    r"\b(?:1AC08|2AC08|2DM39|0DM39|1FP3D|1FQ6V|1FQM6|2IFF\d*|1FLBN|1AL0W|0MM3P|1AS0H|1Q51W|1Q31S)\w*\b"
    r"|MACAW-N"
    r"|BLADE_ASSY-1AC"
    r"|MOTOR_CASING-2AC"
    r"|SHAFT-2AC"
    r"|HEATPIPE-2DM"
    r"|PLATE-2DM"
    r"|FIX-2DM"
    r"|FIN-2DM"
    r")",
    re.IGNORECASE,
)

# Hardcoded local developer paths that must NEVER enter engine modules
FORBIDDEN_LOCAL_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[/\\](?:Users|School|力致)[/\\]|new_new_data_extracted|temp_dxf_cache_ref)",
    re.IGNORECASE,
)

# Known forbidden legacy hardcoded 3D model center coordinate literal
FORBIDDEN_CENTER_COORDS = {
    (0.0, -12.05, 0.0),
    (0.0, 12.05, 0.0),
}

LEGACY_PROTECTED_PATHS = (
    "auto_2d_drawing/dimension_engine.py",
    "auto_2d_drawing/extractors",
)


def _collect_docstring_node_ids(tree: ast.AST) -> Set[int]:
    """Return AST node ids of module/class/function docstrings so comments/docs are ignored."""
    doc_ids: Set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None) or []
            if body and isinstance(body[0], ast.Expr):
                val = body[0].value
                if isinstance(val, ast.Constant) and isinstance(val.value, str):
                    doc_ids.add(id(val))
    return doc_ids


def _extract_numeric_3tuple(node: ast.AST) -> Tuple[float, float, float] | None:
    if not isinstance(node, (ast.List, ast.Tuple)) or len(node.elts) != 3:
        return None
    vals: List[float] = []
    for elt in node.elts:
        if isinstance(elt, ast.Constant) and isinstance(elt.value, (int, float)):
            vals.append(float(elt.value))
        elif (
            isinstance(elt, ast.UnaryOp)
            and isinstance(elt.op, ast.USub)
            and isinstance(elt.operand, ast.Constant)
            and isinstance(elt.operand.value, (int, float))
        ):
            vals.append(-float(elt.operand.value))
        else:
            return None
    return (round(vals[0], 4), round(vals[1], 4), round(vals[2], 4))


def scan_python_file(py_path: Path, repo_root: Path) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    rel = py_path.resolve().relative_to(repo_root.resolve()).as_posix()
    try:
        src = py_path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel)
    except SyntaxError as exc:
        findings.append({
            "rule": "SYNTAX_ERROR",
            "file": rel,
            "line": exc.lineno or 1,
            "detail": f"Cannot parse Python AST: {exc.msg}",
        })
        return findings

    doc_ids = _collect_docstring_node_ids(tree)

    for node in ast.walk(tree):
        # 1. Inspect executable string literals (skip docstrings)
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in doc_ids:
                continue
            val = node.value
            m_part = FORBIDDEN_PART_CODE_RE.search(val)
            if m_part:
                findings.append({
                    "rule": "FORBIDDEN_PART_NUMBER",
                    "file": rel,
                    "line": getattr(node, "lineno", 1),
                    "match": m_part.group(0),
                    "detail": f"Hardcoded company/benchmark part identifier in executable string: {val[:120]!r}",
                })
            m_path = FORBIDDEN_LOCAL_PATH_RE.search(val)
            if m_path:
                findings.append({
                    "rule": "HARDCODED_WORKSTATION_PATH",
                    "file": rel,
                    "line": getattr(node, "lineno", 1),
                    "match": m_path.group(0),
                    "detail": f"Hardcoded local developer path in executable string: {val[:120]!r}",
                })

        # 2. Inspect forbidden hardcoded 3D coordinate centers
        elif isinstance(node, (ast.List, ast.Tuple)) and len(node.elts) == 3:
            tup = _extract_numeric_3tuple(node)
            if tup in FORBIDDEN_CENTER_COORDS:
                findings.append({
                    "rule": "HARDCODED_3D_CENTER",
                    "file": rel,
                    "line": getattr(node, "lineno", 1),
                    "match": str(tup),
                    "detail": f"Forbidden hardcoded 3D model center literal: {tup}",
                })

    return findings


def check_legacy_engine_clean(repo_root: Path, base_ref: str = "HEAD") -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    try:
        cmd = ["git", "diff", "--name-only", base_ref, "--", *LEGACY_PROTECTED_PATHS]
        out = subprocess.check_output(cmd, cwd=str(repo_root), text=True, stderr=subprocess.DEVNULL)
        for line in out.splitlines():
            p = line.strip()
            if p:
                findings.append({
                    "rule": "LEGACY_ENGINE_MODIFIED",
                    "file": p,
                    "line": 1,
                    "match": p,
                    "detail": f"Protected legacy engine path modified relative to {base_ref}: {p}",
                })
        # Also check untracked files under legacy extractors
        cmd_u = ["git", "ls-files", "--others", "--exclude-standard", "--", *LEGACY_PROTECTED_PATHS]
        out_u = subprocess.check_output(cmd_u, cwd=str(repo_root), text=True, stderr=subprocess.DEVNULL)
        for line in out_u.splitlines():
            p = line.strip()
            if p:
                findings.append({
                    "rule": "LEGACY_ENGINE_UNTRACKED",
                    "file": p,
                    "line": 1,
                    "match": p,
                    "detail": f"Untracked file added under protected legacy engine path: {p}",
                })
    except Exception as exc:
        findings.append({
            "rule": "LEGACY_CHECK_ERROR",
            "file": "git",
            "line": 1,
            "match": str(exc),
            "detail": f"Unable to run legacy protection git check: {exc}",
        })
    return findings


def run_generality_audit(
    repo_root: Path,
    scan_dirs: Tuple[str, ...] = DEFAULT_SCAN_DIRS,
    check_legacy: bool = True,
    legacy_base_ref: str = "HEAD",
) -> Dict[str, Any]:
    files_scanned = 0
    findings: List[Dict[str, Any]] = []
    for rel_dir in scan_dirs:
        d = (repo_root / rel_dir).resolve()
        if not d.is_dir():
            continue
        for py_file in sorted(d.rglob("*.py")):
            if "__pycache__" in py_file.parts:
                continue
            files_scanned += 1
            findings.extend(scan_python_file(py_file, repo_root))

    if check_legacy:
        findings.extend(check_legacy_engine_clean(repo_root, base_ref=legacy_base_ref))

    return {
        "passed": len(findings) == 0,
        "files_scanned": files_scanned,
        "findings_count": len(findings),
        "findings": findings,
    }


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Static AST Generality & Legacy-Protection Gate")
    ap.add_argument("--repo-root", default=str(REPO_ROOT), help="Target repository root")
    ap.add_argument("--no-legacy-check", action="store_true", help="Skip git legacy engine diff check")
    ap.add_argument("--legacy-base-ref", default="HEAD", help="Git ref to compare legacy engine against")
    ap.add_argument("--json", action="store_true", help="Print JSON output")
    args = ap.parse_args(argv)

    result = run_generality_audit(
        repo_root=Path(args.repo_root).resolve(),
        check_legacy=not args.no_legacy_check,
        legacy_base_ref=args.legacy_base_ref,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for f in result["findings"][:40]:
            print(f"[FAIL][{f['rule']}] {f['file']}:{f['line']} -> {f['detail']}")
        status = "PASS" if result["passed"] else "FAIL"
        print(
            f"Generality Invariants: {status} "
            f"(files_scanned={result['files_scanned']}, findings={result['findings_count']})"
        )
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
