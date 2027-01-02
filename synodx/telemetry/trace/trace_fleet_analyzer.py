"""Layer 5: Fleet attribution analyzer across normalized traces (3 denominators + honest HarnessTax)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from synodx.telemetry.trace.trace_normalizer import normalize_trace_dict

TRACE_FLEET_REPORT_SCHEMA = "trace-fleet-report/1"


def _trace_metrics(normalized: Mapping[str, Any]) -> dict[str, Any]:
    events = list(normalized.get("events") or ())
    invocations = [ev for ev in events if isinstance(ev, Mapping) and ev.get("kind") == "model.invocation"]
    routing = [ev for ev in events if isinstance(ev, Mapping) and ev.get("kind") == "routing.decision"]
    annotations = [ev for ev in events if isinstance(ev, Mapping) and ev.get("kind") == "trajectory.annotation"]

    task_ids = {str(ev.get("task_id") or ev.get("trace_id") or normalized.get("run_id")) for ev in events}
    logical_attempts = {
        (str(ev.get("logical_operation_id") or ""), int(ev.get("attempt_ordinal") or 1))
        for ev in invocations
    }
    escalated = any(
        bool((ev.get("payload") or {}).get("escalated_from"))
        for ev in routing
    )
    self_corrected = any(
        str((ev.get("payload") or {}).get("verdict") or "") == "CHANGES_REQUESTED"
        for ev in events if isinstance(ev, Mapping) and ev.get("kind") == "review.governance_action"
    )
    hpf_status = "none"
    for ev in annotations:
        st = (ev.get("payload") or {}).get("human_post_fix_status")
        if st in ("human_post_fix_confirmed", "human_post_fix_candidate"):
            hpf_status = st
            break

    known_cost_calls = 0
    known_cost_usd = 0.0
    harness_cost_usd = 0.0
    has_harness_breakdown = False
    for ev in invocations:
        p = ev.get("payload") or {}
        usd = p.get("estimated_usd")
        if isinstance(usd, (int, float)) and not isinstance(usd, bool):
            known_cost_calls += 1
            known_cost_usd += float(usd)
            if str((ev.get("actor") or {}).get("role_slot") or "").startswith(("REVIEW", "SUP", "ADVISORY")):
                harness_cost_usd += float(usd)
                has_harness_breakdown = True

    return {
        "run_id": normalized.get("run_id"),
        "completeness_level": normalized.get("completeness_level", "unknown"),
        "task_count": max(1, len(task_ids)) if events else 0,
        "logical_attempt_count": len(logical_attempts),
        "physical_call_count": len(invocations),
        "escalated": escalated,
        "self_corrected": self_corrected,
        "human_post_fix_status": hpf_status,
        "known_cost_calls": known_cost_calls,
        "known_cost_usd": round(known_cost_usd, 6),
        "harness_cost_usd": round(harness_cost_usd, 6),
        "has_harness_breakdown": has_harness_breakdown,
    }


def analyze_trace_fleet(traces: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate normalized traces with explicit 3-denominator accounting and honest HarnessTax."""
    normalized_list = [normalize_trace_dict(t) for t in traces]
    per_run = [_trace_metrics(n) for n in normalized_list]
    total_runs = len(per_run)
    total_tasks = sum(r["task_count"] for r in per_run)
    total_logical = sum(r["logical_attempt_count"] for r in per_run)
    total_physical = sum(r["physical_call_count"] for r in per_run)
    total_known_calls = sum(r["known_cost_calls"] for r in per_run)
    total_known_usd = round(sum(r["known_cost_usd"] for r in per_run), 6)
    total_harness_usd = round(sum(r["harness_cost_usd"] for r in per_run), 6)
    replay_complete_runs = sum(1 for r in per_run if r["completeness_level"] == "replay_complete")

    escalated_runs = sum(1 for r in per_run if r["escalated"])
    self_corrected_runs = sum(1 for r in per_run if r["self_corrected"])
    hpf_candidate_runs = sum(1 for r in per_run if r["human_post_fix_status"] == "human_post_fix_candidate")
    hpf_confirmed_runs = sum(1 for r in per_run if r["human_post_fix_status"] == "human_post_fix_confirmed")

    all_costs_known = total_physical > 0 and total_known_calls == total_physical and total_known_usd > 0.0
    any_harness = any(r["has_harness_breakdown"] for r in per_run)
    harness_tax: float | str = (
        round(total_harness_usd / total_known_usd, 4) if (all_costs_known and any_harness) else "unknown"
    )

    return {
        "schema": TRACE_FLEET_REPORT_SCHEMA,
        "run_count": total_runs,
        "denominators": {
            "by_task": total_tasks,
            "by_logical_attempt": total_logical,
            "by_physical_call": total_physical,
        },
        "trajectory_tags": {
            "escalated_runs": escalated_runs,
            "self_corrected_runs": self_corrected_runs,
            "human_post_fix_candidate": hpf_candidate_runs,
            "human_post_fix_confirmed": hpf_confirmed_runs,
        },
        "coverage": {
            "replay_complete_ratio": round(replay_complete_runs / total_runs, 4) if total_runs else 0.0,
            "known_cost_ratio": round(total_known_calls / total_physical, 4) if total_physical else 0.0,
        },
        "cost_summary": {
            "known_cost_usd": total_known_usd,
            "harness_cost_usd": total_harness_usd,
            "harness_tax": harness_tax,
        },
        "runs": per_run,
    }
