"""Layer 6: Mediated readonly overflow promotion and keyed budget settlement."""

from __future__ import annotations

import copy
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace

from synodx.interfaces.cli.dispatch_cmd_audit_preflight import (
    _OverflowBudget,
    _audit_capability_policy,
    _raise_unmediated_overflow_blocked,
)
from synodx.interfaces.cli.dispatch_cmd_audit_seats import _audit_seat_requirement
from synodx.interfaces.cli.dispatch_cmd_holds import _load_public_prior
from synodx.interfaces.cli.dispatch_cmd_package_select import _advisory_policy_kwargs
from synodx.interfaces.cli.dispatch_cmd_receipt_quota import (
    _enforce_default,
    _load_active_cooldowns,
    _load_executors,
    _prior_pool_usage,
    _resolve_quota,
    _scan_project,
    _use_global_executor_fallbacks,
    _use_global_probe_fallbacks,
)
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.dispatch.working_tree_diff import build_working_tree_packaged_context
from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.policy.routing.user_selection_policy import (
    evaluate_overflow_readonly_promotion,
    normalize_audit_capability_policy,
)
from synodx.runtime.evidence.capability_evidence_policy import (
    resolve_evidence_policy,
    with_dispatch_evidence_defaults,
)

_OVERFLOW_POLICY_BLOCKED_CODES = frozenset({
    'overflow_to_readonly_repo_blocked',
    'overflow_unmediated_readonly_blocked',
})


def apply_overflow_promotion_to_seat_req(
    seat_req: Mapping,
    audit_policy: Mapping | None,
    *,
    is_auto_escalation: bool,
    effective_source: str | None = None,
    stripped_packaged_blocks: bool = False,
) -> dict:
    """Apply overflow promotion onto a copy of seat_req without over-escalating floors."""
    policy = normalize_audit_capability_policy(audit_policy)
    updated = dict(seat_req)
    updated['effective_context_mode'] = 'readonly_repo'
    if effective_source is not None:
        updated['effective_source'] = effective_source
    if stripped_packaged_blocks:
        updated['stripped_packaged_blocks'] = True
    if is_auto_escalation:
        updated['required_tool_access'] = 'readonly_repo'
        if not policy['allow_unmediated_readonly_overflow']:
            updated['require_sensitive_read_isolation'] = True
            updated['require_readonly_fs_exclusive'] = True
    return updated


def _build_exclusive_role_reqs(role_list: list[str], seat_req) -> dict[str, dict]:
    role_reqs: dict[str, dict] = {}
    for r in role_list:
        base = (
            seat_req.get(r)
            if isinstance(seat_req, Mapping) and r in seat_req and isinstance(seat_req.get(r), Mapping)
            else seat_req if isinstance(seat_req, Mapping) else {}
        )
        copy_req = {
            **dict(base),
            'required_tool_access': 'readonly_repo',
            'effective_context_mode': 'readonly_repo',
            'require_sensitive_read_isolation': True,
            'require_readonly_fs_exclusive': True,
        }
        if ADVISORY_ROLE_RE.fullmatch(r):
            copy_req['_explicit_advisory_target'] = True
        role_reqs[r] = copy_req
    return role_reqs


