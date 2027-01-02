"""Audit wave seat selection primitives and live hook container (Layer 6)."""

from __future__ import annotations

import contextvars
import copy
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from synodx.interfaces.cli import dispatch_command as dc
from synodx.orchestration.dispatch import dispatch_seats as ds
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.policy.routing.user_selection_policy import VALID_AUDIT_CONTEXT_MODES, VALID_AUDIT_PURPOSES
from synodx.interfaces.cli.audit_wave_advisory_plan import _advisory_budget_remaining
from synodx.interfaces.cli.audit_wave_validation import _req_attr

_FORCE_STRICT_HOLD_CTX: contextvars.ContextVar[bool] = contextvars.ContextVar(
    'audit_wave_force_strict_hold', default=False
)
_ROLE_REQUIREMENTS_CTX: contextvars.ContextVar[Mapping[str, Mapping[str, Any]] | None] = (
    contextvars.ContextVar('audit_wave_role_requirements', default=None)
)
_FORMAL_AUDIT_FAMILIES_CTX: contextvars.ContextVar[Any] = contextvars.ContextVar(
    'audit_wave_formal_audit_families', default=None
)
_EXCLUDE_PROFILES_CTX: contextvars.ContextVar[Any] = contextvars.ContextVar(
    'audit_wave_exclude_profiles', default=None
)
_ADVISORY_BUDGET_CTX: contextvars.ContextVar[Any] = contextvars.ContextVar(
    'audit_wave_advisory_budget', default=None
)


@dataclass(frozen=True)
class _AuditWaveHooks:
    """Read-only snapshot of live facade symbols threaded into submodule impls."""

    select_remaining: Callable[..., Any]
    select_remaining_strict: Callable[..., Any]
    select_for_state: Callable[..., Any]
    add_auto_advisory_requests: Callable[..., Any]
    build_role_requirements: Callable[..., Any]
    collect_occupancy: Callable[..., Any]
    plan_package_subset: Callable[..., Any]
    execute_single_audit: Callable[..., Any]
    try_wave_failure_recovery: Callable[..., Any]
    publish_terminal_seat_artifacts: Callable[..., Any]
    confirm_optional_cap: Callable[..., Any]
    plan_advisory_picks: Callable[..., Any]


def _resolve_roles_for_sample_req(req: Any) -> tuple[list[str], dict[str, Any], dict[str, Any]]:
    root = Path(_req_attr(req, 'project_root')).resolve()
    view = dc._config_view_for_args(root, req)
    effective = view['effective']
    roles_tuple = dc.resolve_audit_seats(view, explicit_roles=None)[0]
    roles = [str(r).strip() for r in roles_tuple if str(r).strip()]
    return roles, view, effective


