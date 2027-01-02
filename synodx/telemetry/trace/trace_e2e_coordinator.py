"""Layer 5: Trace E2E Coordinator bridging L4 Harness and L5 Audit/Diff/Fleet (ZERO L6 imports)."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from synodx.orchestration.pipeline.trace_e2e_dry_run_harness import (
    GOLDEN_IDS,
    HERMETIC_GIT_GOLDENS,
    run_golden_scenario_dry_run,
)
from synodx.policy.trace.trace_diff_engine import diff_traces
from synodx.telemetry.trace.trace_fleet_analyzer import analyze_trace_fleet
from synodx.telemetry.trace.trace_invariant_auditor import audit_trace
from synodx.telemetry.trace.trace_normalizer import normalize_trace_dict, normalize_trace_path

GOLDEN_MATRIX_REPORT_SCHEMA = "golden-trace-matrix-report/1"


def builtin_golden_traces_dir() -> Path:
    """Resolve packaged built-in golden trace bundles inside the installed synodx wheel/tree."""
    return Path(__file__).resolve().parents[2] / "runtime" / "data" / "golden_traces"


def load_builtin_golden_bundles() -> list[dict[str, Any]]:
    """Load all packaged G-01..G-12 golden trace bundles (works offline inside clean wheel venv)."""
    folder = builtin_golden_traces_dir()
    if not folder.is_dir():
        return []
    bundles: list[dict[str, Any]] = []
    for path in sorted(folder.glob("G-*.json")):
        bundles.append(json.loads(path.read_text(encoding="utf-8")))
    return bundles


def run_and_audit_golden(
    golden_id: str,
    *,
    mode: str = "no_subprocess_isolated_fs",
    viewer_projector_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute one Golden scenario through L4 real-entrypoint harness and audit all 22 invariants."""
    raw = run_golden_scenario_dry_run(golden_id, mode=mode)
    audit = audit_trace(
        raw,
        required_invariants=raw["required_invariants"],
        viewer_projector_fn=viewer_projector_fn,
        raw_viewer_source=raw.get("raw_viewer_source"),
    )
    return {
        "golden_id": golden_id,
        "mode": mode,
        "run_id": raw["run_id"],
        "seam_invocation_count": raw["seam_invocation_count"],
        "ok": audit["ok"],
        "overall_status": audit["overall_status"],
        "audit": audit,
        "bundle": raw["bundle"],
        "raw": raw,
    }


def run_golden_matrix(
    *,
    golden_ids: Sequence[str] | None = None,
    mode: str = "no_subprocess_isolated_fs",
    viewer_projector_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run and audit the selected (or full 12-entry) Golden Trace Matrix."""
    targets = tuple(golden_ids) if golden_ids is not None else GOLDEN_IDS
    reports: list[dict[str, Any]] = []
    traces_for_fleet: list[dict[str, Any]] = []
    for gid in targets:
        eff_mode = mode if (mode == "no_subprocess_isolated_fs" or gid in HERMETIC_GIT_GOLDENS) else "no_subprocess_isolated_fs"
        rep = run_and_audit_golden(gid, mode=eff_mode, viewer_projector_fn=viewer_projector_fn)
        reports.append({
            "golden_id": rep["golden_id"],
            "mode": rep["mode"],
            "run_id": rep["run_id"],
            "ok": rep["ok"],
            "overall_status": rep["overall_status"],
            "seam_invocation_count": rep["seam_invocation_count"],
            "failed_invariants": rep["audit"]["failed_invariants"],
            "indeterminate_invariants": rep["audit"]["indeterminate_invariants"],
            "required_not_applicable": rep["audit"]["required_not_applicable"],
        })
        traces_for_fleet.append(rep["raw"])
    fleet = analyze_trace_fleet(traces_for_fleet)
    all_ok = all(item["ok"] for item in reports)
    return {
        "schema": GOLDEN_MATRIX_REPORT_SCHEMA,
        "mode": mode,
        "ok": all_ok,
        "total": len(reports),
        "passed": sum(1 for item in reports if item["ok"]),
        "failed": sum(1 for item in reports if not item["ok"]),
        "reports": reports,
        "fleet": fleet,
    }


def diff_trace_sources(
    baseline: Mapping[str, Any] | Path | str,
    candidate: Mapping[str, Any] | Path | str,
    *,
    mode: str = "cross_version",
) -> dict[str, Any]:
    """Normalize and run 2-phase structural diff across two trace paths or dicts."""
    base_norm = normalize_trace_dict(baseline) if isinstance(baseline, Mapping) else normalize_trace_path(baseline)
    cand_norm = normalize_trace_dict(candidate) if isinstance(candidate, Mapping) else normalize_trace_path(candidate)
    return diff_traces(base_norm, cand_norm, mode=mode)