def check_mediated_overflow_candidate_eligible(
    root: Path | str,
    *,
    config_view: Mapping,
    roles: Sequence[str],
    seat_req: Mapping | Mapping[str, Mapping],
    author_families: Sequence[str] = (),
    exclude_profiles: frozenset[str] | set[str] = frozenset(),
    executors=None,
    now_ts: int | None = None,
    args=None,
    formal_audit_families: Sequence[str] = (),
) -> bool:
    """Verify via ONE joint select_seats call that exclusive mediated candidates exist."""
    role_list = [str(r).strip() for r in (roles or ()) if isinstance(r, str) and r.strip()]
    if not role_list:
        return False
    root_path = Path(root).resolve()
    effective = config_view.get('effective') if isinstance(config_view, Mapping) else {}
    selection_policy = config_view.get('selection_policy') if isinstance(config_view, Mapping) else {}
    ts = int(time.time()) if now_ts is None else int(now_ts)
    ns = SimpleNamespace(
        executors=getattr(args, 'executors', None),
        prior_pool_usage=getattr(args, 'prior_pool_usage', None),
        quota_evidence=getattr(args, 'quota_evidence', None),
    )
    eff_execs = (
        executors if executors is not None
        else _load_executors(ns, root_path, _use_global_executor_fallbacks(root_path))
    )
    scan = _scan_project(root_path, effective, _use_global_probe_fallbacks(root_path))
    ev_policy, _ = with_dispatch_evidence_defaults(resolve_evidence_policy(effective))
    prior_pool, prior_audit, _ = _prior_pool_usage(ns, root_path)
    quota = _resolve_quota(ns, root_path)[0]
    formal_roles = tuple(r for r in role_list if not ADVISORY_ROLE_RE.fullmatch(r))
    adv_roles = tuple(r for r in role_list if ADVISORY_ROLE_RE.fullmatch(r))
    role_reqs = _build_exclusive_role_reqs(role_list, seat_req)
    adv_kw = dict(_advisory_policy_kwargs(effective))
    if adv_roles:
        adv_kw['advisory_seats_enabled'] = True
        adv_kw['advisory_seat_count'] = max(int(adv_kw.get('advisory_seat_count') or 1), len(adv_roles))
    try:
        sel = select_seats(
            root_path, models=scan.get('models') if isinstance(scan, Mapping) else None,
            selection_policy=selection_policy or {}, executors=eff_execs, exec_roles=(),
            audit_roles=formal_roles, author_families=tuple(author_families or ()),
            formal_audit_families=frozenset(formal_audit_families or ()), now_ts=ts,
            refresh_stale=False, evidence_policy=ev_policy, quota_evidence=quota,
            prior_pool_usage=prior_pool, prior_audit_usage=prior_audit,
            enforce_exec_le_audit_default=_enforce_default(ev_policy),
            pool_concurrency_limits=effective.get('pool_concurrency_limits') or None,
            model_credit_multipliers=effective.get('model_credit_multipliers'),
            active_cooldowns=_load_active_cooldowns(root_path, ts), probe_budget=0,
            pool_coverage_probe=False, ondemand_probe=False, eager_background_probe=False,
            public_prior=_load_public_prior(root_path, config_view),
            exclude_profiles=frozenset(exclude_profiles or ()), audit_role_requirements=role_reqs,
            required_tool_access='readonly_repo',
            advisory_required_tool_access='readonly_repo' if adv_roles else 'any',
            require_sensitive_read_isolation=True,
            audit_purpose=next(iter(role_reqs.values())).get('audit_purpose'), **adv_kw,
        )
    except Exception:
        return False
    if not isinstance(sel, Mapping):
        return False
    if formal_roles:
        if sel.get('ok') is not True:
            return False
        assigned_formal = {str(s.get('role')) for s in (sel.get('audit_seats') or ()) if isinstance(s, Mapping) and s.get('role')}
        if not set(formal_roles).issubset(assigned_formal):
            return False
    if adv_roles:
        assigned_adv = {str(s.get('role')) for s in (sel.get('advisory_seats') or ()) if isinstance(s, Mapping) and s.get('role')}
        if not set(adv_roles).issubset(assigned_adv):
            return False
    return True


def evaluate_overflow_promotion_with_mediation(
    root: Path | str | None,
    audit_policy: Mapping | None,
    *,
    seat_requirement: Mapping | None,
    config_view: Mapping | None = None,
    roles: Sequence[str] | None = None,
    role: str | None = None,
    author_families: Sequence[str] = (),
    exclude_profiles: frozenset[str] | set[str] = frozenset(),
    executors=None,
    valid_evidence=None,
    now_ts: int | None = None,
    args=None,
    has_mediated_override: bool | None = None,
    formal_audit_families: Sequence[str] = (),
) -> dict:
    """Evaluate overflow promotion policy, checking live mediated eligibility when needed."""
    del valid_evidence
    policy = normalize_audit_capability_policy(audit_policy)
    req = seat_requirement if isinstance(seat_requirement, Mapping) else {}
    probe = evaluate_overflow_readonly_promotion(
        policy, seat_requirement=req, has_mediated_readonly_executor=True,
    )
    if not probe['applicable'] or not probe['is_auto_escalation'] or not probe['allowed']:
        return probe
    if policy['allow_unmediated_readonly_overflow']:
        return probe
    if has_mediated_override is not None:
        has_med = has_mediated_override is True
    else:
        target_roles = (
            tuple(roles) if roles is not None
            else ((role,) if isinstance(role, str) and role.strip() else ())
        )
        if root is None or config_view is None or not target_roles:
            has_med = False
        else:
            ts = int(time.time()) if now_ts is None else int(now_ts)
            has_med = check_mediated_overflow_candidate_eligible(
                root, config_view=config_view, roles=target_roles, seat_req=req,
                author_families=author_families, exclude_profiles=exclude_profiles,
                executors=executors, now_ts=ts, args=args,
                formal_audit_families=formal_audit_families,
            )
    return evaluate_overflow_readonly_promotion(
        policy, seat_requirement=req, has_mediated_readonly_executor=has_med,
    )


