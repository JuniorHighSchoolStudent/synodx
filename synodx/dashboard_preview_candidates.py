"""Preview-only candidates synthesized from the live discovery scan.

The dashboard config preview must show what the seat allocator would do with
the current discovery snapshot. These candidates are marked ``preview_only``
and never write capability evidence: ``evidence_verified`` only reports
whether the real ledger already holds an unexpired row for the same key.
"""

import importlib
import math
import time
from collections.abc import Mapping
from pathlib import Path

from .capability_evidence_ledger import read_valid_evidence
from .capability_evidence_tiers import (
    AUDIT_RANK,
    CURRENT_TIER_TAXONOMY_VERSION,
    EXEC_RANK,
    derive_tier,
    normalize_capability_tier,
    resolve_item_taxonomy_version,
)
from .cost_quota_policy import CostQuotaPolicyError, free_first_cost_bucket
from .cost_routing_policy import (
    CostRoutingPolicyError, normalize_model_credit_multipliers, resolve_config_credit,
)
from .dispatch_quorum import resolve_audit_seats
from .dispatch_seats import build_selection_catalog
from .layered_config_manager import LayeredConfigError, load_public_prior_for_config
from .model_selection_config_helper import (
    build_selection_policy_from_effective_config, row_matches_any_role_binding)
from .pool_gate_policy import PoolGatePolicyError
from .project_capability_matrix import load_exhausted_models
from .store_project_capability_matrix import ProjectCapabilityMatrixCorruptError, encode_model_key
from .user_selection_policy import (
    SelectionPolicyError, UNKNOWN_FAMILY_SENTINELS, apply_user_selection_policy,
    evaluate_pool_role_allowed, normalize_pool_allowed_roles, resolve_effective_family)

DEFAULT_AUDIT_ROLES = ('REVIEW-SPEC', 'REVIEW-QUALITY', 'SUP')
_EXEC_SHAPE = ('verified_isolated_worktree_write', 'verified_isolated_write', 0.2)
_AUDIT_SHAPE = ('readonly_zero_shell_zero_write', 'verified_readonly_invocation', 0.5)


def preview_audit_roles(effective_config: Mapping) -> tuple[str, ...]:
    """Audit seat names for the preview; the declared quorum wins, else defaults.

    ``resolve_audit_seats`` reads the config view (``{'effective': ...}``), so
    the bare effective mapping is wrapped; an undeclared quorum keeps the
    documented default seats instead of silently allocating none.
    """
    quorum = resolve_audit_seats(
        {'effective': dict(effective_config)}, explicit_roles=None)[1]
    if quorum.get('origin') == 'config' and quorum.get('roles'):
        return tuple(quorum['roles'])
    return DEFAULT_AUDIT_ROLES


def _shape(tier):
    if tier in EXEC_RANK:
        return _EXEC_SHAPE
    if tier in AUDIT_RANK:
        return _AUDIT_SHAPE
    return None


def _identity(model, overrides, prior=None):
    """``(pool, model_id, family, tier)`` or ``None`` when any part is unknown."""
    pool = str(model.get('pool') or model.get('runtime') or '').strip()
    model_id = str(model.get('model_id') or '').strip()
    family = resolve_effective_family(model)
    if not pool or not model_id or family in UNKNOWN_FAMILY_SENTINELS:
        return None
    probed = model.get('capability_tier')
    probed_ver = resolve_item_taxonomy_version(model, None, default=1)
    tier = derive_tier(
        model_id, model_tier_overrides=overrides, probed_tier=probed,
        pool=pool, prior=prior, allow_prior=True,
        probed_taxonomy_version=probed_ver,
    )
    if tier is None:
        return None
    if tier in AUDIT_RANK:
        official = derive_tier(
            model_id, model_tier_overrides=overrides, probed_tier=probed,
            pool=pool, prior=None, allow_prior=False,
            probed_taxonomy_version=probed_ver,
        )
        if official is None:
            return None
    return pool, model_id, str(family), tier


