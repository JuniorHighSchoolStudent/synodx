"""Preview-only candidates synthesized from the live discovery scan.

The dashboard config preview must show what the seat allocator would do with
the current discovery snapshot. These candidates are marked ``preview_only``
and never write capability evidence: ``evidence_verified`` only reports
whether the real ledger already holds an unexpired row for the same key.
"""

import time
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_ledger import read_valid_evidence
from synodx.orchestration.dispatch.dispatch_seats import build_selection_catalog
from synodx.policy.config.model_selection_config_helper import row_matches_any_role_binding
from synodx.orchestration.projects.project_capability_matrix import load_exhausted_models
from synodx.policy.routing.user_selection_policy import (
    SelectionPolicyError,
    normalize_pool_allowed_roles,
)

from synodx.interfaces.dashboard.dashboard_preview_helpers import (
    _AUDIT_SHAPE,
    _EXEC_SHAPE,
    _PreviewCandidates,
    _TIER_ORDER,
    _bucket_best,
    _candidate,
    _cost_sort_key,
    _credit_map,
    _identity,
    _is_allocatable,
    _is_free_row,
    _keep_explicit_preview_row,
    _load_prior,
    _policy_blocked_profiles,
    _pool_allowed_role_key,
    _pool_cap,
    _preferred_rank,
    _row_tier,
    _scan,
    _shape,
    preview_audit_roles,
    DEFAULT_AUDIT_ROLES,
)