def settle_overflow_budget_for_outcome(
    budget: _OverflowBudget | None,
    key: str | None,
    *,
    process_spawned: bool | None,
    re_queued: bool = False,
) -> str | None:
    """Tri-state keyed budget settlement: True->commit, False+terminal->release, None->retain."""
    if not isinstance(budget, _OverflowBudget) or not isinstance(key, str) or not key.strip():
        return None
    if process_spawned is True:
        return 'committed' if budget.commit(key) else None
    if process_spawned is False:
        if re_queued:
            return 'retained_for_retry'
        return 'released' if budget.release(key) else None
    return 'retained_unknown'


def overflow_policy_blocked_code(outcome: Mapping, payload_code: str | None = None) -> str | None:
    ec = outcome.get('error_code') if isinstance(outcome, Mapping) else None
    if isinstance(ec, str) and ec in _OVERFLOW_POLICY_BLOCKED_CODES:
        return ec
    if isinstance(payload_code, str) and payload_code in _OVERFLOW_POLICY_BLOCKED_CODES:
        return payload_code
    return None


def evaluate_wave_overflow_promotion(
    state: Mapping, role: str, role_req: Mapping, *, exclude_profiles=frozenset(),
) -> dict:
    cfg_view = (
        {'effective': state['effective'], 'selection_policy': state.get('selection_policy') or {}}
        if isinstance(state.get('effective'), Mapping) else None
    )
    return evaluate_overflow_promotion_with_mediation(
        state.get('project_root'), state.get('audit_capability_policy'),
        seat_requirement=role_req, config_view=cfg_view, role=role,
        author_families=tuple(state.get('author_families') or ()),
        exclude_profiles=frozenset(exclude_profiles or ()),
        formal_audit_families=tuple(state.get('selected_families') or ()),
    )


def settle_role_overflow_reservation(
    state: Mapping, role: str, process_spawned: bool | None, *, re_queued: bool = False,
) -> None:
    role_req = (state.get('role_requirements') or {}).get(role)
    if not isinstance(role_req, dict):
        return
    key = role_req.get('_overflow_budget_reservation_key')
    if not key:
        return
    settle_overflow_budget_for_outcome(
        state.get('overflow_budget'), key, process_spawned=process_spawned, re_queued=re_queued,
    )
    if not re_queued and process_spawned is None:
        role_req['_overflow_budget_unknown_spawn_retained'] = True
    elif not re_queued and process_spawned is not None:
        role_req.pop('_overflow_budget_reservation_key', None)
        role_req.pop('_overflow_budget_unknown_spawn_retained', None)