def _candidate(model, identity, shape, credit_map, valid_evidence,
               exhausted=frozenset(), *, prior=None):
    pool, model_id, family, tier = identity
    permission, evidence_tier, fallback = shape
    credit, source = resolve_config_credit(
        credit_map, model_id, tier, pool=pool, prior=prior)
    observed = str(model.get('observed_model_id') or '').strip()
    declared = str(model.get('declared_family') or '').strip()
    candidate = {
        'profile_id': encode_model_key(pool, model_id),
        'runtime_id': str(model.get('runtime') or pool),
        'model_id': model_id, 'exact_model_id': model_id, 'permission_set_id': permission,
        'origin_family': family, 'backend_pool_id': pool,
        'model_source': str(model.get('model_source') or 'official'),
        'tier': tier, 'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        'evidence_tier': evidence_tier, 'handshake_passed': True,
        'available': bool(model.get('available', True)),
        'quota_exhausted': (pool, model_id) in exhausted,
        'expires_at': 100, 'credit_multiplier': fallback if credit is None else credit,
        'cost_source': source if credit is not None else None,
        'credit_is_preview_fallback': credit is None,
        'preview_only': True,
        'evidence_verified': (pool, model_id, evidence_tier) in valid_evidence,
    }
    if observed:
        candidate['observed_model_id'] = observed
    if declared and declared not in UNKNOWN_FAMILY_SENTINELS:
        candidate['declared_family'] = declared
    return candidate


def _load_prior(root: Path, effective_config: Mapping) -> dict | None:
    if effective_config.get('public_prior_path') is None:
        return None
    try:
        return load_public_prior_for_config(root, effective_config)
    except (LayeredConfigError, CostQuotaPolicyError):
        raise


def _credit_map(effective_config):
    try:
        return normalize_model_credit_multipliers(effective_config.get('model_credit_multipliers'))
    except CostRoutingPolicyError:
        return {}


def _policy_blocked_profiles(candidates, config):
    try:
        policy = build_selection_policy_from_effective_config(config)
        result = apply_user_selection_policy(
            candidates, policy, audit_roles=preview_audit_roles(config))
    except (SelectionPolicyError, PoolGatePolicyError, ValueError, KeyError):
        return frozenset()
    return frozenset(str(r.get('profile_id') or '')
                     for r in result.get('deselected_profiles') or ()
                     if r.get('profile_id'))


def _scan(root, effective_config, candidates_path, global_config_path=None):
    """Live discovery scan resolved lazily: the routes module is an interface."""
    routes = importlib.import_module('.dashboard_control_center_routes', __package__)
    fallbacks = routes._fallback_probe_paths(global_config_path=global_config_path)
    return routes.run_control_center_scan(
        root, effective_config=effective_config, candidates_path=candidates_path,
        force_probe=False, fallback_probe_paths=fallbacks)


_TIER_ORDER = {**AUDIT_RANK, **EXEC_RANK}


def _row_tier(row) -> str:
    raw = row.get('tier')
    if not isinstance(raw, str) or not raw.strip():
        return ''
    ver = resolve_item_taxonomy_version(
        row, CURRENT_TIER_TAXONOMY_VERSION, default=CURRENT_TIER_TAXONOMY_VERSION)
    return normalize_capability_tier(raw, taxonomy_version=ver) or ''


class _PreviewCandidates(list):
    """Preview rows that still carry the full pre-filter identity catalog."""

    def __init__(self, rows):
        super().__init__(rows)
        self.catalog_candidates: list[dict] = []
        self.fallback_candidates: list[dict] | None = None


def _is_allocatable(row, blocked=frozenset()) -> bool:
    return (row.get('available') is not False and not row.get('quota_exhausted')
            and row.get('profile_id') not in blocked)