from synodx.interfaces.dashboard import (
    dashboard_preview_helpers as _dashboard_preview_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _capped_group_keep(permission, pool, group, cap, covered, cover_key,
                       preferred, bindings, blocked=frozenset(),
                       cost_balance_mode='weighted_then_cost',
                       min_exec_per_bucket: int = 2):
    """Capped families for one pool; ``covered`` carries per-tier coverage.

    Disabled rows (``available is False``) are kept verbatim so the upstream
    selection policy can still report them as ``deselected``; they never enter
    the family bookkeeping, so they cannot shrink a cap or claim a family.
    Explicit preferred/bound rows survive as a bounded exception. In
    cost-prioritized modes every allocatable free candidate survives the cap,
    while paid exec candidates keep ``min_exec_per_bucket`` slots per
    ``(origin_family, tier)`` so lower tiers cannot crowd out higher ones.
    """
    keep = {(permission, pool, row['model_id'])
            for row in group if _keep_explicit_preview_row(row, preferred, bindings, blocked)}
    live = [row for row in group if _is_allocatable(row, blocked)]
    if not live:
        return keep
    explicit = [row for row in live if _preferred_rank(row, preferred) is not None
                or row_matches_any_role_binding(row, bindings)]
    per_family = (min_exec_per_bucket if permission == _EXEC_SHAPE[0]
                  and min_exec_per_bucket > 1 else 1)
    models = {row['model_id'] for row in explicit}

    def covered_for(row):
        return covered.setdefault((*cover_key, _row_tier(row)), set())

    def slot_key(row):
        if (cost_balance_mode != 'weighted_then_cost'
                and permission == _EXEC_SHAPE[0]):
            return row['origin_family'], _row_tier(row)
        return row['origin_family']

    def fill_family(family, ranked):
        slots = {}
        for peer in ranked:
            if peer['origin_family'] != family:
                continue
            slot = slot_key(peer)
            if slots.get(slot, 0) >= per_family:
                continue
            slots[slot] = slots.get(slot, 0) + 1
            models.add(peer['model_id'])
            covered_for(peer).add(family)

    if cost_balance_mode == 'weighted_then_cost':
        families = {row['origin_family'] for row in explicit}
        for row in explicit:
            covered_for(row).add(row['origin_family'])
        ranked = sorted(live, key=lambda row: (
            0 if row['origin_family'] not in covered_for(row) else 1,
            *_cost_sort_key(row, cost_balance_mode),
            0 if row.get('evidence_verified') else 1,
            -_TIER_ORDER.get(_row_tier(row), 0), row['model_id']))
        if per_family > 1:
            for family in families:
                fill_family(family, ranked)
    else:
        families = set()
        free_rows = [row for row in live if _is_free_row(row)]
        models.update(row['model_id'] for row in free_rows)
        for row in free_rows:
            covered_for(row).add(row['origin_family'])
        paid = [row for row in live if not _is_free_row(row)]
        ranked = sorted(paid, key=lambda row: (
            *_cost_sort_key(row, cost_balance_mode),
            0 if row['origin_family'] not in covered_for(row) else 1,
            0 if row.get('evidence_verified') else 1,
            -_TIER_ORDER.get(_row_tier(row), 0), row['model_id']))
    for row in ranked:
        if len(families) >= cap:
            break
        family = row['origin_family']
        if family in families:
            continue
        families.add(family)
        covered_for(row).add(family)
        fill_family(family, ranked)
    keep.update((permission, pool, model) for model in models)
    return keep


def _pool_capped(rows, preferred, bindings, blocked=frozenset(), min_families=0,
                 cost_balance_mode='weighted_then_cost', allowed_roles=None,
                 audit_roles=None, min_exec_per_bucket: int = 2):
    """Bound distinct families per (permission_set_id, pool), then fill cross-pool."""
    role_allowed = allowed_roles if isinstance(allowed_roles, Mapping) else {}
    groups = {}
    for row in rows:
        groups.setdefault((row['permission_set_id'], row['backend_pool_id']), []).append(row)
    role_keys = {
        key: _pool_allowed_role_key(key[0], key[1], role_allowed, audit_roles)
        for key in groups}
    pools = {row['permission_set_id']: set() for row in rows}
    for (permission, pool), group in groups.items():
        if role_keys[(permission, pool)] and any(
                _is_allocatable(row, blocked) for row in group):
            pools[permission].add(pool)
    caps = {permission: _pool_cap(len(names)) for permission, names in pools.items()}
    covered, keep = {}, set()
    for (permission, pool), group in groups.items():
        role_key = role_keys[(permission, pool)]
        if not role_key:
            keep.update((permission, pool, row['model_id'])
                        for row in group
                        if _keep_explicit_preview_row(row, preferred, bindings, blocked))
            continue
        keep.update(_capped_group_keep(
            permission, pool, group, caps[permission], covered,
            (permission, role_key), preferred, bindings, blocked,
            cost_balance_mode=cost_balance_mode,
            min_exec_per_bucket=min_exec_per_bucket))
    audit_covered = set()
    for (permission, _role_key, _tier), families in covered.items():
        if permission == _AUDIT_SHAPE[0]:
            audit_covered.update(families)
    if len(audit_covered) < min_families:
        eligible = [row for row in rows
                    if row['permission_set_id'] == _AUDIT_SHAPE[0]
                    and _is_allocatable(row, blocked)
                    and bool(role_keys.get(
                        (_AUDIT_SHAPE[0], row['backend_pool_id'])))]
        ranked = sorted(eligible, key=lambda row: (
            0 if row['origin_family'] not in audit_covered else 1,
            *_cost_sort_key(row, cost_balance_mode),
            0 if row.get('evidence_verified') else 1,
            -_TIER_ORDER.get(_row_tier(row), 0), row['backend_pool_id'], row['model_id']))
        for row in ranked:
            if len(audit_covered) >= min_families:
                break
            family = row['origin_family']
            if family in audit_covered:
                continue
            audit_covered.add(family)
            keep.add((_AUDIT_SHAPE[0], row['backend_pool_id'], row['model_id']))
    return [row for row in rows
            if (row['permission_set_id'], row['backend_pool_id'], row['model_id']) in keep]


def _prune_with_fallback(rows, effective_config: Mapping, catalog=None):
    """Return ``(pruned, fallback)`` without running an allocation trial.

    ``fallback`` is the bucketed set held in reserve for the caller to retry
    only if allocation on ``pruned`` actually fails. Keeping the trial out of
    this hot path avoids doubling preview latency on every feasible set.
    """
    cost_balance_mode = effective_config.get('cost_balance_mode', 'weighted_then_cost')
    if cost_balance_mode != 'weighted_then_cost':
        return list(rows), None
    preferred = effective_config.get('pool_preferred_models') or {}
    bindings = effective_config.get('role_model_bindings') or {}
    blocked = _policy_blocked_profiles(rows, effective_config)
    exec_roles = effective_config.get('exec_roles')
    min_exec_per_bucket = max(2, len(exec_roles)) if exec_roles else 2
    try:
        allowed_roles = normalize_pool_allowed_roles(
            effective_config.get('pool_allowed_roles'))
    except SelectionPolicyError:
        allowed_roles = {}
    audit_roles = preview_audit_roles(effective_config)
    bucketed = _bucket_best(rows, preferred, bindings, blocked,
                            cost_balance_mode=cost_balance_mode,
                            min_exec_per_bucket=min_exec_per_bucket)
    min_families = len(audit_roles)
    pruned = _pool_capped(bucketed, preferred, bindings, blocked,
                          min_families=min_families, cost_balance_mode=cost_balance_mode,
                          allowed_roles=allowed_roles, audit_roles=audit_roles,
                          min_exec_per_bucket=min_exec_per_bucket)
    fallback = bucketed if len(pruned) < len(bucketed) else None
    return pruned, fallback


def _prune_preview_candidates(rows, effective_config: Mapping, catalog=None) -> list[dict]:
    """Bound preview rows so the allocation search cannot explode.

    One survivor per (pool, family, tier) bucket, then a per-pool family cap
    widened cross-pool up to the declared quorum floor. Explicit
    ``pool_preferred_models`` and ``role_model_bindings`` choices always survive
    the cap, and verified evidence outranks unverified rows inside each cap.
    """
    pruned, _fallback = _prune_with_fallback(rows, effective_config, catalog)
    return pruned


def build_preview_candidates(project_root: Path, effective_config: Mapping, *,
                             candidates_path: Path | None = None,
                             now_ts: int | None = None,
                             global_config_path: Path | None = None) -> list[dict] | None:
    """Candidates for ``allocation_preview``, or ``None`` when discovery is empty."""
    root = Path(project_root)
    config = dict(effective_config)
    prior = _load_prior(root, config)
    scan = _scan(root, config, candidates_path, global_config_path=global_config_path)
    raw_models = [m for m in (scan.get('models') or ()) if isinstance(m, Mapping)]
    catalog = build_selection_catalog(raw_models)
    overrides = config.get('model_tier_overrides')
    credit_map = _credit_map(config)
    evidence = read_valid_evidence(root, now_ts=int(time.time()) if now_ts is None else int(now_ts))
    exhausted = load_exhausted_models(root)
    candidates = []
    for model in raw_models:
        identity = _identity(model, overrides, prior=prior)
        shape = _shape(identity[3]) if identity else None
        if shape is None:
            continue
        candidates.append(_candidate(
            model, identity, shape, credit_map, evidence, exhausted, prior=prior))
    pruned, fallback = _prune_with_fallback(candidates, config, catalog=catalog)
    if not pruned and not (catalog and config.get('role_model_bindings')):
        return None
    out = _PreviewCandidates(pruned)
    out.catalog_candidates = catalog
    out.fallback_candidates = fallback
    return out


from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixCorruptError,
)


install_facade_bridge(__name__, (_dashboard_preview_helpers,))
