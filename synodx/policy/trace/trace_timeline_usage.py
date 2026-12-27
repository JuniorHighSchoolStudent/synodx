"""Extracted submodule ``trace_timeline_usage`` from ``trace_timeline_contract.py``."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence

from synodx.policy.trace.trace_timeline_constants import (
    TRACE_FLOW_RELATIONS,
    TRACE_SOURCE_KINDS,
    TRACE_SPAN_STATUSES,
    _COST_ESTIMATE_SCHEMA,
    _SPAN_METADATA_FIELDS,
    _TOKEN_FIELDS,
    _VIEWER_TASK_SPAN_FIELDS,
    _fail,
    _is_valid_timestamp,
    _is_variable_non_negative_number,
    _keep_mapping_fields,
    _normalize_cost_estimate,
    _normalize_model_fields,
    _normalize_policy_skip,
    _normalize_s5,
    _normalize_token_usage,
    _optional_number,
    _require_text,
    _text,
)


def _task_token_count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0:
        return None
    return value


def _task_cost_state(raw: object) -> tuple[str, float | None]:
    if not isinstance(raw, Mapping):
        return "unknown", None
    if raw.get("schema") not in (None, _COST_ESTIMATE_SCHEMA):
        return "unknown", None
    source = raw.get("cost_source")
    usage_source = raw.get("usage_source")
    cost = raw.get("cost_usd")
    if (source in ("pricing_table", "public_prior_pricing")
            and usage_source == "runtime_reported"
            and _is_variable_non_negative_number(cost)):
        return "priced", float(cost)
    if (source == "free_tier_policy"
            and _is_variable_non_negative_number(cost)
            and float(cost) == 0.0
            and usage_source in ("runtime_reported", "unknown")):
        return "free_tier", 0.0
    if (source == "total_tokens_unsplit"
            and usage_source == "runtime_reported"
            and cost is None):
        return "unsplit", None
    return "unknown", None


def _empty_task_usage_state() -> dict:
    return {
        "token_totals": {
            key: None for key in (*_TOKEN_FIELDS, "total_tokens")
        },
        "total_model_calls": 0,
        "token_covered": 0,
        "total_tokens_covered": 0,
        "total_tokens_subtotal": None,
        "cost_covered": 0,
        "known_cost_total": 0.0,
        "priced": 0,
        "free_tier": 0,
        "unsplit": 0,
        "unknown_cost": 0,
        "all_free_tier": True,
        "any_reported": False,
        "credit_total": 0.0,
        "credit_known": 0,
        "zero_credit": 0,
    }


def _accumulate_task_tokens(state: dict, usage: object) -> None:
    if not isinstance(usage, Mapping):
        return
    values = {
        key: _task_token_count(usage.get(key))
        for key in state["token_totals"]
    }
    has_token_value = any(value is not None for value in values.values())
    if usage.get("usage_source") == "runtime_reported":
        state["any_reported"] = True
    if usage.get("usage_source") == "runtime_reported" or has_token_value:
        state["token_covered"] += 1
        for key, value in values.items():
            if value is None:
                continue
            current = state["token_totals"][key]
            state["token_totals"][key] = (
                value if current is None else current + value
            )
    total_value = values.get("total_tokens")
    if total_value is not None:
        state["total_tokens_covered"] += 1
        current_total = state["total_tokens_subtotal"]
        state["total_tokens_subtotal"] = (
            total_value if current_total is None else current_total + total_value
        )


def _accumulate_task_cost_and_credit(state: dict, raw: Mapping) -> None:
    cost_estimate = raw.get("cost_estimate")
    if (isinstance(cost_estimate, Mapping)
            and cost_estimate.get("usage_source") == "runtime_reported"):
        state["any_reported"] = True
    cost_state, cost_usd = _task_cost_state(cost_estimate)
    if cost_state == "priced":
        state["priced"] += 1
        state["cost_covered"] += 1
        state["known_cost_total"] += cost_usd or 0.0
        state["all_free_tier"] = False
    elif cost_state == "free_tier":
        state["free_tier"] += 1
        state["cost_covered"] += 1
    elif cost_state == "unsplit":
        state["unsplit"] += 1
    else:
        state["unknown_cost"] += 1
    credit = raw.get("credit_multiplier")
    if _is_variable_non_negative_number(credit):
        state["credit_known"] += 1
        state["credit_total"] += float(credit)
        if float(credit) == 0.0:
            state["zero_credit"] += 1


def _accumulate_task_usage_span(state: dict, raw: object) -> None:
    if not isinstance(raw, Mapping) or raw.get("is_model_call") is False:
        return
    state["total_model_calls"] += 1
    _accumulate_task_tokens(state, raw.get("token_usage"))
    _accumulate_task_cost_and_credit(state, raw)


def _finalize_task_usage_summary(state: dict) -> dict:
    total_calls = state["total_model_calls"]
    if total_calls == 0:
        token_ratio = None
        cost_ratio = None
        total_tokens_ratio = 0.0
    else:
        token_ratio = round(state["token_covered"] / total_calls, 4)
        cost_ratio = round(state["cost_covered"] / total_calls, 4)
        total_tokens_ratio = round(state["total_tokens_covered"] / total_calls, 4)
    cost_covered = state["cost_covered"]
    if cost_covered == 0:
        cost_source = "unknown"
    elif cost_covered == total_calls:
        cost_source = (
            "free_tier_policy" if state["all_free_tier"] else "pricing_table"
        )
    else:
        cost_source = "partial"
    complete_total_tokens = (
        state["token_totals"]["total_tokens"]
        if total_calls > 0 and state["total_tokens_covered"] == total_calls
        else None
    )
    token_totals = state["token_totals"]
    return {
        "total_model_calls": total_calls,
        "token_covered_count": state["token_covered"],
        "token_coverage_ratio": token_ratio,
        "total_tokens_covered_count": state["total_tokens_covered"],
        "total_tokens_coverage_ratio": total_tokens_ratio,
        "known_total_tokens_subtotal": state["total_tokens_subtotal"],
        "input_tokens": token_totals["input_tokens"],
        "cached_input_tokens": token_totals["cached_input_tokens"],
        "output_tokens": token_totals["output_tokens"],
        "reasoning_tokens": token_totals["reasoning_tokens"],
        "total_tokens": complete_total_tokens,
        "known_cost_usd": (
            round(state["known_cost_total"], 8) if cost_covered else None
        ),
        "cost_covered_count": cost_covered,
        "cost_coverage_ratio": cost_ratio,
        "priced_call_count": state["priced"],
        "free_tier_call_count": state["free_tier"],
        "total_tokens_unsplit_count": state["unsplit"],
        "unknown_cost_count": state["unknown_cost"],
        "credit_multiplier_total": (
            round(state["credit_total"], 8) if state["credit_known"] else None
        ),
        "credit_known_count": state["credit_known"],
        "zero_credit_count": state["zero_credit"],
        "usage_source": (
            "runtime_reported" if state["any_reported"] else "unknown"
        ),
        "cost_source": cost_source,
    }


def summarize_task_usage_and_cost(spans: Sequence[Mapping]) -> dict:
    """Summarize runtime token usage and four-state cost for one task."""
    if isinstance(spans, Sequence) and not isinstance(spans, (str, bytes)):
        items = list(spans)
    else:
        items = []
    state = _empty_task_usage_state()
    for raw in items:
        _accumulate_task_usage_span(state, raw)
    return _finalize_task_usage_summary(state)


def _normalize_scheduling_decisions(raw: object) -> dict:
    out: dict = {"reason_code": None, "pool": None, "escalation_level": None}
    if isinstance(raw, Mapping):
        out = copy.deepcopy(dict(raw))
        out["reason_code"] = _text(raw.get("reason_code"))
        out["pool"] = _text(raw.get("pool"))
        out["escalation_level"] = raw.get("escalation_level")
    return out


def normalize_trace_span(raw: Mapping) -> dict:
    """Validate and normalize one trace span without fabricating unknown facts."""
    if not isinstance(raw, Mapping):
        _fail("invalid_trace_span")
    span_id = _require_text(raw.get("span_id"), "invalid_span_id")
    track_id = _require_text(raw.get("track_id"), "invalid_track_id")
    source_kind = _text(raw.get("source_kind"))
    if source_kind not in TRACE_SOURCE_KINDS:
        _fail("invalid_source_kind")
    source_record_id = _require_text(raw.get("source_record_id"), "invalid_source_record_id")
    status = _text(raw.get("status"))
    if status not in TRACE_SPAN_STATUSES:
        _fail("invalid_trace_status")
    ts_ms = raw.get("ts_ms")
    if not _is_valid_timestamp(ts_ms):
        _fail("invalid_ts_ms")
    duration_ms = _optional_number(raw.get("duration_ms"), "invalid_duration_ms")
    policy_skip = None
    if status == "skipped_by_policy":
        policy_skip = _normalize_policy_skip(raw.get("policy_skip"))
    label = _text(raw.get("label")) or span_id
    span = {
        "span_id": span_id,
        "track_id": track_id,
        "source_kind": source_kind,
        "source_record_id": source_record_id,
        "task_id": _text(raw.get("task_id")),
        "stage_id": _text(raw.get("stage_id")),
        "topology_node_id": _text(raw.get("topology_node_id")),
        "project_id": _text(raw.get("project_id")),
        "label": label,
        "status": status,
        "ts_ms": ts_ms,
        "duration_ms": duration_ms,
        "unlinked": bool(raw.get("unlinked", False)),
        "s5_evidence": _normalize_s5(raw.get("s5_evidence")),
        "token_usage": _normalize_token_usage(raw.get("token_usage")),
        "cost_estimate": _normalize_cost_estimate(raw.get("cost_estimate")),
        "scheduling_decision": _normalize_scheduling_decisions(raw.get("scheduling_decision")),
        "policy_skip": policy_skip,
    }
    if raw.get("ts_missing") is True:
        span["ts_missing"] = True
    span.update(_normalize_model_fields(raw))
    for key in _SPAN_METADATA_FIELDS:
        text = _text(raw.get(key))
        if text is not None:
            span[key] = text
    if _is_valid_timestamp(raw.get("finished_ts_ms")):
        span["finished_ts_ms"] = raw.get("finished_ts_ms")
    for key in (
        "pool", "raw_detail", "command", "cli_path", "owner_pid", "prompt",
        "findings", "reviews",
    ):
        if key in raw:
            span[key] = copy.deepcopy(raw.get(key))
    _copy_advisory_only_fields(span, raw)
    return span


def _copy_advisory_only_fields(out: dict, raw: Mapping) -> dict:
    if raw.get("advisory_only") is True:
        out["advisory_only"] = True
        out["voting_weight"] = 0
    return out


def _viewer_task_span_projection(span: object) -> dict | None:
    if not isinstance(span, Mapping):
        return None
    out = _keep_mapping_fields(span, _VIEWER_TASK_SPAN_FIELDS)
    if isinstance(out, dict):
        _copy_advisory_only_fields(out, span)
    return out


def normalize_trace_flow(raw: Mapping) -> dict:
    """Validate one directed trace flow with explicit endpoints and evidence version."""
    if not isinstance(raw, Mapping):
        _fail("invalid_trace_flow")
    fields = {}
    for key in (
        "flow_id", "from_endpoint_id", "to_endpoint_id", "evidence_version",
    ):
        text = _text(raw.get(key))
        if text is None:
            _fail("invalid_trace_flow")
        fields[key] = text
    relation_type = _text(raw.get("relation_type"))
    if relation_type not in TRACE_FLOW_RELATIONS:
        _fail("invalid_trace_flow")
    return {
        "flow_id": fields["flow_id"],
        "relation_type": relation_type,
        "from_endpoint_id": fields["from_endpoint_id"],
        "to_endpoint_id": fields["to_endpoint_id"],
        "evidence_version": fields["evidence_version"],
    }


def span_sort_key(span: Mapping) -> tuple:
    """Deterministic chronological and identity ordering key for spans."""
    return (
        float(span["ts_ms"]),
        str(span["source_kind"]),
        str(span["source_record_id"]),
        str(span["span_id"]),
    )
