"""Probe evidence planning, candidate construction and quota gating."""

import inspect
from collections.abc import Mapping

from synodx.policy.allocator.capability_discovery_allocator import AUDIT_RANK, execution_rank
from synodx.runtime.evidence.capability_evidence_ledger import plan_retests, read_valid_evidence
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.policy.routing.cost_routing_policy import resolve_config_credit, valid_credit_cost
from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixError, encode_model_key, load_project_known_quota,
    mark_project_model_quota, resolve_project_matrix_path,
)
from synodx.orchestration.dispatch.dispatch_executor_profile import resolve_readonly_fs_mediation
from synodx.orchestration.dispatch.seat_catalog_and_targets import _evidence_capabilities, _extract_fingerprint_str
from synodx.orchestration.dispatch.seat_coverage_probes import _EXEC_ROLE_RANK
from synodx.orchestration.dispatch.seat_probe_cooldown import (
    _filter_hard_fault_and_quarantined_eligible, _release_half_open_claims,
    claim_p1_quota_half_open_if_needed,
)
from synodx.orchestration.dispatch.seat_selection_diagnostics import (
    SeatProbeDeps, _AUDIT_PERMISSION, _EXEC_PERMISSION, _READONLY, _WRITE,
)
from synodx.orchestration.dispatch.dispatch_probe import (
    DEFAULT_RETEST_REASONS as _DEFAULT_RETEST_REASONS,
    REFRESH_STALE_REASONS as _REFRESH_STALE_REASONS,
    retest_reasons as _retest_reasons,
)


def _reason_is_active(key, reason, active, expected_fingerprints,
                      refresh_stale: bool) -> bool:
    if reason in active:
        return True
    if (reason == 'config_changed' and not refresh_stale
            and isinstance(expected_fingerprints, Mapping)):
        spec = expected_fingerprints.get(key)
        if isinstance(spec, Mapping) and spec.get('boundary_enforced') is True:
            return True
    return False


def _probe_targets(project_root, wanted, *, now_ts, refresh_stale, exec_roles,
                   audit_roles, author_families, ondemand_probe,
                   expected_fingerprints=None, conflict_keys=frozenset(),
                   advisory_seats_enabled=False) -> list:
    """Narrow probe targets to roles actually needed and uncovered evidence."""
    conflicts = set(conflict_keys or ())
    if not ondemand_probe:
        return [item for item in wanted
                if (item['pool'], item['model'], item['evidence_tier']) not in conflicts]
    exec_roles, audit_roles = tuple(exec_roles or ()), tuple(audit_roles or ())
    author_families = frozenset(author_families or ())
    allow_same_origin_audit = bool(advisory_seats_enabled)
    min_exec_rank = min((_EXEC_ROLE_RANK.get(role, 1) for role in exec_roles), default=1)
    min_audit_floor = 1 if allow_same_origin_audit else (2 if audit_roles else 1)
    candidates = []
    for item in wanted:
        if (item['pool'], item['model'], item['evidence_tier']) in conflicts:
            continue
        if item['kind'] == 'exec':
            if not exec_roles or execution_rank(item['tier']) < min_exec_rank:
                continue
        elif item['kind'] == 'audit':
            if not audit_roles and not allow_same_origin_audit:
                continue
            if AUDIT_RANK.get(item.get('tier'), 0) < min_audit_floor:
                continue
            if item['family'] in author_families and (not allow_same_origin_audit or item.get('tier') != 'tier_s1'):
                continue
        candidates.append(item)
    if refresh_stale:
        return candidates
    existing_valid = read_valid_evidence(
        project_root, now_ts=now_ts, expected_fingerprints=expected_fingerprints)
    existing_valid = {key: row for key, row in existing_valid.items()
                      if key not in conflicts}
    valid_keys = {(i['pool'], i['model'], i['evidence_tier']) for i in wanted} & existing_valid.keys()
    exec_count = sum(1 for i in wanted if i['kind'] == 'exec'
                     and (i['pool'], i['model'], i['evidence_tier']) in valid_keys)
    audit_families = {i['family'] for i in wanted if i['kind'] == 'audit'
                      and (i['pool'], i['model'], i['evidence_tier']) in valid_keys
                      and i['family'] not in author_families}
    has_same_origin_valid = any(
        i['kind'] == 'audit' and i['family'] in author_families
        and i.get('tier') == 'tier_s1' and (i['pool'], i['model'], i['evidence_tier']) in valid_keys
        for i in wanted
    )
    skip_exec = bool(exec_roles and exec_count >= max(2, len(exec_roles)))
    skip_formal_audit = bool(audit_roles and len(audit_families) >= len(audit_roles) + 1)
    result = []
    for item in candidates:
        if item['kind'] == 'exec' and skip_exec:
            continue
        if item['kind'] == 'audit':
            is_same_origin = item['family'] in author_families
            if is_same_origin:
                if has_same_origin_valid or item.get('tier') != 'tier_s1':
                    continue
            elif skip_formal_audit:
                continue
        result.append(item)
    return result


