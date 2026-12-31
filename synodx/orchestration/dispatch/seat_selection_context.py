"""Selection input preparation, context assembly and receipt body helpers."""

import contextvars
import inspect
from collections.abc import Mapping

from synodx.policy.allocator import capability_discovery_allocator as cda
from synodx.policy.routing.cost_routing_policy import normalize_model_credit_multipliers
from synodx.policy.routing.user_selection_policy import apply_user_selection_policy, validate_selection_policy
from synodx.orchestration.dispatch.seat_catalog_and_targets import _classify, _classify_package_impl, _expected_fingerprints, _filter_cooldowns, build_selection_catalog
from synodx.orchestration.dispatch.seat_coverage_runtime import _cost_routing_metadata, _package_request, _resolve_prior, _uncovered_enabled_pools
from synodx.orchestration.dispatch.seat_evidence_and_quota import _quota_gated
from synodx.orchestration.dispatch.seat_probe_simulation import _enabled_positive_weight_pools, _probe_budget_summary
from synodx.orchestration.dispatch.seat_selection_diagnostics import _resolve_advisory_policy, _resolve_shortage_advisory_allowed

_ADVISORY_ACL_PLACEHOLDER = 'REVIEW-__advisory_acl__'
_SHORTAGE_ADVISORY_ALLOWED_CTX = contextvars.ContextVar(
    'synodx_shortage_advisory_allowed', default=None)


def _wrap_select_seats_with_shortage(select_fn):
    def wrapped(project_root, *, shortage_advisory_allowed=None, **kwargs):
        token = _SHORTAGE_ADVISORY_ALLOWED_CTX.set(shortage_advisory_allowed)
        try:
            return select_fn(project_root, **kwargs)
        finally:
            _SHORTAGE_ADVISORY_ALLOWED_CTX.reset(token)
    sig = inspect.signature(select_fn)
    extra = inspect.Parameter(
        'shortage_advisory_allowed', inspect.Parameter.KEYWORD_ONLY, default=None)
    wrapped.__signature__ = sig.replace(
        parameters=[*sig.parameters.values(), extra])
    wrapped.__name__ = getattr(select_fn, '__name__', 'select_seats')
    return wrapped


def _separate_advisory_acl(policy):
    """Hide ADVISORY-* ACL tokens from strict validation, keep original rules."""
    if not isinstance(policy, Mapping):
        return policy, {}
    raw = policy.get('pool_allowed_roles')
    if not isinstance(raw, Mapping):
        return policy, {}
    sanitized_map, advisory_acl, changed = {}, {}, False
    for pool, rules in raw.items():
        if not isinstance(rules, (list, tuple)):
            sanitized_map[pool] = rules
            continue
        kept, cleaned, has_advisory = [], [], False
        for rule in rules:
            if isinstance(rule, str) and rule.strip():
                token = rule.strip()
                cleaned.append(token)
                if cda.ADVISORY_ROLE_RE.fullmatch(token):
                    has_advisory = True
                    continue
            kept.append(rule)
        if has_advisory:
            changed = True
            advisory_acl[pool] = list(dict.fromkeys(cleaned))
            sanitized_map[pool] = kept + [_ADVISORY_ACL_PLACEHOLDER]
        else:
            sanitized_map[pool] = list(rules)
    if not changed:
        return policy, {}
    sanitized = dict(policy)
    sanitized['pool_allowed_roles'] = sanitized_map
    return sanitized, advisory_acl


def _restore_advisory_acl(selection, advisory_acl):
    if not advisory_acl:
        return selection
    allowed = dict(selection.get('pool_allowed_roles') or {})
    allowed.update({pool: list(rules) for pool, rules in advisory_acl.items()})
    selection['pool_allowed_roles'] = allowed
    return selection


