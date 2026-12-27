"""Layer 5: honest predispatch worst-case cost upper bound estimation.

Resolves candidate USD rates from explicit cost, pricing tables and public
priors without ever treating credit_multiplier as a USD price; unknown or
unenforced-cap cases fail closed with structured reasons.
"""

from __future__ import annotations

import math
from collections.abc import Mapping

from synodx.policy.lifecycle.bootstrap_eval_policy import BootstrapPolicyError
from synodx.policy.routing.cost_quota_policy import resolve_model_pricing

_PRICING_KEYS = (
    "input_per_1m_usd", "output_per_1m_usd",
    "cached_input_per_1m_usd", "reasoning_per_1m_usd",
)


def _policy_views(source):
    if not isinstance(source, Mapping):
        return []
    views, seen = [], set()
    stack = [source]
    while stack:
        view = stack.pop()
        if not isinstance(view, Mapping) or id(view) in seen:
            continue
        seen.add(id(view))
        views.append(view)
        for key in ("policy", "effective"):
            nested = view.get(key)
            if isinstance(nested, Mapping):
                stack.append(nested)
    return views


def _pricing_entry_like(value) -> bool:
    return isinstance(value, Mapping) and any(key in value for key in _PRICING_KEYS)


def _extract_cost_context(trial_effective, pricing_table) -> dict:
    price_maps, priors = [], []
    for source in (pricing_table, trial_effective):
        if not isinstance(source, Mapping):
            continue
        for view in _policy_views(source):
            for key in ("model_pricing_table", "model_pricing",
                        "pricing_table", "pricing"):
                value = view.get(key)
                if isinstance(value, Mapping) and value:
                    price_maps.append(value)
            prior = view.get("public_prior")
            if isinstance(prior, Mapping):
                priors.append(prior)
        if any(_pricing_entry_like(value) for value in source.values()):
            price_maps.append(source)
    return {"price_maps": price_maps, "priors": priors}


def _candidate_model(candidate: Mapping) -> str:
    for key in ("model_id", "model", "exact_model_id", "observed_model_id"):
        value = candidate.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _candidate_pool(candidate: Mapping) -> str:
    for key in ("backend_pool_id", "pool", "account_group_id", "runtime_id"):
        value = candidate.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _valid_max_rates(entry: Mapping) -> tuple[float, float] | None:
    if not isinstance(entry, Mapping):
        return None
    if not any(entry.get(key) is not None
               for key in ("input_per_1m_usd", "output_per_1m_usd")):
        return None
    rates = {}
    for key in _PRICING_KEYS:
        if key not in entry or entry[key] is None:
            continue
        value = entry[key]
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(float(value)) or float(value) < 0):
            return None
        rates[key] = float(value)
    input_rate = max(
        rates.get("input_per_1m_usd", 0.0),
        rates.get("cached_input_per_1m_usd", 0.0))
    output_rate = max(
        rates.get("output_per_1m_usd", 0.0),
        rates.get("reasoning_per_1m_usd", 0.0))
    return input_rate, output_rate


def _explicit_free_cost(value) -> bool:
    if not isinstance(value, Mapping):
        return False
    cost = value.get("cost_usd")
    source = value.get("cost_source")
    if (isinstance(cost, bool) or not isinstance(cost, (int, float))
            or float(cost) != 0.0):
        return False
    if not isinstance(source, str) or not source.strip():
        return False
    normalized = source.strip().lower()
    if normalized == "unknown":
        return False
    return ("free" in normalized
            or normalized in ("explicit_zero", "zero_cost", "explicit_zero_cost"))


def _resolve_candidate_rates(
        candidate: Mapping, ctx: dict) -> tuple[float, float, str] | None:
    """Resolve USD input/output rates; credit_multiplier is never a USD price."""
    model = _candidate_model(candidate)
    if not model:
        return None
    if candidate.get("cost_source") == "unknown":
        return None
    if _explicit_free_cost(candidate):
        return 0.0, 0.0, str(candidate.get("cost_source")).strip()
    pool = _candidate_pool(candidate)
    prior = ctx["priors"][0] if ctx["priors"] else None
    entry = None
    source = "unknown"
    if _pricing_entry_like(candidate):
        entry, source = candidate, "candidate"
    else:
        for price_map in ctx["price_maps"]:
            found, found_source = resolve_model_pricing(
                price_map, model, pool=pool or None, prior=prior)
            if isinstance(found, Mapping) and found_source != "unknown":
                entry, source = found, found_source
                break
        if entry is None:
            for prior_item in ctx["priors"]:
                found, found_source = resolve_model_pricing(
                    None, model, pool=pool or None, prior=prior_item)
                if isinstance(found, Mapping) and found_source != "unknown":
                    entry, source = found, found_source
                    break
    if entry is None:
        return None
    if _explicit_free_cost(entry):
        return 0.0, 0.0, source
    rates = _valid_max_rates(entry)
    if rates is not None:
        return rates[0], rates[1], source
    return None