def _preferred_rank(row, preferred):
    listing = preferred.get(row['backend_pool_id']) or []
    return listing.index(row['model_id']) if row['model_id'] in listing else None


def _keep_explicit_preview_row(row, preferred, bindings, blocked=frozenset()) -> bool:
    return (_preferred_rank(row, preferred) is not None
            or row_matches_any_role_binding(row, bindings)
            or row.get('available') is False
            or row['backend_pool_id'] in ('model', 'profile')
            or row.get('quota_exhausted') is True
            or row.get('profile_id') in blocked)


def _cost_sort_key(row, cost_balance_mode):
    """Order rows by the configured cost balance mode before preference."""
    cost = row.get('credit_multiplier')
    valid = (isinstance(cost, (int, float)) and not isinstance(cost, bool)
             and math.isfinite(cost) and cost >= 0)
    value = float(cost) if valid else float('inf')
    if cost_balance_mode == 'free_first_weighted':
        return (free_first_cost_bucket(cost if valid else None), value)
    if cost_balance_mode == 'cost_first':
        return (value,)
    return ()


def _pool_allowed_role_key(permission, pool, allowed_roles,
                           audit_roles) -> tuple[str, ...]:
    """Exact seat tuple ``pool`` may serve for this permission bucket."""
    if permission == _EXEC_SHAPE[0]:
        return tuple(
            role for role in ('EXEC-E1', 'EXEC-E2', 'EXEC-E3')
            if evaluate_pool_role_allowed(pool, role, allowed_roles))
    if permission == _AUDIT_SHAPE[0]:
        return tuple(
            role for role in (audit_roles or DEFAULT_AUDIT_ROLES)
            if evaluate_pool_role_allowed(pool, role, allowed_roles))
    return ()


def _bucket_best(rows, preferred, bindings, blocked=frozenset(),
                 cost_balance_mode='weighted_then_cost', min_exec_per_bucket: int = 2):
    """Best row per (pool, family, tier), plus every explicit choice.

    Exec buckets keep up to ``min_exec_per_bucket`` allocatable rows so two
    exec seats sharing a family are not pruned to one; audit buckets keep one.
    Explicit ``pool_preferred_models`` and ``role_model_bindings`` rows are
    kept even when the bucket already has survivors: a user selection is a
    bounded exception to the bucket rule, deduped by model id in order.
    """
    buckets = {}
    for row in rows:
        key = (row['backend_pool_id'], row['origin_family'], _row_tier(row))
        buckets.setdefault(key, []).append(row)
    kept = []
    for bucket in buckets.values():
        def order(row):
            rank = _preferred_rank(row, preferred)
            return (0 if _is_allocatable(row, blocked) else 1,
                    *_cost_sort_key(row, cost_balance_mode),
                    0 if rank is not None else 1, rank or 0,
                    0 if row.get('evidence_verified') else 1, row['model_id'])
        ranked = sorted(bucket, key=order)
        is_exec = ranked[0]['permission_set_id'] == _EXEC_SHAPE[0]
        limit = max(1, min_exec_per_bucket) if is_exec else 1
        allocatable = [row for row in ranked if _is_allocatable(row, blocked)]
        selected = allocatable[:limit] if allocatable else ranked[:1]
        chosen, seen = [], set()
        for row in selected:
            if row['model_id'] not in seen:
                seen.add(row['model_id'])
                chosen.append(row)
        for row in ranked:
            if (row['model_id'] not in seen
                    and _keep_explicit_preview_row(row, preferred, bindings, blocked)):
                seen.add(row['model_id'])
                chosen.append(row)
        kept.extend(chosen)
    return kept


def _pool_cap(active_pools):
    """Families kept per pool: tighter as more pools share the search space."""
    if active_pools >= 5:
        return 1
    if active_pools >= 3:
        return 2
    return 3 if active_pools == 2 else 6


def _is_free_row(row) -> bool:
    return free_first_cost_bucket(row.get('credit_multiplier')) == 0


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