def _restricted_profiles(profiles, exclude_profiles=frozenset(), restrict_pools=None):
    """Apply failover exclusions and pool restrictions consistently upstream."""
    excluded = {str(p).strip() for p in (exclude_profiles or ()) if isinstance(p, str)}
    pools = ({str(p).strip() for p in restrict_pools if isinstance(p, str)}
             if restrict_pools is not None else None)
    if not excluded and pools is None:
        return list(profiles)
    return [row for row in profiles
            if (pools is None
                or (row.get('backend_pool_id') or row.get('account_group_id')) in pools)
            and row.get('profile_id') not in excluded
            and row.get('model_id') not in excluded]


def _capability_ctx(audit_role_requirements=None, required_tool_access='any',
                    advisory_required_tool_access='any',
                    require_sensitive_read_isolation=False, audit_purpose=None,
                    exclude_profiles=frozenset(), restrict_pools=None,
                    formal_audit_families=frozenset()):
    return {
        'audit_role_requirements': audit_role_requirements,
        'required_tool_access': required_tool_access,
        'advisory_required_tool_access': advisory_required_tool_access,
        'require_sensitive_read_isolation': bool(require_sensitive_read_isolation),
        'audit_purpose': audit_purpose,
        'exclude_profiles': frozenset(exclude_profiles or ()),
        'restrict_pools': restrict_pools,
        'formal_audit_families': frozenset(formal_audit_families or ()),
    }


def _prepare_selection_inputs_impl(project_root, models, selection_policy, audit_roles,
                                   model_credit_multipliers, public_prior,
                                   exclude_profiles=frozenset(), restrict_pools=None, *,
                                   build_catalog_fn=None, resolve_prior_fn=None,
                                   separate_acl_fn=None, restore_acl_fn=None,
                                   restricted_profiles_fn=None):
    build_catalog = build_catalog_fn or build_selection_catalog
    resolve_prior = resolve_prior_fn or _resolve_prior
    separate_acl = separate_acl_fn or _separate_advisory_acl
    restore_acl = restore_acl_fn or _restore_advisory_acl
    restricted = restricted_profiles_fn or _restricted_profiles
    multipliers = normalize_model_credit_multipliers(model_credit_multipliers or {})
    raw_profiles = build_catalog(models)
    safe_policy, advisory_acl = separate_acl(selection_policy)
    selection = apply_user_selection_policy(
        raw_profiles, safe_policy, audit_roles=tuple(audit_roles))
    policy_norm = validate_selection_policy(safe_policy)
    selection.setdefault('cost_balance_mode', policy_norm['cost_balance_mode'])
    selection.setdefault('pool_allowed_roles', policy_norm['pool_allowed_roles'])
    restore_acl(selection, advisory_acl)
    selection['selected_profiles'] = restricted(
        selection['selected_profiles'], exclude_profiles, restrict_pools)
    prior = resolve_prior(public_prior, policy_norm, project_root, selection_policy)
    return multipliers, raw_profiles, selection, prior


def _shortage_ctx(strategy, enabled, count, min_r, min_s, fallback,
                  shortage_advisory_allowed=None) -> dict:
    return {
        'audit_quorum_shortage_strategy': strategy,
        'advisory_seats_enabled': enabled,
        'advisory_seat_count': count,
        'quorum_shortage_min_reviewers': min_r,
        'quorum_shortage_min_supervisors': min_s,
        'degraded_audit_fallback_tiers': fallback,
        'shortage_advisory_allowed': shortage_advisory_allowed,
    }


def _classify_selection_impl(selection, executors, selection_policy, prior, package, *,
                             classify_fn=None, classify_package_fn=None):
    overrides = (selection_policy or {}).get('model_tier_overrides') or {}
    classify = classify_fn or _classify
    if package is None:
        return classify(
            selection['selected_profiles'], executors, overrides, prior=prior)
    classify_package = classify_package_fn or _classify_package_impl
    return classify_package(
        selection['selected_profiles'], executors, overrides, prior,
        purpose=str(package.get('purpose') or 'work'))


