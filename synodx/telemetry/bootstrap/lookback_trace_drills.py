"""Layer 5 Lookback Axis 4 integration for deterministic Trace Functional Dry-Runs.

Connects L4 ``run_single_trace_fixture_dry_run`` with L5 consumers
(``build_trace_timeline`` operator/viewer parity, ``plan_coordination_lifecycle_exit``)
and enforces ``disabled`` / ``draining`` soft-plugin lifecycle states.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from synodx.orchestration.pipeline.trace_functional_dry_run_runner import (
    run_single_trace_fixture_dry_run,
)
from synodx.policy.lifecycle.lookback_contract_policy import LOOKBACK_PLUGIN_ID
from synodx.policy.trace.builtin_trace_fixtures import load_builtin_trace_fixtures
from synodx.policy.trace.trace_dry_run_fixture_contract import (
    TraceFixtureContractError,
    scan_fixture_sanitization_violations,
    validate_trace_dry_run_fixture,
)
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain
from synodx.telemetry.gc.coordination_exit_orchestrator import (
    plan_coordination_lifecycle_exit,
)
from synodx.telemetry.trace.trace_e2e_coordinator import run_golden_matrix
from synodx.telemetry.trace.trace_timeline_entrypoint import build_trace_timeline


class LookbackTraceDrillError(ValueError):
    """Raised when an explicit ``--trace-fixtures-dir`` is missing, unsafe, or invalid."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


def resolve_trace_drills_lifecycle_state(
    effective_config: Mapping | None,
    *,
    in_flight_attempts: int = 0,
) -> str:
    """Return ``enabled``, ``draining``, or ``disabled`` for Axis 4 trace drills."""
    cfg = effective_config if isinstance(effective_config, Mapping) else {}
    plugin_cfgs = cfg.get("plugin_configs")
    lb_cfg = plugin_cfgs.get(LOOKBACK_PLUGIN_ID) if isinstance(plugin_cfgs, Mapping) else None
    if isinstance(lb_cfg, Mapping) and lb_cfg.get("enabled") is False:
        return "draining" if int(in_flight_attempts or 0) > 0 else "disabled"
    return "enabled"


def observe_l5_trace_and_lifecycle(sandbox_repo: Path, _fixture: dict, _base_outcome: dict) -> dict:
    """Run L5 timeline projection, viewer redaction check, and lifecycle exit planner."""
    op_tl = build_trace_timeline(sandbox_repo, project_id="dryrun-proj", actor_role="operator")
    vw_tl = build_trace_timeline(sandbox_repo, project_id="dryrun-proj", actor_role="viewer")
    viewer_leaks = scan_fixture_sanitization_violations(vw_tl)
    has_raw_detail = any(
        isinstance(sp, Mapping) and ("raw_detail" in sp or "pool" in sp or "model" in sp)
        for sp in (vw_tl.get("spans") or ())
    )
    eligible_ids: list[str] = []
    protected_ids: list[str] = []
    if (sandbox_repo / "coordination" / "requests").is_dir():
        exit_plan = plan_coordination_lifecycle_exit(sandbox_repo, keep_recent=0)
        eligible_ids = sorted(str(x) for x in (exit_plan.get("eligible_request_ids") or ()))
        protected_ids = sorted(
            str(item.get("request_id"))
            for item in (exit_plan.get("protected_requests") or ())
            if isinstance(item, Mapping) and item.get("request_id")
        )
    return {
        "timeline_span_count": len(op_tl.get("spans") or ()),
        "viewer_redaction_clean": (not viewer_leaks and not has_raw_detail),
        "lifecycle_exit_eligible_ids": eligible_ids,
        "lifecycle_exit_protected_ids": protected_ids,
    }