def _prober_args(prober, base_args, max_workers, pool_concurrency_limits) -> dict:
    """Forward parallelism options only when the prober accepts them."""
    args = dict(base_args)
    try:
        params = inspect.signature(prober).parameters
    except (TypeError, ValueError):
        return args
    accepts_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    if 'max_workers' in params or accepts_kwargs:
        args['max_workers'] = max_workers
    if 'pool_concurrency_limits' in params or accepts_kwargs:
        args['pool_concurrency_limits'] = pool_concurrency_limits
    return args


def _planned_probe_item(item, reason, *, now_ts, explicit_now_ts: bool) -> dict:
    """Attach the planning clock; only deterministic clocks pin evidence failure time."""
    planned = {**item, 'reason': reason, 'now_ts': now_ts}
    if explicit_now_ts:
        planned['evidence_now_ts'] = now_ts
    return planned


def _wanted_map(wanted) -> dict:
    return {(item['pool'], item['model'], item['evidence_tier']): item for item in wanted}


def _run_probes_impl(project_root, wanted, *, now_ts, refresh_stale, prober_parts,
                     exec_roles=(), audit_roles=(), author_families=(),
                     ondemand_probe=True, probe_max_workers=4, pool_concurrency_limits=None,
                     expected_fingerprints=None, conflict_keys=frozenset(),
                     change_driven=True, explicit_now_ts=False,
                     advisory_seats_enabled=False, retest_reasons_fn=None,
                     quota_evidence=None, probe_budget: int | None = None):
    """Plan retests, run the active ones, load unexpired ledger rows."""
    reasons_fn = retest_reasons_fn or _retest_reasons
    probe_wanted = _probe_targets(
        project_root, wanted, now_ts=now_ts, refresh_stale=refresh_stale,
        exec_roles=exec_roles, audit_roles=audit_roles,
        author_families=author_families, ondemand_probe=ondemand_probe,
        expected_fingerprints=expected_fingerprints, conflict_keys=conflict_keys,
        advisory_seats_enabled=advisory_seats_enabled)
    plan = plan_retests(
        project_root, [(i['pool'], i['model'], i['evidence_tier']) for i in wanted],
        now_ts=now_ts, policy=prober_parts['policy'],
        expected_fingerprints=expected_fingerprints)
    reasons = {(row['pool'], row['model'], row['evidence_tier']): row['reason'] for row in plan}
    active = reasons_fn(refresh_stale, change_driven=change_driven)
    wanted_map = _wanted_map(wanted)
    deps = SeatProbeDeps(
        _candidate, _resolve_cost, _extract_fingerprint_str, _planned_probe_item,
        lambda *_a, **_k: {}, lambda *_a, **_k: {})
    p_ctx = {
        'project_root': project_root, 'now_ts': now_ts, 'refresh_stale': refresh_stale,
        'expected_fps': expected_fingerprints, 'evidence_policy': prober_parts['policy'],
        'quota_evidence': quota_evidence, 'budget_state': {'half_open_used': 0},
        'half_open_claims': [],
    }
    probe_map = _filter_hard_fault_and_quarantined_eligible(
        p_ctx, _wanted_map(probe_wanted), deps=deps)
    planned = []
    try:
        for key, item in probe_map.items():
            if type(probe_budget) is int and len(planned) >= max(0, probe_budget):
                break
            if key not in reasons or not _reason_is_active(
                    key, reasons[key], active, expected_fingerprints, refresh_stale):
                continue
            claims_before = len(p_ctx['half_open_claims'])
            if not claim_p1_quota_half_open_if_needed(p_ctx, key, item, reasons, deps=deps):
                continue
            if len(p_ctx['half_open_claims']) > claims_before:
                p_ctx['budget_state']['half_open_used'] = 1
            planned.append(_planned_probe_item(
                item, reasons[key], now_ts=now_ts, explicit_now_ts=explicit_now_ts))
        args = _prober_args(prober_parts['prober'], prober_parts['prober_args'],
                            probe_max_workers, pool_concurrency_limits)
        probed = prober_parts['prober'](planned, **args) if planned else []
    finally:
        _release_half_open_claims(p_ctx)
    probes = {(row['pool'], row['model'], row['evidence_tier']): row
              for row in probed if isinstance(row, Mapping)}
    return reasons, active, wanted_map, probes


