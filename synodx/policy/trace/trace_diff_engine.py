"""Layer 2: Two-phase trace Diff engine immune to random attempt_id UUIDs and parallel reorder."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

TRACE_DIFF_REPORT_SCHEMA = "trace-diff-report/1"
DIFF_MODES = frozenset({"exact_replay", "cross_version"})


def _op_signature(event: Mapping[str, Any], *, mode: str) -> tuple[Any, ...]:
    op_id = str(event.get("logical_operation_id") or "")
    if mode == "exact_replay":
        return (op_id, int(event.get("attempt_ordinal") or 1))
    payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
    parents = tuple(sorted(str(p) for p in (payload.get("parent_logical_operation_ids") or ())))
    return (op_id, parents)


def _retry_key(event: Mapping[str, Any]) -> tuple[int, str, str]:
    actor = event.get("actor") if isinstance(event.get("actor"), Mapping) else {}
    payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
    return (
        int(event.get("attempt_ordinal") or 1),
        str(actor.get("role_slot") or ""),
        str(payload.get("escalated_from") or ""),
    )


def _semantic_fingerprint(event: Mapping[str, Any]) -> dict[str, Any]:
    actor = event.get("actor") if isinstance(event.get("actor"), Mapping) else {}
    payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
    return {
        "kind": event.get("kind"),
        "role_slot": actor.get("role_slot"),
        "pool": actor.get("pool"),
        "model": actor.get("model"),
        "origin_family": actor.get("origin_family"),
        "verdict": payload.get("verdict"),
        "decision": payload.get("decision"),
        "error_code": payload.get("error_code"),
        "compiled_prefix_sha256": payload.get("compiled_prefix_sha256"),
        "credit_multiplier": payload.get("credit_multiplier"),
        "ok": payload.get("ok"),
    }


def _group_events(events: Sequence[Mapping[str, Any]], *, mode: str) -> dict[tuple[Any, ...], list[dict[str, Any]]]:
    grouped: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    for ev in events:
        if not isinstance(ev, Mapping):
            continue
        grouped[_op_signature(ev, mode=mode)].append(dict(ev))
    return dict(grouped)


def _pair_intra_operation(
    op_key: tuple[Any, ...],
    base_rows: list[dict[str, Any]],
    cand_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    base_by_retry: dict[tuple[int, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    cand_by_retry: dict[tuple[int, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in base_rows:
        base_by_retry[(*_retry_key(row), str(row.get("kind") or ""))].append(row)
    for row in cand_rows:
        cand_by_retry[(*_retry_key(row), str(row.get("kind") or ""))].append(row)

    all_keys = sorted(set(base_by_retry) | set(cand_by_retry))
    semantic_changes: list[dict[str, Any]] = []
    added_retries: list[dict[str, Any]] = []
    removed_retries: list[dict[str, Any]] = []
    incomparable: list[dict[str, Any]] = []

    for rkey in all_keys:
        b_list = base_by_retry.get(rkey, [])
        c_list = cand_by_retry.get(rkey, [])
        if len(b_list) > 1 or len(c_list) > 1:
            if len(b_list) != len(c_list):
                incomparable.append({
                    "operation": list(op_key),
                    "retry_key": list(rkey),
                    "incomparable_reason": "ambiguous_multiplicity_in_retry_slot",
                    "baseline_count": len(b_list),
                    "candidate_count": len(c_list),
                })
                continue
        for idx in range(max(len(b_list), len(c_list))):
            if idx >= len(b_list):
                added_retries.append({"operation": list(op_key), "retry_key": list(rkey), "candidate": _semantic_fingerprint(c_list[idx])})
                continue
            if idx >= len(c_list):
                removed_retries.append({"operation": list(op_key), "retry_key": list(rkey), "baseline": _semantic_fingerprint(b_list[idx])})
                continue
            bf = _semantic_fingerprint(b_list[idx])
            cf = _semantic_fingerprint(c_list[idx])
            if bf != cf:
                changed_fields = {k: {"baseline": bf[k], "candidate": cf[k]} for k in bf if bf[k] != cf[k]}
                semantic_changes.append({"operation": list(op_key), "retry_key": list(rkey), "changed_fields": changed_fields})
    return {
        "semantic_changes": semantic_changes,
        "added_retries": added_retries,
        "removed_retries": removed_retries,
        "incomparable": incomparable,
    }


def _call_and_cost_summary(events: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    calls = [ev for ev in events if isinstance(ev, Mapping) and ev.get("kind") == "model.invocation"]
    known_cost = 0.0
    unknown_cost_calls = 0
    for ev in calls:
        p = ev.get("payload") if isinstance(ev.get("payload"), Mapping) else {}
        usd = p.get("estimated_usd")
        if isinstance(usd, (int, float)) and not isinstance(usd, bool):
            known_cost += float(usd)
        else:
            unknown_cost_calls += 1
    return {"physical_call_count": len(calls), "known_cost_usd": round(known_cost, 6), "unknown_cost_calls": unknown_cost_calls}


def diff_traces(
    baseline_trace: Mapping[str, Any],
    candidate_trace: Mapping[str, Any],
    *,
    mode: str = "cross_version",
) -> dict[str, Any]:
    """Run two-phase structural & semantic diff across baseline and candidate traces."""
    if mode not in DIFF_MODES:
        raise ValueError(f"unsupported_diff_mode:{mode}")
    b_events = list(baseline_trace.get("events") or ())
    c_events = list(candidate_trace.get("events") or ())
    b_groups = _group_events(b_events, mode=mode)
    c_groups = _group_events(c_events, mode=mode)

    all_ops = sorted(set(b_groups) | set(c_groups), key=lambda k: repr(k))
    added_ops: list[list[Any]] = []
    removed_ops: list[list[Any]] = []
    semantic_changes: list[dict[str, Any]] = []
    added_retries: list[dict[str, Any]] = []
    removed_retries: list[dict[str, Any]] = []
    incomparable: list[dict[str, Any]] = []

    for op_key in all_ops:
        if op_key not in b_groups:
            added_ops.append(list(op_key))
            continue
        if op_key not in c_groups:
            removed_ops.append(list(op_key))
            continue
        paired = _pair_intra_operation(op_key, b_groups[op_key], c_groups[op_key])
        semantic_changes.extend(paired["semantic_changes"])
        added_retries.extend(paired["added_retries"])
        removed_retries.extend(paired["removed_retries"])
        incomparable.extend(paired["incomparable"])

    b_stats = _call_and_cost_summary(b_events)
    c_stats = _call_and_cost_summary(c_events)
    equivalent = not (added_ops or removed_ops or semantic_changes or added_retries or removed_retries or incomparable)
    return {
        "schema": TRACE_DIFF_REPORT_SCHEMA,
        "mode": mode,
        "baseline_run_id": baseline_trace.get("run_id"),
        "candidate_run_id": candidate_trace.get("run_id"),
        "equivalent": equivalent,
        "incomparable_reason": incomparable[0]["incomparable_reason"] if incomparable else None,
        "added_operations": added_ops,
        "removed_operations": removed_ops,
        "semantic_changes": semantic_changes,
        "added_retries": added_retries,
        "removed_retries": removed_retries,
        "incomparable_items": incomparable,
        "cost_and_call_deltas": {
            "physical_call_delta": c_stats["physical_call_count"] - b_stats["physical_call_count"],
            "known_cost_usd_delta": round(c_stats["known_cost_usd"] - b_stats["known_cost_usd"], 6),
            "baseline": b_stats,
            "candidate": c_stats,
        },
    }
