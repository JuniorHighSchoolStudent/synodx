"""Pool usage weights, pressure metrics, and decayed deficit accounting."""
import math
from collections.abc import Mapping

from synodx.policy.routing.selection_policy_primitives import SelectionPolicyError

def normalize_pool_usage_weights(weights: Mapping | None) -> dict[str, float]:
    if weights is None:
        return {}
    if not isinstance(weights, Mapping):
        raise SelectionPolicyError("pool_usage_weights_invalid")
    result = {}
    for pool, weight in weights.items():
        if not isinstance(pool, str) or not pool.strip() or pool.strip() == "unknown":
            raise SelectionPolicyError("pool_usage_weights_invalid")
        try:
            valid = (isinstance(weight, (int, float)) and not isinstance(weight, bool)
                     and math.isfinite(weight) and weight >= 0.0)
        except OverflowError:
            valid = False
        if not valid:
            raise SelectionPolicyError("pool_usage_weights_invalid")
        result[pool.strip()] = float(weight)
    return result
def normalize_prior_pool_usage(prior: Mapping | None) -> dict[str, int]:
    if prior is None:
        return {}
    if not isinstance(prior, Mapping):
        raise SelectionPolicyError("prior_pool_usage_invalid")
    result = {}
    for pool, count in prior.items():
        if (not isinstance(pool, str) or not pool.strip() or pool.strip() == "unknown"
                or type(count) is not int or count < 0):
            raise SelectionPolicyError("prior_pool_usage_invalid")
        result[pool.strip()] = count
    return result
def pool_pressure_metrics(
    usage: Mapping[str, int], weights: Mapping[str, float], prior_usage: Mapping[str, int]
) -> tuple[float, float, float]:
    peak = round(max(((prior_usage.get(p, 0) + c) / weights.get(p, 1.0)
                      for p, c in usage.items() if c > 0), default=0.0), 6)
    inc = round(sum(((2 * prior_usage.get(p, 0) + c + 1) * c / 2.0)
                    / weights.get(p, 1.0) for p, c in usage.items() if c > 0), 6)
    bonus = round(sum(weights.get(p, 1.0) * c for p, c in usage.items() if c > 0), 6)
    return -peak, -inc, bonus


def _clip_deficit(value: float, clamp_max: float) -> float:
    return max(-clamp_max, min(clamp_max, value))


def _finite_deficit_number(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SelectionPolicyError("deficit_policy_invalid")
    number = float(value)
    if not math.isfinite(number):
        raise SelectionPolicyError("deficit_policy_invalid")
    return number


def _deficit_entry(entry, now_ts: int | float, half_life_sec: float,
                   clamp_max: float) -> tuple[float, float]:
    ts = _finite_deficit_number(now_ts)
    half = _finite_deficit_number(half_life_sec)
    clamp = _finite_deficit_number(clamp_max)
    if half <= 0 or clamp <= 0:
        raise SelectionPolicyError("deficit_policy_invalid")
    if isinstance(entry, Mapping):
        value = _finite_deficit_number(entry.get("deficit", 0.0))
        updated_at = _finite_deficit_number(entry.get("updated_at", ts))
    else:
        value = _finite_deficit_number(entry)
        updated_at = ts
    dt = max(0.0, ts - updated_at)
    gamma = 0.5 ** (dt / half)
    return (round(_clip_deficit(value * gamma, clamp), 6), gamma)


def decay_pool_deficits(prev_deficits: Mapping | None, *, now_ts: int | float,
                        half_life_sec: float = 86400.0,
                        clamp_max: float = 2.0) -> dict[str, float]:
    """Exponentially decay persisted deficits toward zero with a half-life."""
    _finite_deficit_number(now_ts)
    _finite_deficit_number(half_life_sec)
    _finite_deficit_number(clamp_max)
    if prev_deficits is None:
        return {}
    if (not isinstance(prev_deficits, Mapping)
            or half_life_sec <= 0 or clamp_max <= 0):
        raise SelectionPolicyError("deficit_policy_invalid")
    result = {}
    for pool, entry in prev_deficits.items():
        try:
            decayed, _gamma = _deficit_entry(entry, now_ts, half_life_sec, clamp_max)
        except (TypeError, ValueError, OverflowError):
            raise SelectionPolicyError("deficit_policy_invalid") from None
        result[pool] = decayed
    return result


def update_pool_deficits(prev_deficits: Mapping | None, eligible_pools,
                         selected_pool: str, weights: Mapping[str, float] | None,
                         *, now_ts: int | float, half_life_sec: float = 86400.0,
                         clamp_max: float = 2.0) -> tuple[dict[str, dict], dict[str, float]]:
    """Apply one seat's zero-sum delta inside its competing pool set ``E_{t,k}``."""
    store = dict(prev_deficits) if isinstance(prev_deficits, Mapping) else {}
    raw_weights = weights if isinstance(weights, Mapping) else {}
    unique_pools = list(dict.fromkeys(eligible_pools))
    pool_weights = {p: float(raw_weights.get(p, 1.0)) for p in unique_pools}
    competing = [p for p in unique_pools if pool_weights[p] > 0.0]
    if selected_pool not in competing:
        raise SelectionPolicyError("deficit_selected_pool_not_eligible")
    total = sum(pool_weights[pool] for pool in competing)
    decayed = decay_pool_deficits(store, now_ts=now_ts,
                                  half_life_sec=half_life_sec, clamp_max=clamp_max)
    deltas = {}
    for pool in competing:
        delta = pool_weights[pool] / total - (1.0 if pool == selected_pool else 0.0)
        deltas[pool] = delta
        next_value = _clip_deficit(decayed.get(pool, 0.0) + delta, clamp_max)
        store[pool] = {"deficit": next_value, "updated_at": now_ts}
    return store, deltas