def _retest_row(item, reason, probe) -> dict:
    row = {'pool': item['pool'], 'model': item['model'],
           'evidence_tier': item['evidence_tier'], 'reason': reason, 'probed': probe is not None}
    if probe is not None:
        row['probe'] = {'ok': bool(probe.get('ok')), 'failure_reason': probe.get('failure_reason')}
    return row


def _usable_evidence(project_root, wanted, *, now_ts, refresh_stale, prober_parts,
                     exec_roles=(), audit_roles=(), author_families=(),
                     ondemand_probe=True, probe_max_workers=4, pool_concurrency_limits=None,
                     expected_fingerprints=None, conflict_keys=frozenset(),
                     change_driven=True, explicit_now_ts=False,
                     advisory_seats_enabled=False, quota_evidence=None,
                     probe_budget: int | None = None):
    """Ledger evidence per wanted item after running planned retests."""
    reasons, active, wanted_map, probes = _run_probes_impl(
        project_root, wanted, now_ts=now_ts, refresh_stale=refresh_stale,
        prober_parts=prober_parts, exec_roles=exec_roles, audit_roles=audit_roles,
        author_families=author_families, ondemand_probe=ondemand_probe,
        probe_max_workers=probe_max_workers,
        pool_concurrency_limits=pool_concurrency_limits,
        expected_fingerprints=expected_fingerprints,
        conflict_keys=conflict_keys, change_driven=change_driven,
        explicit_now_ts=explicit_now_ts,
        advisory_seats_enabled=advisory_seats_enabled,
        quota_evidence=quota_evidence, probe_budget=probe_budget)
    hard_before = _project_hard_quota(project_root)
    for key, probe in probes.items():
        if isinstance(probe, Mapping) and probe.get('ok') is True:
            ident = (key[0], key[1])
            if hard_before.get(ident) is True:
                try:
                    mark_project_model_quota(
                        project_root, ident[0], ident[1],
                        quota_exhausted=False, source='live_probe', now_ts=now_ts)
                except (ProjectCapabilityMatrixError, OSError, ValueError):
                    pass
    valid = read_valid_evidence(
        project_root, now_ts=now_ts, expected_fingerprints=expected_fingerprints)
    usable, retests, skipped = {}, [], []
    for key, item in wanted_map.items():
        reason, row = reasons.get(key), valid.get(key)
        if key in conflict_keys:
            retests.append(_retest_row(item, reason or 'config_changed', None))
            skipped.append(('probe_failed:executor_resolved_model_mismatch', item))
            continue
        if reason is None and row is not None:
            usable[key] = row
            continue
        if _reason_is_active(key, reason, active, expected_fingerprints,
                             refresh_stale):
            probe = probes.get(key)
            if probe is None:
                retests.append(_retest_row(item, reason, None))
                if row is not None:
                    usable[key] = row
                else:
                    skipped.append(('not_retested:probe_not_run', item))
                continue
            retests.append(_retest_row(item, reason, probe))
            if probe.get('ok') and row is not None:
                usable[key] = row
            elif probe.get('ok'):
                skipped.append(('evidence_ttl_unknown', item))
            else:
                skipped.append((f'probe_failed:{probe.get("failure_reason")}', item))
            continue
        retests.append(_retest_row(item, reason, None))
        if row is not None:
            usable[key] = row  # refresh_due: still unexpired, stays consumable
        else:
            skipped.append((f'not_retested:{reason}', item))
    return usable, retests, skipped


