"""Layer 2 四态成本估算：Token 计数、包含关系与单一出口。"""

from __future__ import annotations

import math
from collections.abc import Mapping

from synodx.policy.routing.cost_quota_primitives import COST_ESTIMATE_SCHEMA, CostQuotaPolicyError, _normalize_pricing_entry


def _token_count(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if not isinstance(value, int):
        return None
    if value < 0:
        return None
    return value


def _unknown_estimate(usage_source: object) -> dict:
    return {
        "schema": COST_ESTIMATE_SCHEMA,
        "usage_source": usage_source,
        "cost_source": "unknown",
        "cost_usd": None,
    }


def _lookup_pricing(pricing_table: object, model_key: object) -> dict | None:
    if not isinstance(pricing_table, Mapping):
        return None
    if not isinstance(model_key, str):
        return None
    entry = pricing_table.get(model_key)
    if not isinstance(entry, Mapping):
        return None
    try:
        return _normalize_pricing_entry(entry)
    except CostQuotaPolicyError:
        return None


def _is_zero_pricing_entry(entry: Mapping) -> bool:
    """全零（免费）价目条目：必需费率为 0，可选费率为 None 或 0。"""
    if not isinstance(entry, Mapping):
        return False
    try:
        normalized = _normalize_pricing_entry(entry)
    except CostQuotaPolicyError:
        return False
    return (
        normalized["input_per_1m_usd"] == 0.0
        and normalized["output_per_1m_usd"] == 0.0
        and normalized["cached_input_per_1m_usd"] in (None, 0.0)
        and normalized["reasoning_per_1m_usd"] in (None, 0.0)
    )


def _inclusion_state(usage: Mapping, field: str) -> bool | None:
    value = usage.get(field)
    if value is True:
        return True
    if value is False and usage.get(field + "_known") is True:
        return False
    return None


def derive_usage_total_tokens(usage_map: Mapping) -> int | None:
    total = _token_count(usage_map.get("total_tokens"))
    if total is not None:
        return total
    if usage_map.get("usage_ambiguous") is True:
        return None
    input_tokens = _token_count(usage_map.get("input_tokens"))
    output_tokens = _token_count(usage_map.get("output_tokens"))
    if input_tokens is None or output_tokens is None:
        return None
    total = input_tokens + output_tokens
    for count_field, flag in (("cached_input_tokens", "input_includes_cached"),
                              ("reasoning_tokens", "output_includes_reasoning")):
        count = _token_count(usage_map.get(count_field))
        if count:
            state = _inclusion_state(usage_map, flag)
            if state is None:
                return None
            if state is False:
                total += count
    return total


def _usage_side_usd(base: int, extra: int | None, rate: float,
                    extra_rate: float | None, state: bool | None) -> float | None:
    if not extra:
        return base * rate / 1_000_000.0
    effective_rate = rate if extra_rate is None else extra_rate
    included = (max(0, base - extra) * rate + extra * effective_rate) / 1_000_000.0
    disjoint = (base * rate + extra * effective_rate) / 1_000_000.0
    if state is True:
        return included
    if state is False:
        return disjoint
    return included if included == disjoint else None


def _usage_total_usd(usage_map: Mapping, entry: Mapping,
                     input_tokens: int, output_tokens: int) -> float | None:
    input_cost = _usage_side_usd(
        input_tokens, _token_count(usage_map.get("cached_input_tokens")),
        entry["input_per_1m_usd"], entry["cached_input_per_1m_usd"],
        _inclusion_state(usage_map, "input_includes_cached"))
    output_cost = _usage_side_usd(
        output_tokens, _token_count(usage_map.get("reasoning_tokens")),
        entry["output_per_1m_usd"], entry["reasoning_per_1m_usd"],
        _inclusion_state(usage_map, "output_includes_reasoning"))
    if input_cost is None or output_cost is None:
        return None
    return input_cost + output_cost


def _unsplit_or_unknown_estimate(usage: Mapping) -> dict:
    usage_source = usage.get("usage_source") or "unknown"
    if (usage_source == "runtime_reported"
            and _token_count(usage.get("input_tokens")) is None
            and _token_count(usage.get("output_tokens")) is None
            and _token_count(usage.get("total_tokens")) is not None):
        return {
            "schema": COST_ESTIMATE_SCHEMA,
            "usage_source": "runtime_reported",
            "cost_source": "total_tokens_unsplit",
            "cost_usd": None,
        }
    return _unknown_estimate(usage_source)


def estimate_usage_cost(usage: dict | None, model_key: str,
                        pricing_table: dict | None, *,
                        allow_free_tier_policy: bool = False) -> dict:
    """单一出口成本估算：完整 Token 恒为 pricing_table，其余按四态诚实归类。"""
    usage_map = usage if isinstance(usage, Mapping) else {}
    usage_source = usage_map.get("usage_source") or "unknown"
    if usage_map.get("usage_ambiguous") is True:
        return _unknown_estimate(usage_source)
    entry = _lookup_pricing(pricing_table, model_key)
    if entry is None:
        return _unknown_estimate(usage_source)
    input_tokens = _token_count(usage_map.get("input_tokens"))
    output_tokens = _token_count(usage_map.get("output_tokens"))
    if (usage_source == "runtime_reported"
            and input_tokens is not None and output_tokens is not None):
        total = _usage_total_usd(usage_map, entry, input_tokens, output_tokens)
        if total is None or not math.isfinite(total):
            return _unknown_estimate(usage_source)
        cost_usd = round(total, 8)
        if not math.isfinite(cost_usd):
            return _unknown_estimate(usage_source)
        return {
            "schema": COST_ESTIMATE_SCHEMA,
            "usage_source": "runtime_reported",
            "cost_source": "pricing_table",
            "cost_usd": cost_usd,
        }
    if _is_zero_pricing_entry(entry) and allow_free_tier_policy is True:
        return {
            "schema": COST_ESTIMATE_SCHEMA,
            "usage_source": usage_source,
            "cost_source": "free_tier_policy",
            "cost_usd": 0.0,
        }
    return _unsplit_or_unknown_estimate(usage_map)
