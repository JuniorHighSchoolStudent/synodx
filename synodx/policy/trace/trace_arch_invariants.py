"""Layer 2: 22 deterministic architecture invariants registry and 4-state aggregator."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from synodx.policy.trace.trace_arch_invariants_core import (
    STATUS_FAIL,
    STATUS_INDETERMINATE,
    STATUS_NOT_APPLICABLE,
    STATUS_PASS,
    STATUS_PRIORITY,
    check_inv_01,
    check_inv_02,
    check_inv_03,
    check_inv_04,
    check_inv_05,
    check_inv_06,
    check_inv_07,
    check_inv_08,
    check_inv_09,
    check_inv_10,
    check_inv_11,
)
from synodx.policy.trace.trace_arch_invariants_ext import (
    check_inv_12,
    check_inv_13,
    check_inv_14,
    check_inv_15,
    check_inv_16,
    check_inv_17,
    check_inv_18,
    check_inv_19,
    check_inv_20,
    check_inv_21,
    check_inv_22,
)

TRACE_INVARIANT_REPORT_SCHEMA = "trace-invariant-report/1"

INVARIANT_CHECKERS: dict[str, Callable[..., dict[str, Any]]] = {
    "INV-01": check_inv_01,
    "INV-02": check_inv_02,
    "INV-03": check_inv_03,
    "INV-04": check_inv_04,
    "INV-05": check_inv_05,
    "INV-06": check_inv_06,
    "INV-07": check_inv_07,
    "INV-08": check_inv_08,
    "INV-09": check_inv_09,
    "INV-10": check_inv_10,
    "INV-11": check_inv_11,
    "INV-12": check_inv_12,
    "INV-13": check_inv_13,
    "INV-14": check_inv_14,
    "INV-15": check_inv_15,
    "INV-16": check_inv_16,
    "INV-17": check_inv_17,
    "INV-18": check_inv_18,
    "INV-19": check_inv_19,
    "INV-20": check_inv_20,
    "INV-21": check_inv_21,
    "INV-22": check_inv_22,
}

ALL_INVARIANT_IDS: tuple[str, ...] = tuple(INVARIANT_CHECKERS.keys())


def evaluate_single_invariant(
    inv_id: str,
    normalized_trace: Mapping[str, Any],
    *,
    viewer_outputs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    checker = INVARIANT_CHECKERS.get(inv_id)
    if checker is None:
        raise KeyError(f"unknown_invariant_id:{inv_id}")
    if inv_id == "INV-17":
        return checker(normalized_trace, viewer_outputs=viewer_outputs)
    return checker(normalized_trace)


def aggregate_invariant_statuses(
    results: Sequence[Mapping[str, Any]],
    *,
    required_invariants: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Aggregate 4-state verdicts under strict partial order FAIL > INDETERMINATE > PASS > NOT_APPLICABLE.

    A confirmed FAIL always dominates and is NEVER masked by INDETERMINATE elsewhere.
    """
    req_set = set(required_invariants or ())
    by_id = {str(r["invariant_id"]): dict(r) for r in results}
    failed = [r for r in results if r["status"] == STATUS_FAIL]
    indeterminate = [r for r in results if r["status"] == STATUS_INDETERMINATE]
    passed = [r for r in results if r["status"] == STATUS_PASS]
    not_applicable = [r for r in results if r["status"] == STATUS_NOT_APPLICABLE]

    missing_required_as_na = [
        inv_id for inv_id in sorted(req_set)
        if inv_id in by_id and by_id[inv_id]["status"] == STATUS_NOT_APPLICABLE
    ]
    required_indet = [
        r["invariant_id"] for r in indeterminate if (not req_set or r["invariant_id"] in req_set)
    ]

    if failed:
        overall = STATUS_FAIL
        ok = False
    elif required_indet or missing_required_as_na:
        overall = "blocked_indeterminate"
        ok = False
    else:
        overall = STATUS_PASS
        ok = True

    highest_status = STATUS_NOT_APPLICABLE
    for row in results:
        st = str(row["status"])
        if STATUS_PRIORITY.get(st, 0) > STATUS_PRIORITY.get(highest_status, 0):
            highest_status = st

    return {
        "overall_status": overall,
        "highest_status": highest_status,
        "ok": ok,
        "counts": {
            STATUS_FAIL: len(failed),
            STATUS_INDETERMINATE: len(indeterminate),
            STATUS_PASS: len(passed),
            STATUS_NOT_APPLICABLE: len(not_applicable),
        },
        "failed_invariants": [r["invariant_id"] for r in failed],
        "indeterminate_invariants": [r["invariant_id"] for r in indeterminate],
        "required_not_applicable": missing_required_as_na,
    }


def evaluate_all_invariants(
    normalized_trace: Mapping[str, Any],
    *,
    required_invariants: Sequence[str] | None = None,
    viewer_outputs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate all 22 invariants over a normalized trace and return structured report."""
    results = [
        evaluate_single_invariant(inv_id, normalized_trace, viewer_outputs=viewer_outputs)
        for inv_id in ALL_INVARIANT_IDS
    ]
    summary = aggregate_invariant_statuses(results, required_invariants=required_invariants)
    return {
        "schema": TRACE_INVARIANT_REPORT_SCHEMA,
        "run_id": normalized_trace.get("run_id"),
        "completeness_level": normalized_trace.get("completeness_level", "unknown"),
        **summary,
        "results": results,
    }
