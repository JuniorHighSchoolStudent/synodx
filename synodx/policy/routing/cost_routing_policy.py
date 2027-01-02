"""Credit-cost routing helpers shared by config, seats, and turn selection.

Keys of ``model_credit_multipliers`` are exact model ids or canonical tier
names (``tier_e1/e2/e3/s1/s2/s3``); values are non-negative finite floats.
Unknown costs stay ``None``/unknown — they are never coerced to 0 or 1.
"""

import math
from collections.abc import Mapping

from synodx.runtime.evidence.capability_evidence_tiers import AUDIT_RANK, CURRENT_TIER_TAXONOMY_VERSION, EXEC_RANK, normalize_capability_tier, parse_tier_taxonomy_version
from synodx.policy.routing.cost_quota_policy import DEFAULT_COST_BALANCE_MODE, VALID_COST_BALANCE_MODES, free_first_cost_bucket, resolve_public_prior_entry

COST_SOURCE_POOL_MODEL = "config_pool_model"
COST_SOURCE_POOL_DEFAULT = "config_pool_default"
COST_SOURCE_MODEL = "config_model"
COST_SOURCE_PUBLIC_PRIOR = "public_prior"
COST_SOURCE_TIER = "config_tier"


class CostRoutingPolicyError(ValueError):
    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


def valid_credit_cost(cost) -> bool:
    return (cost is not None and not isinstance(cost, bool)
            and isinstance(cost, (int, float)) and math.isfinite(cost)
            and cost >= 0)


def normalize_model_credit_multipliers(
    value, *, taxonomy_version: int = CURRENT_TIER_TAXONOMY_VERSION
) -> dict[str, float]:
    """Validate ``model_credit_multipliers`` and normalize tier keys; fail closed."""
    try:
        ver = parse_tier_taxonomy_version(
            taxonomy_version, default=CURRENT_TIER_TAXONOMY_VERSION)
    except ValueError:
        raise CostRoutingPolicyError("tier_taxonomy_version_invalid") from None
    if not isinstance(value, Mapping):
        raise CostRoutingPolicyError("model_credit_multipliers_invalid")
    result: dict[str, float] = {}
    for key, cost in value.items():
        if (not isinstance(key, str) or not key.strip() or key.strip() == "unknown"
                or not valid_credit_cost(cost)):
            raise CostRoutingPolicyError("model_credit_multipliers_invalid")
        norm_key = normalize_capability_tier(key.strip(), taxonomy_version=ver)
        if norm_key is None or norm_key in result:
            raise CostRoutingPolicyError("model_credit_multipliers_invalid")
        result[norm_key] = float(cost)
    return result


def _pool_key_prefix(pool) -> str:
    return pool.strip() if isinstance(pool, str) and pool.strip() else ""


def _prior_credit(prior, model_id, pool_name) -> float | None:
    entry = resolve_public_prior_entry(prior, model_id, pool=pool_name or None)
    if not isinstance(entry, Mapping):
        return None
    credit = entry.get("credit_multiplier")
    if valid_credit_cost(credit):
        return float(credit)
    if entry.get("free_tier") is True:
        return 0.0
    return None


def resolve_config_credit(multipliers, model_id, tier=None, *,
                          pool=None, prior=None,
                          taxonomy_version: int = CURRENT_TIER_TAXONOMY_VERSION
                          ) -> tuple[float | None, str | None]:
    """Cost precedence: pool:model -> pool:* -> model -> prior -> tier -> unknown."""
    table = multipliers if isinstance(multipliers, Mapping) else {}
    pool_name = _pool_key_prefix(pool)
    if pool_name and isinstance(model_id, str):
        cost = table.get(f"{pool_name}:{model_id}")
        if valid_credit_cost(cost):
            return float(cost), COST_SOURCE_POOL_MODEL
        cost = table.get(f"{pool_name}:*")
        if valid_credit_cost(cost):
            return float(cost), COST_SOURCE_POOL_DEFAULT
    cost = table.get(model_id)
    if valid_credit_cost(cost):
        return float(cost), COST_SOURCE_MODEL
    prior_cost = _prior_credit(prior, model_id, pool_name)
    if prior_cost is not None:
        return prior_cost, COST_SOURCE_PUBLIC_PRIOR
    if tier is not None:
        norm_tier = normalize_capability_tier(
            tier, taxonomy_version=taxonomy_version)
        if norm_tier is not None:
            cost = table.get(norm_tier)
            if valid_credit_cost(cost):
                return float(cost), COST_SOURCE_TIER
            if norm_tier == "tier_s2" and "tier_s2" not in table:
                cost = table.get("tier_s")
                if valid_credit_cost(cost):
                    return float(cost), COST_SOURCE_TIER
    return None, None


def _model_tier_override(overrides: Mapping, model, pool_name: str):
    if pool_name and isinstance(model, str):
        tier = overrides.get(f"{pool_name}:{model}")
        if tier:
            return tier
    return overrides.get(model)


def order_models_by_credit(models, multipliers, tier_overrides=None, *,
                           pool=None, prior=None) -> list[str]:
    """Known-cost models ascending first; unknown-cost models never preempt them.

    Cost lookup follows ``resolve_config_credit`` with the same pool and prior
    context; tier overrides prefer ``pool:model`` then ``model``.
    """
    overrides = tier_overrides if isinstance(tier_overrides, Mapping) else {}
    pool_name = _pool_key_prefix(pool)
    known, unknown = [], []
    for index, model in enumerate(models):
        tier = _model_tier_override(overrides, model, pool_name)
        cost, _source = resolve_config_credit(
            multipliers, model, tier, pool=pool_name or None, prior=prior)
        if cost is None:
            unknown.append(model)
        else:
            known.append((cost, index, model))
    return [model for _cost, _index, model in sorted(known)] + unknown


def satisfies_exec_tier(model_tier, exec_tier) -> bool:
    """True when ``exec_tier`` is a known exec tier and ``model_tier`` meets its rank."""
    if exec_tier not in EXEC_RANK:
        return False
    rank = EXEC_RANK.get(model_tier, AUDIT_RANK.get(model_tier))
    return rank is not None and rank >= EXEC_RANK[exec_tier]
