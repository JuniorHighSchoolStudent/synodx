"""Extracted submodule ``trace_mobile_usage`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from synodx.policy.routing.cost_quota_policy import (
    COST_ESTIMATE_SCHEMA,
    derive_usage_total_tokens,
    resolve_effective_record_cost,
)
from synodx.runtime.discovery.runtime_usage_extractor import USAGE_SCHEMA as _USAGE_SCHEMA
from synodx.policy.trace.trace_unified_helpers import (
    _duration_value,
    _number,
    _seconds_to_ms,
    _text,
)

from synodx.telemetry.trace.trace_dispatch_collector import (
    _MOBILE_TOKEN_FIELDS,
    _mobile_attempt_entries,
    _mobile_is_model_call,
    _mobile_status,
    _mobile_token_int,
)


def _mobile_executed_attempts(
    attempts: list[tuple[int, Mapping]],
) -> list[tuple[Mapping, Mapping]]:
    executed: list[tuple[Mapping, Mapping]] = []
    for _index, attempt in attempts:
        raw_usage = attempt.get("token_usage")
        usage = raw_usage if isinstance(raw_usage, Mapping) else {}
        if (attempt.get("process_spawned") is True
                or usage.get("usage_source") == "runtime_reported"):
            executed.append((attempt, usage))
    return executed


def _mobile_inclusion_semantics(
    executed: list[tuple[Mapping, Mapping]], count_field: str, flag: str,
) -> tuple[bool, bool]:
    states: list[bool | None] = []
    for _attempt, usage in executed:
        count = usage.get(count_field)
        if not (_mobile_token_int(count) and count > 0):
            continue
        known = usage.get(flag + "_known") is True
        value = usage.get(flag)
        states.append(value if known and isinstance(value, bool) else None)
    if not states or states[0] is None:
        return False, False
    if all(state == states[0] for state in states):
        return states[0], True
    return False, False


def _mobile_aggregate_token_usage(
    attempts: list[tuple[int, Mapping]],
) -> dict:
    executed = _mobile_executed_attempts(attempts)
    totals = {key: None for key in _MOBILE_TOKEN_FIELDS}
    usage_source = "unknown"
    for _attempt, usage in executed:
        if usage.get("usage_source") == "runtime_reported":
            usage_source = "runtime_reported"
        for key in _MOBILE_TOKEN_FIELDS:
            if key == "total_tokens":
                continue
            value = usage.get(key)
            if _mobile_token_int(value):
                totals[key] = value if totals[key] is None else totals[key] + value
    if executed:
        derived = [derive_usage_total_tokens(usage)
                   for _attempt, usage in executed]
        if all(_mobile_token_int(value) for value in derived):
            totals["total_tokens"] = sum(derived)
    cached, cached_known = _mobile_inclusion_semantics(
        executed, "cached_input_tokens", "input_includes_cached")
    reasoning, reasoning_known = _mobile_inclusion_semantics(
        executed, "reasoning_tokens", "output_includes_reasoning")
    return {
        "schema": _USAGE_SCHEMA,
        "usage_source": usage_source,
        **totals,
        "input_includes_cached": cached,
        "input_includes_cached_known": cached_known,
        "output_includes_reasoning": reasoning,
        "output_includes_reasoning_known": reasoning_known,
    }


def _mobile_cost_state(estimate: object) -> tuple[str, float | None]:
    if not isinstance(estimate, Mapping):
        return "unknown", None
    source = estimate.get("cost_source")
    cost = estimate.get("cost_usd")
    if source == "free_tier_policy":
        if _number(cost) and float(cost) == 0.0:
            return "free_tier_policy", 0.0
        return "unknown", None
    if source in ("pricing_table", "public_prior_pricing"):
        if _number(cost) and float(cost) >= 0:
            return source, float(cost)
        return "unknown", None
    if source == "total_tokens_unsplit" and cost is None:
        return "total_tokens_unsplit", None
    return "unknown", None


def _mobile_aggregate_cost_estimate(
    costs: list[object], usage_source: str,
) -> dict:
    items = list(costs) if isinstance(costs, (list, tuple)) else []
    states = [_mobile_cost_state(item) for item in items]
    sources = [source for source, _amount in states]
    known_values = [amount for _source, amount in states if amount is not None]

    def build(source: str, cost_usd: float | None) -> dict:
        return {
            "schema": COST_ESTIMATE_SCHEMA, "usage_source": usage_source,
            "cost_source": source, "cost_usd": cost_usd,
        }

    if not items:
        return build("unknown", None)
    for source in ("free_tier_policy", "pricing_table", "public_prior_pricing"):
        if all(item_source == source for item_source in sources):
            return build(source, round(sum(known_values), 8))
    if all(item_source == "total_tokens_unsplit" for item_source in sources):
        return build("total_tokens_unsplit", None)
    if known_values:
        return build("partial", round(sum(known_values), 8))
    if all(item_source == "unknown" for item_source in sources):
        return build("unknown", None)
    return build("partial", None)


def _mobile_turn_summary(
    attempts: list[tuple[int, Mapping]],
    pricing_table: Mapping | None,
    prior: Mapping | None,
) -> tuple[dict, dict, list[dict]]:
    costs = [
        resolve_effective_record_cost(
            attempt, pricing_table=pricing_table, prior=prior)
        for _index, attempt in attempts
    ]
    usage = _mobile_aggregate_token_usage(attempts)
    covered = [
        cost for (_index, attempt), cost in zip(attempts, costs)
        if attempt.get("process_spawned") is not False
    ]
    cost = _mobile_aggregate_cost_estimate(covered, usage["usage_source"])
    return usage, cost, costs


def _mobile_single_cost(
    payload: Mapping,
    pool: str | None,
    pricing_table: Mapping | None,
    prior: Mapping | None,
) -> dict:
    model = (_text(payload.get("model")) or _text(payload.get("selected_model"))
             or _text(payload.get("frozen_model_id")))
    record = dict(payload)
    record["pool"] = _text(payload.get("pool")) or pool
    record["model"] = model
    return resolve_effective_record_cost(
        record, pricing_table=pricing_table, prior=prior)


def _mobile_span(payload: Mapping, index: int, project_id: str, *,
                 pricing_table: Mapping | None = None,
                 prior: Mapping | None = None) -> dict:
    turn_id = _text(payload.get("turn_id")) or f"turn-{index + 1}"
    status = _mobile_status(payload.get("status"))
    pool = (
        _text(payload.get("selected_pool"))
        or _text(payload.get("preferred_pool"))
    )
    created = payload.get("created_at")
    started = payload.get("started_at")
    ts_ms = _seconds_to_ms(
        started if started is not None else created
    )
    finished = payload.get("finished_at")
    duration_ms = _duration_value(payload.get("duration_ms"))
    if (duration_ms is None and _number(started) and _number(finished)
            and float(started) >= 0 and float(finished) >= 0):
        duration_ms = max(0.0, (float(finished) - float(started)) * 1000.0)
    finished_ts_ms = (
        _seconds_to_ms(finished)
        if _number(finished) and float(finished) >= 0 else None
    )
    attempts = _mobile_attempt_entries(payload)
    if attempts:
        usage, cost_est, _costs = _mobile_turn_summary(
            attempts, pricing_table, prior)
        is_call = False
    else:
        usage = (
            payload.get("token_usage")
            if isinstance(payload.get("token_usage"), Mapping) else None
        )
        cost_est = _mobile_single_cost(payload, pool, pricing_table, prior)
        is_call = _mobile_is_model_call(payload, status)
    span = {
        "span_id": f"turn:{turn_id}",
        "track_id": "mobile_turns",
        "source_kind": "mobile_turn",
        "source_record_id": turn_id,
        "task_id": _text(payload.get("task_id")),
        "stage_id": _text(payload.get("stage_id")),
        "topology_node_id": _text(payload.get("topology_node_id")),
        "project_id": _text(payload.get("project_id")) or project_id,
        "label": f"Turn {turn_id} ({status})",
        "status": status,
        "ts_ms": ts_ms,
        "duration_ms": duration_ms,
        "finished_ts_ms": finished_ts_ms,
        "configured_model": (
            _text(payload.get("frozen_model_id"))
            or _text(payload.get("configured_model"))
        ),
        "selected_model": (
            _text(payload.get("selected_model"))
            or _text(payload.get("frozen_model_id"))
        ),
        "observed_model_id": _text(payload.get("observed_model_id")),
        "is_model_call": is_call,
        "pool": pool,
        "prompt": payload.get("prompt"),
        "scheduling_decision": {
            "reason_code": (
                _text(payload.get("stall_reason"))
                or _text(payload.get("pause_reason"))
            ),
            "pool": pool,
            "escalation_level": None,
        },
        "token_usage": usage,
        "cost_estimate": cost_est,
        "raw_detail": {
            "mode": payload.get("mode"),
            "error_code": payload.get("error_code"),
            "exit_code": payload.get("exit_code"),
            "attempt_count": len(attempts) if attempts else None,
        },
    }
    if finished_ts_ms is None:
        span.pop("finished_ts_ms", None)
    else:
        span["finished_ts_ms"] = finished_ts_ms
    return span


def _mobile_normalized_attempt_usage(attempt: Mapping) -> dict | None:
    raw = attempt.get("token_usage")
    if not isinstance(raw, Mapping):
        return None
    usage = copy.deepcopy(raw)
    total = derive_usage_total_tokens(usage)
    if total is not None:
        usage["total_tokens"] = total
    return usage