def _candidate_capability_fields(item, evidence) -> dict:
    """Attach evidenced capability fields only when ask profile metadata exists."""
    if item.get('has_ask_profile') is not True:
        return {}
    meta = {key: item.get(key) for key in (
        'declared_tool_access', 'declared_sri', 'execution_style',
        'recommended_roles', 'excluded_roles')}
    tool_access, sri = _evidence_capabilities(item, evidence, meta)
    mediation = resolve_readonly_fs_mediation(
        item.get('_ask_profile'),
        evidence_row=evidence,
        expected_fingerprint=item.get('_ask_fingerprint'),
        now_ts=item.get('_selection_now_ts'),
        project_root=item.get('_project_root'),
    )
    return {
        'tool_access': tool_access,
        'sensitive_read_isolation': sri,
        'readonly_fs_mediation': mediation,
        'execution_style': item.get('execution_style') or 'unspecified',
        'recommended_roles': list(item.get('recommended_roles') or ()),
        'excluded_roles': list(item.get('excluded_roles') or ()),
    }


def _candidate_impl(item, evidence, quota, cost, cost_source, expected_fps=None, *,
                    extract_fingerprint_str_fn=None) -> dict:
    extract = extract_fingerprint_str_fn or _extract_fingerprint_str
    audit = item['kind'] == 'audit'
    fingerprint = extract(
        expected_fps, (item['pool'], item['model'], item['evidence_tier']))
    result = {
        'profile_id': encode_model_key(item['pool'], item['model']), 'runtime_id': item['runtime_id'],
        'model_id': item['model'], 'exact_model_id': item['model'], 'observed_model_id': item.get('observed_model_id'), 'declared_family': item.get('declared_family'),
        'permission_set_id': _AUDIT_PERMISSION if audit else _EXEC_PERMISSION,
        'origin_family': item['family'], 'backend_pool_id': item['pool'],
        'tier': item['tier'], 'capability_tier': item['tier'],
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        'evidence_tier': item['evidence_tier'], 'handshake_passed': True,
        'available': True, 'quota_exhausted': quota.get('quota_exhausted'),
        'expires_at': evidence['expires_at'], 'credit_multiplier': cost, 'cost_source': cost_source,
        'preferred_rank': item.get('preferred_rank'), 'bound_roles': list(item.get('bound_roles') or ()),
        'supported_efforts': list(item.get('supported_efforts') or ()), 'executor_fingerprint': fingerprint,
    }
    if isinstance(quota.get('quota_origin'), str) and quota['quota_origin'].strip():
        result['quota_origin'] = quota['quota_origin'].strip()
    for key in ('default_auto_call_disabled', 'explicit_pool_bound_roles'):
        if key in item:
            result[key] = item[key]
    result.update(_candidate_capability_fields(item, evidence))
    return result