def load_external_trace_fixtures(trace_fixtures_dir: Path | str) -> list[dict]:
    """Load and validate ``*.json`` fixtures from an explicit user-supplied directory."""
    folder = Path(trace_fixtures_dir)
    reject_reparse_chain(folder)
    if is_reparse_point(folder) or not folder.is_dir():
        raise LookbackTraceDrillError("trace_fixtures_dir_not_found", str(folder))
    files = sorted(p for p in folder.glob("*.json") if p.is_file() and not is_reparse_point(p))
    if not files:
        raise LookbackTraceDrillError("trace_fixtures_dir_empty", str(folder))
    loaded: list[dict] = []
    for path in files:
        reject_reparse_chain(path)
        try:
            doc = json.loads(path.read_text(encoding="utf-8-sig"))
            loaded.append(validate_trace_dry_run_fixture(doc))
        except (OSError, UnicodeError, ValueError, TraceFixtureContractError) as exc:
            code = getattr(exc, "code", "trace_fixture_invalid")
            raise LookbackTraceDrillError(code, f"{path.name}: {exc}") from exc
    return loaded


def run_lookback_golden_trace_guard(
    *,
    effective_config: Mapping | None = None,
    replay_mode: str = "no_subprocess_isolated_fs",
    in_flight_attempts: int = 0,
    viewer_projector_fn=None,
) -> tuple[dict, list[dict]]:
    """Run real-entrypoint 12-Golden architecture guard matrix for Lookback Axis 4."""
    state = resolve_trace_drills_lifecycle_state(effective_config, in_flight_attempts=in_flight_attempts)
    if state in ("disabled", "draining"):
        return {"trace_guard_state": state, "replay_mode": replay_mode, "total": 0, "passed": 0, "failed": 0, "reports": []}, []
    matrix = run_golden_matrix(mode=replay_mode, viewer_projector_fn=viewer_projector_fn)
    findings = [
        {
            "axis": "a4",
            "severity": "Blocker",
            "code": "golden_trace_invariant_violation",
            "target": row["golden_id"],
            "detail": f"status={row['overall_status']} failed={row['failed_invariants']} indet={row['indeterminate_invariants']}",
        }
        for row in matrix["reports"]
        if not row["ok"]
    ]
    return {"trace_guard_state": state, **matrix}, findings


def run_lookback_trace_functional_drills(
    _project_root: Path | str,
    *,
    effective_config: Mapping | None = None,
    trace_fixtures_dir: Path | str | None = None,
    replay_mode: str = "no_subprocess_isolated_fs",
    in_flight_attempts: int = 0,
    observer_fn=observe_l5_trace_and_lifecycle,
) -> tuple[dict, list[dict]]:
    """Run built-in + optional external trace functional dry-runs for Lookback Axis 4."""
    state = resolve_trace_drills_lifecycle_state(
        effective_config, in_flight_attempts=in_flight_attempts,
    )
    if state in ("disabled", "draining"):
        return {
            "trace_drills_state": state,
            "replay_mode": replay_mode,
            "fixtures_run": 0,
            "passed_count": 0,
            "drift_count": 0,
            "reports": [],
        }, []
    fixtures = list(load_builtin_trace_fixtures())
    if trace_fixtures_dir is not None:
        fixtures.extend(load_external_trace_fixtures(trace_fixtures_dir))
    reports: list[dict] = []
    findings: list[dict] = []
    passed_count = 0
    for fx in fixtures:
        rep = run_single_trace_fixture_dry_run(
            fx, replay_mode=replay_mode, post_replay_observer_fn=observer_fn,
        )
        reports.append({
            "fixture_id": rep["fixture_id"],
            "category": rep["category"],
            "status": rep["status"],
            "subprocess_spawn_count": rep["subprocess_spawn_count"],
            "trajectory_drift_count": len(rep["trajectory_drifts"]),
            "outcome_drift_count": len(rep["outcome_drifts"]),
        })
        if rep["ok"]:
            passed_count += 1
            continue
        drifts = [*rep["trajectory_drifts"], *rep["outcome_drifts"]]
        summary = "; ".join(f"{d.get('track')}.{d.get('invariant')}" for d in drifts[:4])
        findings.append({
            "axis": "a4",
            "severity": "Major",
            "code": "trace_functional_dry_run_drift",
            "target": rep["fixture_id"],
            "detail": summary or "trace functional dry-run drift",
        })
    drift_count = len(fixtures) - passed_count
    return {
        "trace_drills_state": state,
        "replay_mode": replay_mode,
        "fixtures_run": len(fixtures),
        "passed_count": passed_count,
        "drift_count": drift_count,
        "reports": reports,
    }, findings