def _build_role_requirements(
    requests: Mapping[str, Any],
    effective: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Resolve one immutable capability requirement per role in a package."""
    requirements: dict[str, dict[str, Any]] = {}
    for role, req in requests.items():
        purpose = _req_attr(req, 'audit_purpose', 'general')
        mode = _req_attr(req, 'context_mode', None)
        if purpose not in VALID_AUDIT_PURPOSES:
            raise ValueError('audit_purpose_invalid')
        if mode is not None and mode not in VALID_AUDIT_CONTEXT_MODES:
            raise ValueError('audit_context_mode_invalid')
        requirements[role] = dc.resolve_audit_seat_capability(
            role,
            audit_purpose=purpose,
            cli_context_mode=mode,
            effective=effective,
            cli_require_readonly_repo=bool(_req_attr(req, 'require_readonly_repo', False)),
            cli_require_sri=bool(_req_attr(req, 'require_sensitive_read_isolation', False)),
            is_wave_or_batch=True,
        )
    return requirements


def _capability_select_kwargs(
    roles: Any,
    role_requirements: Mapping[str, Mapping[str, Any]] | None,
) -> dict[str, Any]:
    """Derive flat capability kwargs aligned with per-role requirements."""
    if not isinstance(role_requirements, Mapping) or not role_requirements:
        return {}
    role_list = list(roles or ())
    if not role_list:
        selected_keys = list(role_requirements.keys())
    else:
        selected_keys = [r for r in role_list if r in role_requirements]
        for k, v in role_requirements.items():
            if k not in selected_keys and (
                v.get('is_advisory') or str(k).startswith('ADVISORY-')
            ):
                selected_keys.append(k)
    if not selected_keys:
        return {}
    audit_reqs = {k: dict(role_requirements[k]) for k in selected_keys}
    reqs = list(audit_reqs.values())
    flat_ro = 'readonly_repo' if any(
        r.get('required_tool_access') == 'readonly_repo' for r in reqs) else 'any'
    adv_ro = 'readonly_repo' if any(
        (r.get('is_advisory') or str(k).startswith('ADVISORY-'))
        and r.get('required_tool_access') == 'readonly_repo'
        for k, r in audit_reqs.items()) else 'any'
    return {
        'audit_role_requirements': audit_reqs,
        'required_tool_access': flat_ro,
        'advisory_required_tool_access': adv_ro,
        'require_sensitive_read_isolation': all(
            r.get('require_sensitive_read_isolation') is True for r in reqs),
        'audit_purpose': reqs[0].get('audit_purpose'),
    }


def _filter_readonly_ask_executors(executors: Any) -> Any:
    if isinstance(executors, Mapping):
        filtered: dict[Any, Any] = {}
        for key, item in executors.items():
            readonly = item.get('declared_readonly') if isinstance(item, Mapping) else getattr(item, 'declared_readonly', None)
            modes = item.get('modes') if isinstance(item, Mapping) else getattr(item, 'modes', None)
            mode_set = {str(m).strip().lower() for m in (modes or ())}
            if readonly is True and 'ask' in mode_set:
                filtered[key] = item
        return filtered
    if isinstance(executors, (list, tuple)):
        out = []
        for item in executors:
            readonly = item.get('declared_readonly') if isinstance(item, Mapping) else getattr(item, 'declared_readonly', None)
            modes = item.get('modes') if isinstance(item, Mapping) else getattr(item, 'modes', None)
            mode_set = {str(m).strip().lower() for m in (modes or ())}
            if readonly is True and 'ask' in mode_set:
                out.append(item)
        return out
    return executors


_RETRY_CTX = contextvars.ContextVar("audit_wave_retry", default=None)


def remember_quota_failure(state, role, pool, payload, record):
    """Remember pool scope separately from per-profile transient exclusions."""
    from synodx.runtime.evidence.capability_evidence_ledger import is_quota_or_billing_fault_reason
    from synodx.orchestration.dispatch.dispatch_plan_draft import quota_retry_limit
    info = payload.get("execution") or payload
    record.update({k: info[k] for k in ("upstream_error", "quota_isolation", "stop_reason",
                                       "qualified_stop_proven", "fault_kind") if k in info})
    reason = (payload.get("evidence_invalidation") or {}).get("reason")
    if not any(is_quota_or_billing_fault_reason(value) for value in
               (info.get("fault_kind"), info.get("error_code"), reason)):
        return
    state.setdefault("quota_failed_pools", {}).setdefault(role, set()).add(pool)
    price = state.get("attempt_prices", {}).get(role)
    bounds = state.setdefault("quota_retry_limits", {})
    requests = (state.get("spec") or {}).get("requests") or state.get("requests") or {}
    request = requests.get(role, state.get("sample_req"))
    bounds[role] = quota_retry_limit(price, bounds.get(role, _req_attr(request, "max_credit_multiplier")))


def _wave_selection_limits(root, view, req, executors):
    context = _RETRY_CTX.get()
    if context is None:
        return dc._load_public_prior(root, view), executors, _req_attr(req, "max_credit_multiplier")
    state, targets = context
    if "frozen_public_prior" not in state:
        state["frozen_public_prior"] = copy.deepcopy(dc._load_public_prior(root, view))
    denied = state.get("quota_failed_pools", {})
    caps = state.get("quota_retry_limits", {})
    # A global prefilter is safe only for restrictions common to every requested seat.
    pools = set.intersection(*(set(denied.get(r, ())) for r in targets)) if targets else set()
    limits = [max(caps[r] for r in targets)] if targets and all(r in caps for r in targets) else []
    if pools:
        if isinstance(executors, Mapping):
            executors = {k: v for k, v in executors.items() if _req_attr(v, "pool") not in pools}
        else:
            executors = [v for v in executors if _req_attr(v, "pool") not in pools]
    ceiling = _req_attr(req, "max_credit_multiplier") if len(targets) == 1 else None
    if ceiling is not None:
        limits.append(ceiling)
    return state["frozen_public_prior"], executors, min(limits) if limits else None


def eligible_wave_retry(state, role, pool, seat):
    if pool in state.get("quota_failed_pools", {}).get(role, ()):
        return False
    cost = seat.get("credit_multiplier")
    limit = state.get("quota_retry_limits", {}).get(role)
    if limit is not None and not (type(cost) in (int, float) and 0 <= cost <= limit):
        return False
    state.setdefault("attempt_prices", {})[role] = cost
    return True


def _select_remaining(
    req: Any,
    roles: Any,
    excluded: Any,
    busy: Any,
    limits: Any,
    *, formal_expected_cost: float | None = None,
    advisory_budget_remaining: float | None = None,
    require_advisory: bool | None = None,
) -> dict[str, Any]:
    """Jointly select remaining audit seats for a package using native dispatch_seats API."""
    budget = _ADVISORY_BUDGET_CTX.get() or {}
    formal_expected_cost = budget.get('formal_expected_cost', formal_expected_cost)
    advisory_budget_remaining = budget.get('advisory_budget_remaining', advisory_budget_remaining)
    require_advisory = budget.get('require_advisory', require_advisory)
    role_requirements = _ROLE_REQUIREMENTS_CTX.get()
    formal_audit_families = _FORMAL_AUDIT_FAMILIES_CTX.get()
    exclude_profiles = _EXCLUDE_PROFILES_CTX.get()
    root = Path(_req_attr(req, 'project_root')).resolve()
    view = dc._config_view_for_args(root, req)
    effective = view['effective']
    use_global_probe = dc._use_global_probe_fallbacks(root)
    use_global_exec = dc._use_global_executor_fallbacks(root)
    scan = dc._scan_project(root, effective, use_global_probe)
    executors = _filter_readonly_ask_executors(dc._load_executors(req, root, use_global_exec))
    evidence_policy, _meta = dc.with_dispatch_evidence_defaults(
        dc.resolve_evidence_policy(effective),
        cli_ttl_seconds=None,
    )
    prior_pool, prior_audit, _source = dc._prior_pool_usage(SimpleNamespace(prior_pool_usage=None), root)
    now_ts = int(time.time())
    active_cooldowns = dc._load_active_cooldowns(root, now_ts)
    probe_budget = dc._resolve_probe_budget(req, effective)
    quota_evidence = dc._resolve_quota(SimpleNamespace(quota_evidence=None), root)[0]
    public_prior, executors, ceiling = _wave_selection_limits(root, view, req, executors)
    recent_records = dc._recent_telemetry(root)
    enforce_default = dc._enforce_default(evidence_policy)

    busy_set = set(busy or ())
    limits_map = dict(limits) if isinstance(limits, Mapping) else {}
    policy_kwargs = dict(dc._advisory_policy_kwargs(effective))
    deficit_kwargs = {'prior_audit_deficits': dc._load_pool_deficits(root, 'audit'),
                      **dc._p1_policy_kwargs(effective)}
    for key in ('prior_audit_deficits', *dc._P1_POLICY_KEYS):
        if key in deficit_kwargs and not dc._accepts_keyword(ds.select_seats, key):
            deficit_kwargs.pop(key)
    if _FORCE_STRICT_HOLD_CTX.get() is True:
        policy_kwargs['audit_quorum_shortage_strategy'] = 'strict_hold'
    token = ds.AUDIT_OCCUPANCY.set((busy_set, limits_map))
    try:
        result = ds.select_seats(
            root,
            models=scan.get('models') if isinstance(scan, Mapping) else None,
            selection_policy=view['selection_policy'],
            executors=executors,
            exec_roles=(),
            prior_pool_usage=prior_pool,
            prior_audit_usage=prior_audit,
            min_exec_rank=1,
            recent_records=recent_records,
            project_id=effective.get('project_id') if isinstance(effective, Mapping) else None,
            audit_roles=tuple(roles),
            author_families=tuple(excluded),
            now_ts=now_ts,
            active_cooldowns=active_cooldowns,
            probe_budget=probe_budget,
            pool_coverage_probe=True,
            ondemand_probe=True,
            eager_background_probe=dc._should_eager_background_probe(
                SimpleNamespace(**req) if isinstance(req, Mapping) else req, effective),
            evidence_policy=evidence_policy,
            quota_evidence=quota_evidence,
            public_prior=public_prior,
            **({'max_credit_multiplier': ceiling} if ceiling is not None else {}),
            model_credit_multipliers=effective['model_credit_multipliers'],
            pool_concurrency_limits=effective.get('pool_concurrency_limits'),
            online_calibration_policy=effective.get('online_calibration_policy'),
            enforce_exec_le_audit_default=enforce_default,
            formal_audit_families=frozenset(formal_audit_families or ()),
            exclude_profiles=frozenset(exclude_profiles or ()),
            **({'formal_expected_cost': formal_expected_cost,
                'advisory_budget_remaining': advisory_budget_remaining,
                'require_advisory': require_advisory} if formal_expected_cost is not None else {}),
            **_capability_select_kwargs(roles, role_requirements),
            # P3-R1-005: forward the shortage/advisory policy so the audit wave
            # path cannot silently fall back to strict_hold.
            **policy_kwargs,
            **deficit_kwargs,
        )
    finally:
        ds.AUDIT_OCCUPANCY.reset(token)
    return dict(result) if isinstance(result, Mapping) else {'ok': False, 'hold': 'invalid_selector_result'}


def _select_remaining_strict_impl(
    req: Any,
    roles: Any,
    excluded: Any,
    busy: Any,
    limits: Any,
    *,
    hooks: _AuditWaveHooks,
) -> dict[str, Any]:
    """Run seat selection with shortage fallback forced to strict_hold."""
    token = _FORCE_STRICT_HOLD_CTX.set(True)
    try:
        return hooks.select_remaining(req, roles, excluded, busy, limits)
    finally:
        _FORCE_STRICT_HOLD_CTX.reset(token)


def _select_for_state_impl(
    state: dict[str, Any],
    roles: Any,
    excluded: Any,
    busy: Any,
    limits: Any,
    *,
    strict: bool = False,
    exclude_profiles: Any = None,
    advisory_role: str | Sequence[str] | None = None,
    apply_advisory_budget: bool = True,
    hooks: _AuditWaveHooks,
) -> dict[str, Any]:
    """Select seats with per-role requirements and occupied formal families."""
    target_roles = (
        (advisory_role.strip(),)
        if isinstance(advisory_role, str) and advisory_role.strip()
        else tuple(
            r.strip() for r in (advisory_role or ())
            if isinstance(r, str) and r.strip()
        )
    )
    raw_reqs = state.get('role_requirements')
    call_reqs = (
        {k: dict(v) for k, v in raw_reqs.items() if isinstance(v, Mapping)}
        if isinstance(raw_reqs, Mapping) else {}
    )
    for tr in target_roles:
        entry = dict(call_reqs.get(tr) or {})
        entry['_explicit_advisory_target'] = True
        call_reqs[tr] = entry
    for role in (*roles, *target_roles):
        pools = state.get("quota_failed_pools", {}).get(role)
        if pools:
            rule = call_reqs.setdefault(role, {})
            rule["quota_excluded_pools"] = sorted(pools)
            rule["quota_retry_limit"] = state["quota_retry_limits"][role]
    t_req = _ROLE_REQUIREMENTS_CTX.set(call_reqs or None)
    t_fam = _FORMAL_AUDIT_FAMILIES_CTX.set(state.get('selected_families'))
    role_exc = state.get('role_excluded_profiles') or {}
    merged_exc = set(exclude_profiles or ())
    for r in roles:
        merged_exc.update(role_exc.get(r, ()))
    for tr in target_roles:
        merged_exc.update(role_exc.get(tr, ()))
    t_exc = _EXCLUDE_PROFILES_CTX.set(merged_exc or None)
    selector = hooks.select_remaining_strict if strict else hooks.select_remaining
    budget = None
    if target_roles and apply_advisory_budget:
        role_sources = state.get('advisory_role_sources') or {}
        budget = {
            'formal_expected_cost': state['formal_expected_cost'],
            'advisory_budget_remaining': _advisory_budget_remaining(state),
            'require_advisory': any(role_sources.get(r) != 'optional' for r in target_roles),
        }
    t_budget = _ADVISORY_BUDGET_CTX.set(budget)
    retry_token = _RETRY_CTX.set((state, (*roles, *target_roles)))
    try:
        result = selector(state['sample_req'], roles, excluded, busy, limits)
        if isinstance(result, dict):
            allocation = result.get('allocation') or result
            mapping = allocation.get('eligible_competing_pools_by_seat')
            for key in ('audit_seats', 'advisory_seats'):
                for seat in result.get(key) or ():
                    if isinstance(seat, dict):
                        if seat.get('tier_taxonomy_version') is None:
                            seat['tier_taxonomy_version'] = CURRENT_TIER_TAXONOMY_VERSION
                        if isinstance(mapping, Mapping):
                            seat['_eligible_competing_pools_by_seat'] = copy.deepcopy(mapping)
        return result
    finally:
        _RETRY_CTX.reset(retry_token)
        _ADVISORY_BUDGET_CTX.reset(t_budget)
        _EXCLUDE_PROFILES_CTX.reset(t_exc)
        _FORMAL_AUDIT_FAMILIES_CTX.reset(t_fam)
        _ROLE_REQUIREMENTS_CTX.reset(t_req)