def _candidate(item, evidence, quota, cost, cost_source, expected_fps=None) -> dict:
    return _candidate_impl(item, evidence, quota, cost, cost_source, expected_fps=expected_fps,
                           extract_fingerprint_str_fn=_extract_fingerprint_str)


def _resolve_cost(quota, multipliers, item, *, prior=None):
    """Cost chain: explicit quota > live config/prior > persisted matrix fallback > unknown."""
    q = quota if isinstance(quota, Mapping) else {}
    explicit, origin, q_origin = q.get('credit_multiplier'), q.get('credit_origin'), q.get('quota_origin')
    if valid_credit_cost(explicit) and origin != 'matrix_derived' and (q_origin != 'matrix_persisted' or origin == 'declared'):
        return explicit, 'declared'
    cost, source = resolve_config_credit(multipliers, item['model'], item['tier'], pool=item['pool'], prior=prior)
    if cost is not None:
        return cost, source
    if valid_credit_cost(explicit) and origin != 'matrix_derived' and q_origin == 'matrix_persisted':
        return explicit, 'matrix_persisted'
    return None, None


def _project_matrix_quota_snapshot(project_root) -> dict | None:
    """Load matrix quota flags; None means missing or unreadable (fail-closed)."""
    if project_root is None:
        return None
    try:
        if not resolve_project_matrix_path(project_root).is_file():
            return None
        known = load_project_known_quota(project_root)
    except (ProjectCapabilityMatrixError, OSError, ValueError):
        return None
    return {
        key: bool(row.get('quota_exhausted'))
        for key, row in known.items()
        if isinstance(row, Mapping) and type(row.get('quota_exhausted')) is bool
    }


def _project_hard_quota(project_root) -> dict:
    snap = _project_matrix_quota_snapshot(project_root) or {}
    return {k: True for k, v in snap.items() if v is True}


def _quota_gated_impl(wanted, usable, quota_evidence, multipliers, project_root=None,
                      prior=None, expected_fps=None, *, candidate_fn=None,
                      resolve_cost_fn=None):
    """Candidates only for wanted items with explicit quota declarations."""
    candidate_fn = candidate_fn or _candidate
    resolve_cost_fn = resolve_cost_fn or _resolve_cost
    evidence = quota_evidence if isinstance(quota_evidence, Mapping) else {}
    live_snap = _project_matrix_quota_snapshot(project_root)
    candidates, skipped = [], []
    for key, item in _wanted_map(wanted).items():
        if key not in usable:
            continue
        quota = evidence.get((item['pool'], item['model']))
        declared = isinstance(quota, Mapping) and type(quota.get('quota_exhausted')) is bool
        if not declared:
            skipped.append(('quota_evidence_missing', item))
            continue
        effective_quota = dict(quota)
        ident = (item['pool'], item['model'])
        if quota.get('quota_origin') == 'matrix_persisted':
            if live_snap is not None and ident in live_snap:
                effective_quota['quota_exhausted'] = bool(live_snap[ident])
        elif live_snap is not None and live_snap.get(ident) is True:
            effective_quota['quota_exhausted'] = True
        cost, source = resolve_cost_fn(effective_quota, multipliers, item, prior=prior)
        if cost is None:
            skipped.append(('cost_evidence_missing', item))
            continue
        candidates.append(candidate_fn(
            item, usable[key], effective_quota, cost, source,
            expected_fps=expected_fps))
    return candidates, skipped


def _quota_gated(wanted, usable, quota_evidence, multipliers, project_root=None,
                 prior=None, expected_fps=None):
    return _quota_gated_impl(wanted, usable, quota_evidence, multipliers, project_root=project_root,
                             prior=prior, expected_fps=expected_fps,
                             candidate_fn=_candidate, resolve_cost_fn=_resolve_cost)