def _unknown_upper_bound() -> dict:
    return {
        "known": False,
        "reason": "unknown_predispatch_cost_upper_bound",
        "computed_upper_bound": None,
        "reserved_cost": None,
    }


def _validated_prompt_bytes(prompt_bytes: int | None) -> int | None:
    if prompt_bytes is None:
        return None
    if (isinstance(prompt_bytes, bool) or not isinstance(prompt_bytes, int)
            or prompt_bytes < 0):
        raise BootstrapPolicyError("invalid_prompt_bytes")
    return int(prompt_bytes)


def _candidate_worst_cost(
    input_rate: float, output_rate: float, input_tokens_upper: int | None,
    output_tokens_cap: int, max_tokens: int,
) -> float:
    if input_tokens_upper is None:
        return (max_tokens / 1_000_000.0) * (input_rate + output_rate)
    return ((input_tokens_upper / 1_000_000.0) * input_rate
            + (output_tokens_cap / 1_000_000.0) * output_rate)


def _prompt_exceeds_cap_bound() -> dict:
    return {
        "known": True,
        "exceeds_token_cap": True,
        "reason": "prompt_exceeds_max_tokens_per_sample",
        "computed_upper_bound": None,
        "reserved_cost": None,
    }


def _unenforced_token_cap_bound() -> dict:
    return {
        "known": False,
        "unenforced_token_cap": True,
        "reason": "paid_executor_token_cap_unenforced",
        "computed_upper_bound": None,
        "reserved_cost": None,
    }


def estimate_predispatch_cost_upper_bound(
    trial_effective: dict, trial_spec: dict, *,
    pricing_table: dict | None = None,
    candidate_models: list[dict] | None = None,
    prompt_bytes: int | None = None,
    executor_enforces_token_cap: bool | None = None,
) -> dict:
    """Compute a non-zero credible predispatch worst-case cost upper bound."""
    if not isinstance(trial_spec, Mapping):
        raise BootstrapPolicyError("invalid_l2_trial_spec")
    max_cost = trial_spec.get("max_cost_per_sample")
    if (isinstance(max_cost, bool) or not isinstance(max_cost, (int, float))
            or not math.isfinite(float(max_cost)) or float(max_cost) <= 0):
        raise BootstrapPolicyError("invalid_max_cost_per_sample")
    max_tokens = trial_spec.get("max_tokens_per_sample")
    if (isinstance(max_tokens, bool) or not isinstance(max_tokens, int)
            or max_tokens <= 0):
        raise BootstrapPolicyError("invalid_max_tokens_per_sample")
    input_tokens_upper = _validated_prompt_bytes(prompt_bytes)
    if input_tokens_upper is not None and input_tokens_upper >= max_tokens:
        return _prompt_exceeds_cap_bound()
    output_tokens_cap = (
        max_tokens if input_tokens_upper is None
        else max_tokens - input_tokens_upper)
    ctx = _extract_cost_context(
        trial_effective if isinstance(trial_effective, Mapping) else {},
        pricing_table if isinstance(pricing_table, Mapping) else None)
    candidates = [
        item for item in (candidate_models or [])
        if isinstance(item, Mapping)
        and item.get("available") is not False
        and item.get("quota_exhausted") is not True
    ]
    if not candidates:
        return _unknown_upper_bound()
    resolved_rates = []
    for candidate in candidates:
        resolved = _resolve_candidate_rates(candidate, ctx)
        if resolved is None:
            return _unknown_upper_bound()
        resolved_rates.append(resolved)
    if (any(input_rate > 0 or output_rate > 0
            for input_rate, output_rate, _source in resolved_rates)
            and executor_enforces_token_cap is not True):
        return _unenforced_token_cap_bound()
    worst_costs = [
        round(_candidate_worst_cost(
            input_rate, output_rate, input_tokens_upper, output_tokens_cap,
            max_tokens), 8)
        for input_rate, output_rate, _source in resolved_rates]
    computed = max(worst_costs)
    if computed > float(max_cost):
        return {
            "known": True,
            "exceeds_sample_cap": True,
            "reason": "predispatch_cost_exceeds_sample_cap",
            "computed_upper_bound": computed,
            "reserved_cost": None,
        }
    return {
        "known": True,
        "exceeds_sample_cap": False,
        "computed_upper_bound": computed,
        "reserved_cost": max(computed, float(max_cost)),
        "output_tokens_cap": output_tokens_cap,
    }
