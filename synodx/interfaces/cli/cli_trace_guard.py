"""Layer 6: CLI handlers for `analytics --trace-audit`, `--trace-diff`, and `--trace-fleet`."""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from synodx.interfaces.cli.cli_json_and_parsers import _emit_json
from synodx.interfaces.dashboard.dashboard_viewer_redaction import redact_snapshot_for_viewer
from synodx.storage.ledgers.store_trace_events import list_trace_runs, read_trace_events
from synodx.telemetry.trace.trace_e2e_coordinator import (
    diff_trace_sources,
    load_builtin_golden_bundles,
    run_and_audit_golden,
    run_golden_matrix,
)
from synodx.telemetry.trace.trace_fleet_analyzer import analyze_trace_fleet
from synodx.telemetry.trace.trace_invariant_auditor import audit_trace


def project_viewer_surface(raw_source: Mapping[str, Any]) -> dict[str, Any]:
    """Real L6 viewer projector injected into L5 coordinators/auditors via callback."""
    snapshot_in = {
        "schema": "dashboard-snapshot/1",
        "project_id": str(raw_source.get("project_id") or "proj"),
        "mode": str(raw_source.get("mode") or "observe"),
        "summary": {k: v for k, v in raw_source.items() if k not in ("raw_pool", "raw_model", "pool_id", "model_id", "raw_detail")},
    }
    projected = redact_snapshot_for_viewer(snapshot_in)
    return {"surface": "dashboard_viewer_redaction", "payload": projected}


def _emit_report(args, payload: Mapping[str, Any], summary_text: str) -> None:
    if getattr(args, "as_json", False) or getattr(args, "format", None) == "json" or getattr(args, "output", None) is not None:
        _emit_json(dict(payload), getattr(args, "output", None))
    else:
        sys.stdout.write(summary_text + "\n")


def execute_analytics_trace_audit(args) -> int:
    trace_file = getattr(args, "trace_file", None)
    golden_id = getattr(args, "golden_id", None)
    replay_mode = getattr(args, "replay_mode", None) or "no_subprocess_isolated_fs"
    try:
        if trace_file is not None:
            report = audit_trace(Path(trace_file), viewer_projector_fn=project_viewer_surface)
            text = f"trace-audit: run={report.get('run_id')} status={report.get('overall_status')} failed={report.get('failed_invariants')}"
            _emit_report(args, report, text)
            return 0 if report.get("ok") else 1
        if golden_id:
            rep = run_and_audit_golden(str(golden_id), mode=replay_mode, viewer_projector_fn=project_viewer_surface)
            out = {k: v for k, v in rep.items() if k not in ("raw", "bundle")}
            text = f"trace-audit[{golden_id}]: status={out['overall_status']} mode={out['mode']}"
            _emit_report(args, out, text)
            return 0 if out["ok"] else 1
        matrix = run_golden_matrix(mode=replay_mode, viewer_projector_fn=project_viewer_surface)
        text = f"trace-audit-matrix: {matrix['passed']}/{matrix['total']} passed (mode={matrix['mode']})"
        _emit_report(args, matrix, text)
        return 0 if matrix["ok"] else 1
    except (OSError, ValueError, KeyError) as exc:
        payload = {"ok": False, "status": "error", "error_code": "trace_audit_failed", "error": str(exc)}
        _emit_report(args, payload, f"trace_audit_failed: {exc}")
        return 2


def execute_analytics_trace_diff(args) -> int:
    baseline = getattr(args, "baseline", None)
    candidate = getattr(args, "candidate", None)
    diff_mode = getattr(args, "diff_mode", None) or "cross_version"
    if baseline is None or candidate is None:
        payload = {"ok": False, "status": "error", "error_code": "trace_diff_paths_required", "error": "--baseline and --candidate are required"}
        _emit_report(args, payload, "trace_diff_paths_required: --baseline and --candidate are required")
        return 2
    try:
        report = diff_trace_sources(Path(baseline), Path(candidate), mode=diff_mode)
    except (OSError, ValueError) as exc:
        payload = {"ok": False, "status": "error", "error_code": "trace_diff_failed", "error": str(exc)}
        _emit_report(args, payload, f"trace_diff_failed: {exc}")
        return 2
    text = f"trace-diff: mode={report['mode']} equivalent={report['equivalent']} call_delta={report['cost_and_call_deltas']['physical_call_delta']}"
    _emit_report(args, report, text)
    return 0


def execute_analytics_trace_fleet(args) -> int:
    root = Path(getattr(args, "project_root", Path(".")))
    trace_file = getattr(args, "trace_file", None)
    traces: list[dict[str, Any]] = []
    try:
        if trace_file is not None:
            p = Path(trace_file)
            if p.is_dir():
                for child in sorted(p.glob("*.json")):
                    traces.append(json.loads(child.read_text(encoding="utf-8-sig")))
            else:
                traces.append(json.loads(p.read_text(encoding="utf-8-sig")))
        else:
            run_ids = list_trace_runs(root)
            if run_ids:
                traces = [read_trace_events(root, rid) for rid in run_ids]
            else:
                traces = load_builtin_golden_bundles()
        report = analyze_trace_fleet(traces)
    except (OSError, ValueError) as exc:
        payload = {"ok": False, "status": "error", "error_code": "trace_fleet_failed", "error": str(exc)}
        _emit_report(args, payload, f"trace_fleet_failed: {exc}")
        return 2
    denom = report["denominators"]
    text = (
        f"trace-fleet: runs={report['run_count']} tasks={denom['by_task']} "
        f"logical={denom['by_logical_attempt']} physical={denom['by_physical_call']} "
        f"harness_tax={report['cost_summary']['harness_tax']}"
    )
    _emit_report(args, report, text)
    return 0
