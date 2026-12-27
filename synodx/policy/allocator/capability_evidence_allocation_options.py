"""Allocator options read from the layered effective config, explicit overrides win."""

from collections.abc import Mapping

from synodx.policy.routing.user_selection_policy import normalize_pool_usage_weights, resolve_audit_role_min_rank


def quorum_audit_roles(effective: Mapping) -> tuple[str, ...]:
    """Derive audit seat names from quorum minimums; undeclared stays empty."""
    roles = []
    for prefix, key in (('REVIEW', 'quorum_min_reviewers'), ('SUP', 'quorum_min_supervisors')):
        count = effective.get(key)
        if type(count) is int and count >= 1:
            roles.extend(f'{prefix}-{number}' for number in range(1, count + 1))
    return tuple(roles)


def allocation_options_from_effective(effective: Mapping, *,
                                      audit_roles=None, explicit: Mapping | None = None) -> dict:
    """Weights, concurrency limits, audit floors, and quorum from layered config.

    Nothing defaults silently: undeclared fields are omitted so the allocator
    keeps them unknown. ``explicit`` entries override config-derived values.
    """
    if not isinstance(effective, Mapping):
        raise ValueError('effective_config_invalid')
    roles = tuple(audit_roles) if audit_roles is not None else quorum_audit_roles(effective)
    options: dict = {}
    if roles:
        options['audit_roles'] = roles
        min_rank = resolve_audit_role_min_rank(roles, effective.get('audit_role_min_tiers'))
        if min_rank:
            options['audit_role_min_rank'] = min_rank
    weights = normalize_pool_usage_weights(effective.get('pool_usage_weights') or {})
    if weights:
        options['pool_usage_weights'] = weights
    limits = effective.get('pool_concurrency_limits')
    if isinstance(limits, Mapping) and limits:
        options['pool_concurrency_limits'] = dict(limits)
    if explicit:
        options.update(explicit)
    return options
