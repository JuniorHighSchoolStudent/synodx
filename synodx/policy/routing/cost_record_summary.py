"""Layer 2 记录级有效成本解析与四态/信用分层汇总。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from synodx.policy.routing.cost_pricing_catalog import resolve_model_pricing
from synodx.policy.routing.cost_quota_primitives import COST_ESTIMATE_SCHEMA, _is_finite_number
from synodx.policy.routing.cost_usage_estimator import _inclusion_state, _token_count, _unsplit_or_unknown_estimate, estimate_usage_cost


def _cost_estimate_state(raw: object) -> str:
    """Strict four-state validity classification for an estimate mapping."""
    if not isinstance(raw, Mapping):
        return "unknown"
    if raw.get("schema") not in (None, COST_ESTIMATE_SCHEMA):
        return "unknown"
    cost_source = raw.get("cost_source")
    usage_source = raw.get("usage_source")
    cost = raw.get("cost_usd")
    if cost_source in ("pricing_table", "public_prior_pricing"):
        if (usage_source == "runtime_reported"
                and _is_finite_number(cost) and cost >= 0):
            return "priced"
        return "unknown"
    if cost_source == "free_tier_policy":
        if (_is_finite_number(cost) and cost == 0
                and usage_source in ("runtime_reported", "unknown")):
            return "free_tier"
        return "unknown"
    if cost_source == "total_tokens_unsplit":
        if usage_source == "runtime_reported" and cost is None:
            return "unsplit"
        return "unknown"
    return "unknown"


def _validated_existing_cost_estimate(raw: object) -> dict | None:
    """Return canonical copy only for valid priced/free existing estimates."""
    state = _cost_estimate_state(raw)
    if state == "priced":
        return {
            "schema": COST_ESTIMATE_SCHEMA,
            "usage_source": "runtime_reported",
            "cost_source": raw["cost_source"],
            "cost_usd": float(raw["cost_usd"]),
        }
    if state == "free_tier":
        return {
            "schema": COST_ESTIMATE_SCHEMA,
            "usage_source": raw["usage_source"],
            "cost_source": "free_tier_policy",
            "cost_usd": 0.0,
        }
    return None


def _record_model_key(record: Mapping) -> tuple[str, str]:
    raw_pool = record.get("pool")
    pool = raw_pool.strip() if isinstance(raw_pool, str) else ""
    model = ""
    for field in ("model", "selected_model", "configured_model"):
        value = record.get(field)
        if isinstance(value, str) and value.strip():
            model = value.strip()
            break
    return pool, model


def _existing_estimate_consistent(record: Mapping, existing: Mapping) -> bool:
    """Reject historical priced estimates without reliable split usage."""
    if existing.get("cost_source") not in ("pricing_table", "public_prior_pricing"):
        return True
    usage = record.get("token_usage")
    if not isinstance(usage, Mapping) or usage.get("usage_source") != "runtime_reported":
        return False
    if usage.get("usage_ambiguous") is True:
        return False
    if any(_token_count(usage.get(k)) is None for k in ("input_tokens", "output_tokens")):
        return False
    for count, flag in (("cached_input_tokens", "input_includes_cached"),
                        ("reasoning_tokens", "output_includes_reasoning")):
        if _token_count(usage.get(count)) and _inclusion_state(usage, flag) is None:
            return False
    return True


def resolve_effective_record_cost(record: Mapping, *,
                                  pricing_table: Mapping | None = None,
                                  prior: Mapping | None = None,
                                  allow_prior_fallback: bool = True) -> dict:
    """Validate existing estimate or recompute one from record tokens/pricing."""
    record_map = record if isinstance(record, Mapping) else {}
    existing = _validated_existing_cost_estimate(record_map.get("cost_estimate"))
    if existing is not None and _existing_estimate_consistent(record_map, existing):
        return existing
    raw_usage = record_map.get("token_usage")
    usage = raw_usage if isinstance(raw_usage, Mapping) else {}
    pool, model = _record_model_key(record_map)
    entry, source = resolve_model_pricing(
        pricing_table, model, pool=pool or None, prior=prior,
        allow_prior_fallback=allow_prior_fallback)
    if entry is None:
        return _unsplit_or_unknown_estimate(usage)
    key = f"{pool}:{model}" if pool and model else model
    estimate = dict(estimate_usage_cost(
        usage, key, {key: entry}, allow_free_tier_policy=True))
    if estimate.get("cost_source") == "pricing_table":
        estimate["cost_source"] = source
    return estimate


def summarize_cost_estimates(records: list[dict]) -> dict:
    """汇总成本覆盖率；已知成本之和缺失时保持 None，不伪造 0。"""
    items = list(records) if isinstance(records, (list, tuple)) else []
    total_count = len(items)
    known_count = 0
    known_total = 0.0
    any_reported = False
    all_free_tier = True
    for record in items:
        if not isinstance(record, Mapping):
            continue
        if record.get("usage_source") == "runtime_reported":
            any_reported = True
        validated = _validated_existing_cost_estimate(record)
        if validated is None:
            continue
        known_count += 1
        known_total += validated["cost_usd"]
        if validated["cost_source"] != "free_tier_policy":
            all_free_tier = False
    if known_count == 0:
        known_cost_usd = None
    else:
        known_cost_usd = round(known_total, 8)
    if total_count == 0:
        coverage = None
    else:
        coverage = known_count / total_count
    if known_count == 0:
        cost_source = "unknown"
    elif known_count == total_count:
        cost_source = "free_tier_policy" if all_free_tier else "pricing_table"
    else:
        cost_source = "partial"
    return {
        "known_cost_usd": known_cost_usd,
        "known_count": known_count,
        "total_count": total_count,
        "cost_coverage_ratio": coverage,
        "usage_source": "runtime_reported" if any_reported else "unknown",
        "cost_source": cost_source,
    }


def _breakdown_cost_estimate(record: Mapping) -> object:
    if "cost_estimate" in record:
        nested = record.get("cost_estimate")
        if _cost_estimate_state(nested) == "unsplit":
            return nested
        return resolve_effective_record_cost(record)
    if "token_usage" in record:
        return resolve_effective_record_cost(record)
    if any(key in record for key in ("cost_source", "usage_source", "cost_usd")):
        return record
    return resolve_effective_record_cost(record)


def _add_valid_credit(raw: Mapping, totals: dict) -> None:
    credit = raw.get("credit_multiplier")
    if not _is_finite_number(credit) or credit < 0:
        return
    totals["credit_known_count"] += 1
    totals["credit_sum"] += float(credit)
    if float(credit) == 0.0:
        totals["zero_credit_count"] += 1


def summarize_cost_breakdown(records: Sequence[Mapping]) -> dict:
    """Layered four-state cost and credit breakdown for estimates or telemetry."""
    if isinstance(records, Sequence) and not isinstance(records, (str, bytes)):
        items = list(records)
    else:
        items = []
    counts = {"priced": 0, "free_tier": 0, "unsplit": 0, "unknown": 0}
    credit = {"credit_known_count": 0, "credit_sum": 0.0, "zero_credit_count": 0}
    known_count = 0
    known_total = 0.0
    any_reported = False
    all_free_tier = True
    for raw in items:
        if not isinstance(raw, Mapping):
            counts["unknown"] += 1
            continue
        estimate = _breakdown_cost_estimate(raw)
        state = _cost_estimate_state(estimate)
        if state == "priced":
            counts["priced"] += 1
            known_count += 1
            known_total += float(estimate["cost_usd"])
            all_free_tier = False
        elif state == "free_tier":
            counts["free_tier"] += 1
            known_count += 1
        elif state == "unsplit":
            counts["unsplit"] += 1
        else:
            counts["unknown"] += 1
        if isinstance(estimate, Mapping):
            if estimate.get("usage_source") == "runtime_reported":
                any_reported = True
        _add_valid_credit(raw, credit)
    total_count = len(items)
    if known_count == 0:
        known_cost_usd = None
        cost_source = "unknown"
    else:
        known_cost_usd = round(known_total, 8)
        if known_count == total_count:
            cost_source = "free_tier_policy" if all_free_tier else "pricing_table"
        else:
            cost_source = "partial"
    coverage = None if total_count == 0 else known_count / total_count
    credit_known = credit["credit_known_count"]
    known_credit_units = (
        round(credit["credit_sum"], 8) if credit_known else None
    )
    return {
        "known_cost_usd": known_cost_usd,
        "known_count": known_count,
        "total_count": total_count,
        "priced_count": counts["priced"],
        "free_tier_count": counts["free_tier"],
        "total_tokens_unsplit_count": counts["unsplit"],
        "unknown_count": counts["unknown"],
        "cost_coverage_ratio": coverage,
        "known_credit_units": known_credit_units,
        "credit_known_count": credit_known,
        "zero_credit_count": credit["zero_credit_count"],
        "usage_source": "runtime_reported" if any_reported else "unknown",
        "cost_source": cost_source,
    }