def _resolve_eager_background_probe(eager_background_probe, probe_budget_state,
                                    purpose: str, refresh_stale: bool) -> bool:
    if isinstance(eager_background_probe, bool):
        return eager_background_probe
    if (isinstance(probe_budget_state, Mapping)
            and isinstance(probe_budget_state.get('eager_background_probe'), bool)):
        return probe_budget_state['eager_background_probe']
    if purpose == 'plan':
        return bool(refresh_stale)
    return True


def _build_selection_body(
    retests, selection, merged_skips, max_credit_multiplier, multipliers, *,
    pool_coverage_probe, raw_profiles, coverage_state, warnings, usable,
) -> dict:
    body = {
        'retests': retests,
        'gate_summary': _gate_summary(selection),
        'skipped': merged_skips,
        'cost_routing': _cost_routing_metadata(max_credit_multiplier, multipliers),
    }
    if pool_coverage_probe:
        enabled_pools = _enabled_positive_weight_pools(selection, raw_profiles)
        body.update({
            'probe_budget': _probe_budget_summary(coverage_state),
            'warnings': warnings,
            'uncovered_enabled_pools': _uncovered_enabled_pools(
                merged_skips, usable, enabled_pools),
        })
    return body


def _prepare_seat_candidates_impl(selection, executors, selection_policy, prior,
                                  package, active_cooldowns, now_ts, evidence_policy,
                                  refresh_stale=False, *, classify_selection_fn=None,
                                  expected_fingerprints_fn=None, filter_cooldowns_fn=None):
    from synodx.runtime.evidence.capability_evidence_policy import change_driven_reprobe_enabled
    classify_selection = classify_selection_fn or _classify_selection_impl
    expected_fingerprints = expected_fingerprints_fn or _expected_fingerprints
    filter_cooldowns = filter_cooldowns_fn or _filter_cooldowns
    wanted, skipped = classify_selection(
        selection, executors, selection_policy, prior, package)
    expected_fps, conflict_keys = expected_fingerprints(
        wanted, executors, evidence_policy)
    wanted, cooldown_skipped = filter_cooldowns(
        wanted, active_cooldowns, now_ts, expected_fps=expected_fps,
        refresh_stale=refresh_stale)
    for item in wanted:
        item['_selection_now_ts'] = now_ts
    change_driven, _ = change_driven_reprobe_enabled(evidence_policy)
    return wanted, skipped, cooldown_skipped, expected_fps, conflict_keys, change_driven


def _build_select_context_impl(
    project_root, models, selection_policy, audit_roles, model_credit_multipliers,
    public_prior, eligible_exec_roles, min_exec_rank, purpose, recent_records,
    project_id, failed_attempts, free_trial_min_rank, task_trait,
    audit_quorum_shortage_strategy, advisory_seats_enabled, advisory_seat_count,
    quorum_shortage_min_reviewers, quorum_shortage_min_supervisors,
    degraded_audit_fallback_tiers, exclude_profiles, restrict_pools,
    shortage_advisory_allowed=None, *,
    resolve_advisory_policy_fn=None, prepare_selection_inputs_fn=None,
    package_request_fn=None,
):
    resolve_advisory = resolve_advisory_policy_fn or _resolve_advisory_policy
    prepare_inputs = prepare_selection_inputs_fn or _prepare_selection_inputs_impl
    package_request = package_request_fn or _package_request
    shortage = resolve_advisory(
        selection_policy, audit_quorum_shortage_strategy, advisory_seats_enabled,
        advisory_seat_count, quorum_shortage_min_reviewers,
        quorum_shortage_min_supervisors, degraded_audit_fallback_tiers)
    if shortage_advisory_allowed is None:
        shortage_advisory_allowed = _SHORTAGE_ADVISORY_ALLOWED_CTX.get()
    allowed = _resolve_shortage_advisory_allowed(
        selection_policy, shortage[0], shortage[1], shortage_advisory_allowed)
    multipliers, raw_profiles, selection, prior = prepare_inputs(
        project_root, models, selection_policy, audit_roles,
        model_credit_multipliers, public_prior,
        exclude_profiles=exclude_profiles, restrict_pools=restrict_pools)
    selection['shortage_advisory_allowed'] = allowed
    shortage_policy = _shortage_ctx(*shortage, shortage_advisory_allowed=allowed)
    package = package_request(
        eligible_exec_roles, min_exec_rank, purpose, recent_records,
        project_id, failed_attempts, prior,
        free_trial_min_rank=free_trial_min_rank, task_trait=task_trait,
        cascade_routing_policy=selection.get('cascade_routing_policy'))
    return shortage, shortage_policy, multipliers, raw_profiles, selection, prior, package