def maybe_promote_overflow_to_readonly(
    args,
    root: Path,
    config_view: Mapping,
    write_set: list[str],
    code_anchor: str,
    overflow_budget: _OverflowBudget,
    *,
    roles: Sequence[str] | None = None,
    author_families: Sequence[str] = (),
    executors=None,
    valid_evidence=None,
    now_ts: int | None = None,
) -> tuple[object, bool, dict]:
    """Evaluate working-tree overflow per role, reserve keyed budget, or fail closed."""
    detail: dict = {'overflow_detected': False, 'promoted_roles': [], 'blocked_roles': {}, 'floor_roles': []}
    if (getattr(args, 'context_mode', None) not in (None, 'auto')
            or getattr(args, 'require_readonly_repo', False)
            or getattr(args, 'require_sensitive_read_isolation', False)):
        return args, False, detail
    effective = config_view.get('effective') if isinstance(config_view, Mapping) else {}
    policy = _audit_capability_policy(effective)
    from synodx.orchestration.dispatch.working_tree_diff import review_context_options
    pkg = build_working_tree_packaged_context(
        root, write_set=write_set, code_anchor=code_anchor,
        max_bytes=int(policy['packaged_context_max_bytes']),
        **review_context_options(args),
        max_files=int(policy['packaged_context_max_files']),
    )
    if pkg.get('ok') or not (pkg.get('overflow') or pkg.get('unsupported_object')):
        return args, False, detail
    detail['overflow_detected'] = True
    detail['overflow_reason'] = pkg.get('reason')
    role_list = [str(r).strip() for r in (roles or ('REVIEW-1',)) if isinstance(r, str) and r.strip()]
    ts = int(time.time()) if now_ts is None else int(now_ts)
    role_promos: dict[str, dict] = {}
    auto_roles: list[str] = []
    for role in role_list:
        base_req = _audit_seat_requirement(args, effective, {'role': role})
        promo = evaluate_overflow_promotion_with_mediation(
            root, policy, seat_requirement=base_req, config_view=config_view,
            role=role, author_families=author_families, executors=executors,
            valid_evidence=valid_evidence, now_ts=ts, args=args,
        )
        if not promo['applicable']:
            continue
        if not promo['is_auto_escalation']:
            role_promos[role] = apply_overflow_promotion_to_seat_req(
                base_req, policy, is_auto_escalation=False,
                effective_source='readonly_floor_packaged_overflow_no_budget',
            )
            detail['floor_roles'].append(role)
            continue
        if not promo['allowed']:
            detail['blocked_roles'][role] = promo['reason']
            continue
        auto_roles.append(role)
        role_promos[role] = apply_overflow_promotion_to_seat_req(
            base_req, policy, is_auto_escalation=True,
            effective_source='packaged_context_overflow_rerouted_to_readonly_repo',
        )
    reserved_keys: dict[str, str] = {}
    if auto_roles:
        for role in auto_roles:
            key = f'wt:{role}'
            if not overflow_budget.try_reserve(key):
                for rk in reserved_keys.values():
                    overflow_budget.release(rk)
                return args, False, detail
            reserved_keys[role] = key
        detail['promoted_roles'] = list(auto_roles)
    if not role_promos:
        return args, False, detail
    promoted = copy.copy(args)
    promoted._auto_overflow_promoted_ro = bool(auto_roles)
    promoted._role_overflow_promotions = role_promos
    promoted._role_overflow_blocked = dict(detail['blocked_roles'])
    promoted._wt_reserved_budget_keys = reserved_keys
    return promoted, bool(role_promos), detail


def apply_role_overflow_promotion_to_seat_args(s_args, args, role: str) -> None:
    """Apply per-role overflow promotion only onto approved seats, never siblings."""
    role_promos = getattr(args, '_role_overflow_promotions', None) or {}
    promo_req = role_promos.get(role)
    if not isinstance(promo_req, Mapping):
        return
    req_p = dict(promo_req)
    s_args.seat_requirement = req_p
    s_args.context_mode = 'readonly_repo'
    s_args.require_readonly_repo = True
    if req_p.get('require_readonly_fs_exclusive') is True:
        s_args.require_sensitive_read_isolation = True


def should_decouple_working_tree_advisory(
    args, effective: Mapping | None, role: str, *, plan_req_tool_access: str | None = None,
) -> bool:
    """Return True iff Layer 2 allows decoupling this advisory seat to diff-attachment mode."""
    if not ADVISORY_ROLE_RE.fullmatch(role):
        return False
    role_promos = getattr(args, '_role_overflow_promotions', None) or {}
    blocked_roles = getattr(args, '_role_overflow_blocked', None) or {}
    if isinstance(role_promos.get(role), Mapping) or role in blocked_roles:
        return False
    wave_args = copy.copy(args)
    wave_args._wave_scheduled_seat = True
    req = _audit_seat_requirement(wave_args, effective or {}, {'role': role})
    if req.get('required_tool_access') != 'any' or req.get('effective_context_mode') == 'readonly_repo':
        return False
    if req.get('effective_source') == 'advisory_cli_ro_decoupled':
        return plan_req_tool_access in (None, 'any')
    return bool(getattr(args, '_auto_overflow_promoted_ro', False)) and plan_req_tool_access != 'readonly_repo'
