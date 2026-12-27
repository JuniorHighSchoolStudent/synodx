"""Family-tier pruning to keep allocator combinatorics bounded."""

import math
from collections.abc import Mapping, Sequence

from synodx.policy.routing.cost_quota_policy import VALID_COST_BALANCE_MODES, free_first_cost_bucket
from synodx.policy.config.model_selection_config_helper import row_matches_any_role_binding


def _key(candidate: Mapping) -> tuple:
    return (candidate.get('origin_family'), candidate.get('tier') or
            candidate.get('capability_tier'), candidate.get('permission_set_id'))


def _pool_key(candidate: Mapping) -> tuple:
    return (*_key(candidate), candidate.get('backend_pool_id'))


def _rank_prefix(candidate: Mapping) -> tuple:
    rank = candidate.get('preferred_rank')
    if type(rank) is int and rank >= 0:
        return (0, rank)
    return (1, 0)


def _rank(candidate: Mapping, index: int) -> tuple:
    return (*_rank_prefix(candidate), index)


def _cost_value(candidate: Mapping) -> float:
    cost = candidate.get('credit_multiplier')
    if (isinstance(cost, bool) or not isinstance(cost, (int, float))
            or not math.isfinite(cost) or cost < 0):
        return float('inf')
    return float(cost)


def _role_restriction(candidate: Mapping, pool_allowed_roles: Mapping) -> tuple:
    roles = pool_allowed_roles.get(candidate.get('backend_pool_id')) or ()
    return tuple(sorted(roles))


def _group_key(candidate: Mapping, cost_balance_mode: str,
               pool_allowed_roles: Mapping | None = None) -> tuple:
    if cost_balance_mode in ('free_first_weighted', 'cost_first'):
        base = _pool_key(candidate)
    else:
        base = _key(candidate)
    if pool_allowed_roles:
        return (*base, _role_restriction(candidate, pool_allowed_roles))
    return base


def _order_key(candidate: Mapping, index: int, cost_balance_mode: str) -> tuple:
    prefix = _rank_prefix(candidate)
    if cost_balance_mode == 'free_first_weighted':
        return (free_first_cost_bucket(candidate.get('credit_multiplier')),
                _cost_value(candidate), prefix, index)
    if cost_balance_mode == 'cost_first':
        return (_cost_value(candidate), prefix, index)
    return (*prefix, index)


def _is_protected_bound(candidate: Mapping, role_model_bindings) -> bool:
    if candidate.get('bound_roles'):
        return True
    return row_matches_any_role_binding(candidate, role_model_bindings)


def prune_by_family(candidates: Sequence, *, keep_per_tier: int | None,
                    cost_balance_mode: str = 'weighted_then_cost',
                    role_model_bindings: Mapping[str, str] | None = None,
                    pool_allowed_roles: Mapping | None = None) -> list:
    """Keep the first ``keep_per_tier`` candidates per family, tier, and permission.

    Order within a group follows ``preferred_rank`` (pool preference) first,
    then catalog order. ``None`` disables pruning; invalid keep values raise.
    Role-bound candidates (annotated ``bound_roles`` or matching configured
    ``role_model_bindings``) are always kept regardless of pruning mode. When
    ``pool_allowed_roles`` is non-empty, the pool's normalized role restriction
    joins the group key so a restricted pool cannot evict an unrestricted one.
    """
    if (not isinstance(cost_balance_mode, str)
            or cost_balance_mode not in VALID_COST_BALANCE_MODES):
        raise ValueError('cost_balance_mode_invalid')
    if keep_per_tier is None:
        return list(candidates)
    if type(keep_per_tier) is not int or keep_per_tier < 1:
        raise ValueError('family_keep_per_tier_invalid')
    groups: dict[tuple, list[int]] = {}
    keep: set[int] = set()
    for index, candidate in enumerate(candidates):
        if _is_protected_bound(candidate, role_model_bindings):
            keep.add(index)
            continue
        groups.setdefault(
            _group_key(candidate, cost_balance_mode, pool_allowed_roles), []).append(index)
    for members in groups.values():
        ordered = sorted(members, key=lambda idx: _order_key(
            candidates[idx], idx, cost_balance_mode))
        keep.update(ordered[:keep_per_tier])
    return [candidate for index, candidate in enumerate(candidates) if index in keep]