def _apply_p1_overrides(selection, ratio, absolute, advisory_cap, half_life, clamp):
    overrides = {'cost_tolerance_ratio': ratio, 'cost_tolerance_abs': absolute,
                 'advisory_paid_cost_cap_ratio': advisory_cap,
                 'deficit_decay_half_life_sec': half_life, 'deficit_clamp_max': clamp}
    selection.update({key: value for key, value in overrides.items() if value is not None})


def _selection_body_for_candidates_impl(
    wanted, usable, quota, multipliers, *, root, prior, fingerprints, retests,
    selection, skips, max_multiplier, coverage_probe, raw_profiles,
    coverage_state, warnings, quota_gated_fn=None, build_selection_body_fn=None,
    merged_skips_fn=None,
):
    quota_gated = quota_gated_fn or _quota_gated
    build_body = build_selection_body_fn or _build_selection_body
    merged_skips = merged_skips_fn or _merged_skips
    for item in wanted:
        item['_project_root'] = root
    candidates, quota_skipped = quota_gated(
        wanted, usable, quota, multipliers, project_root=root,
        prior=prior, expected_fps=fingerprints)
    body = build_body(
        retests, selection, merged_skips(skips[0], skips[1], quota_skipped, skips[2]),
        max_multiplier, multipliers, pool_coverage_probe=coverage_probe,
        raw_profiles=raw_profiles, coverage_state=coverage_state, warnings=warnings, usable=usable)
    return candidates, body


def _seat_prober_parts(prober, evidence_policy, executors, project_root, ttl_seconds):
    return {'prober': prober, 'policy': evidence_policy,
            'prober_args': {'executors': executors, 'project_root': project_root,
                            'evidence_policy': evidence_policy, 'ttl_seconds': ttl_seconds}}


def _seat_capability_with_budget(formal_expected_cost, advisory_budget_remaining,
                                 require_advisory, **kwargs):
    policy = _capability_ctx(**kwargs)
    for key, value in (('formal_expected_cost', formal_expected_cost),
                       ('advisory_budget_remaining', advisory_budget_remaining),
                       ('require_advisory', require_advisory)):
        if value is not None:
            policy[key] = value
    return policy


def _evidence_for(candidate, usable) -> dict:
    key = (candidate['backend_pool_id'], candidate['model_id'], candidate['evidence_tier'])
    return usable.get(key, {})


def _gate_summary(selection) -> dict:
    return {'deselected': selection['deselected_profiles'],
            'disabled_pools': sorted(selection['disabled_pools'])}


def _merged_skips(classified, probe_skipped, quota_skipped, cooldown_skipped=()) -> dict:
    merged = {'probe_or_evidence': [], 'quota_or_cost': [], 'cooldown': list(cooldown_skipped), **classified}
    for bucket, rows in (('probe_or_evidence', probe_skipped), ('quota_or_cost', quota_skipped)):
        merged.setdefault(bucket, [])
        merged[bucket].extend({'pool': item['pool'], 'model': item['model'], 'reason': reason}
                              for reason, item in rows)
    return merged
