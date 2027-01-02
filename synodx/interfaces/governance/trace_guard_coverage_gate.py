"""Layer 6: Three-layer Architecture-Update Synchronization Gate (shared by `docs audit` & `verify`).

NOT listed in CORE_GATE_FILES so normal code edits remain incremental while
enforcing:
  - Layer A: AST scan of all external I/O exits (Popen/urlopen) and bare ThreadPoolExecutor.
  - Layer B: Behavior-level capability matrix (`.synodx/completeness-manifest.json` `trace_guard_matrix`).
  - Layer C: Dynamic negative & missing-evidence proofs across all 22 invariants.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

from synodx.interfaces.governance.trace_invariant_self_proofs import run_layer_c_dynamic_invariant_proofs
from synodx.orchestration.pipeline.trace_e2e_dry_run_harness import GOLDEN_IDS
from synodx.policy.lifecycle.lookback_contract_policy import validate_completeness_manifest
from synodx.policy.trace.trace_arch_invariants import ALL_INVARIANT_IDS
from synodx.runtime.execution.external_io_registry import (
    allowed_bare_thread_pool_paths,
    registered_external_io_paths,
)

TRACE_GUARD_GATE_SCHEMA = "trace-guard-coverage-gate/1"
_SKIP_DIRS = frozenset({"dashboard_static", "__pycache__"})


def _iter_package_python_files(root: Path) -> list[Path]:
    pkg = root / "synodx"
    if not pkg.is_dir():
        return []
    out: list[Path] = []
    for path in sorted(pkg.rglob("*.py")):
        rel_parts = path.relative_to(pkg).parts[:-1]
        if any(part.startswith(".") or part in _SKIP_DIRS for part in rel_parts):
            continue
        out.append(path)
    return out


def _is_bare_thread_pool_call(node: ast.Call) -> bool:
    if isinstance(node.func, ast.Name) and node.func.id == "ThreadPoolExecutor":
        return True
    return isinstance(node.func, ast.Attribute) and node.func.attr == "ThreadPoolExecutor"


def _external_io_call_kind(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name) and node.func.id == "urlopen":
        return "urlopen"
    if isinstance(node.func, ast.Attribute) and node.func.attr in ("Popen", "urlopen"):
        return node.func.attr
    return None


def audit_layer_a_io_and_thread_pools(root: Path | str) -> dict[str, Any]:
    """Layer A: Verify zero unregistered Popen/urlopen exits and zero bare ThreadPoolExecutor."""
    base = Path(root).resolve()
    reg_io = registered_external_io_paths()
    allowed_tp = allowed_bare_thread_pool_paths()
    violations: list[dict[str, Any]] = []
    scanned = 0
    for py_file in _iter_package_python_files(base):
        rel = py_file.relative_to(base).as_posix()
        scanned += 1
        try:
            tree = ast.parse(py_file.read_bytes(), filename=rel)
        except (OSError, SyntaxError) as exc:
            violations.append({"code": "ast_parse_error", "path": rel, "detail": str(exc)})
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if _is_bare_thread_pool_call(node) and rel not in allowed_tp:
                violations.append({
                    "code": "unpropagated_thread_pool_executor",
                    "path": rel,
                    "line": getattr(node, "lineno", 0),
                })
            io_kind = _external_io_call_kind(node)
            if io_kind is not None and rel not in reg_io:
                violations.append({
                    "code": "unregistered_external_io_exit",
                    "path": rel,
                    "line": getattr(node, "lineno", 0),
                    "call": io_kind,
                })
    return {"ok": not violations, "scanned_files": scanned, "violations": violations}


def audit_layer_b_capability_matrix(root: Path | str) -> dict[str, Any]:
    """Layer B: Verify `.synodx/completeness-manifest.json` (or packaged fallback) `trace_guard_matrix`."""
    base = Path(root).resolve()
    manifest_path = base / ".synodx" / "completeness-manifest.json"
    packaged_fallback = base / "synodx" / "runtime" / "data" / "golden_traces" / "trace-guard-matrix.json"
    violations: list[dict[str, Any]] = []
    if manifest_path.is_file():
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            return {"ok": False, "violations": [{"code": "invalid_completeness_manifest", "detail": str(exc)}]}
        norm, findings = validate_completeness_manifest(raw)
        for item in findings:
            violations.append({"code": "completeness_manifest_finding", "detail": item})
        matrix = norm.get("trace_guard_matrix") or ()
    elif packaged_fallback.is_file():
        try:
            raw = json.loads(packaged_fallback.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            return {"ok": False, "violations": [{"code": "invalid_packaged_trace_guard_matrix", "detail": str(exc)}]}
        matrix = tuple(raw.get("trace_guard_matrix") or ())
    else:
        return {"ok": True, "skipped": True, "reason": "no_completeness_manifest", "violations": []}
    if not matrix:
        violations.append({"code": "missing_trace_guard_matrix"})
        return {"ok": False, "violations": violations}

    seen_goldens: set[str] = set()
    seen_invs: set[str] = set()
    golden_dir = base / "synodx" / "runtime" / "data" / "golden_traces"
    for row in matrix:
        for gid in row.get("golden_ids") or ():
            seen_goldens.add(str(gid))
            if gid not in GOLDEN_IDS:
                violations.append({"code": "unknown_golden_id_in_matrix", "golden_id": gid})
            elif not (golden_dir / f"{gid}.json").is_file():
                violations.append({"code": "missing_packaged_golden_bundle", "golden_id": gid})
        for inv_id in (row.get("required_invariants") or row.get("invariant_ids") or ()):
            seen_invs.add(str(inv_id))
            if inv_id not in ALL_INVARIANT_IDS:
                violations.append({"code": "unknown_invariant_id_in_matrix", "invariant_id": inv_id})

    missing_goldens = sorted(set(GOLDEN_IDS) - seen_goldens)
    if missing_goldens:
        violations.append({"code": "uncovered_golden_ids_in_matrix", "missing": missing_goldens})
    missing_invs = sorted(set(ALL_INVARIANT_IDS) - seen_invs)
    if missing_invs:
        violations.append({"code": "uncovered_invariant_ids_in_matrix", "missing": missing_invs})
    return {
        "ok": not violations,
        "matrix_entries": len(matrix),
        "covered_goldens": len(seen_goldens),
        "covered_invariants": len(seen_invs),
        "violations": violations,
    }


def audit_trace_guard_coverage(root: Path | str) -> dict[str, Any]:
    """Run all three complementary Architecture-Update Synchronization Gate layers (A + B + C)."""
    base = Path(root).resolve()
    layer_a = audit_layer_a_io_and_thread_pools(base)
    layer_b = audit_layer_b_capability_matrix(base)
    layer_c = run_layer_c_dynamic_invariant_proofs()
    all_violations = [
        *({"layer": "A", **v} for v in layer_a["violations"]),
        *({"layer": "B", **v} for v in layer_b["violations"]),
        *({"layer": "C", **v} for v in layer_c["violations"]),
    ]
    return {
        "schema": TRACE_GUARD_GATE_SCHEMA,
        "ok": bool(layer_a["ok"] and layer_b["ok"] and layer_c["ok"]),
        "layer_a_io_and_pools": layer_a,
        "layer_b_capability_matrix": layer_b,
        "layer_c_dynamic_proofs": layer_c,
        "violations": all_violations,
    }
