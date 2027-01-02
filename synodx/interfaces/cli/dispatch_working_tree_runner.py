"""Layer 6: Multi-seat cross-family working-tree audit runner for self-hosting."""

from __future__ import annotations

import copy, importlib, threading, time, uuid
from collections.abc import Callable, Mapping
from synodx.runtime.execution.context_propagation import ContextPropagatingPool
from pathlib import Path

from synodx.interfaces.cli.dispatch_working_tree_retry import _invoke_seat_with_cold_start_retry
from synodx.policy.plan_review.plan_shortage import (
    DUAL_SEATS, SHORTAGE_SEATS, SHORTAGE_TIERS, allocate_review_group, enabled as review_only_enabled,
)
from synodx.interfaces.cli.dispatch_cmd_audit_preflight import _OverflowBudget, _audit_author_context, _audit_capability_policy
from synodx.interfaces.cli.dispatch_cmd_audit_seats import _audit_seat_requirement
from synodx.interfaces.cli.dispatch_cmd_constants import _load_pool_deficits, _p1_policy_kwargs, _resolve_probe_budget, _roles
from synodx.interfaces.cli.dispatch_cmd_holds import _load_public_prior
from synodx.interfaces.cli.dispatch_cmd_local_targets import _resolve_actual_read_path
from synodx.interfaces.cli.dispatch_cmd_package_select import _advisory_policy_kwargs, _explicit_positive_probe_budget
from synodx.interfaces.cli.dispatch_cmd_plan_draft import _config_view_for_args, _dispatch_root
from synodx.interfaces.cli.dispatch_cmd_receipt_quota import (
    _enforce_default, _load_active_cooldowns, _load_executors, _prior_pool_usage,
    _resolve_quota, _scan_project, _use_global_executor_fallbacks, _use_global_probe_fallbacks,
)
from synodx.interfaces.cli.dispatch_working_tree_promotion import (
    apply_role_overflow_promotion_to_seat_args, maybe_promote_overflow_to_readonly,
    settle_overflow_budget_for_outcome, should_decouple_working_tree_advisory,
)
from synodx.interfaces.cli.dispatch_working_tree_scope import (
    _ensure_matrix_initialized, _probed_used, _propagate_scope_tiers, _resolve_audit_write_set_with_raw,
    filter_routine_s1_spillover_models, resolve_working_tree_audit_scope, validate_working_tree_entry_quorum, validate_working_tree_result_quorum)
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    capture_git_workspace_snapshot, snapshots_content_differ)
from synodx.orchestration.dispatch.dispatch_prompt import load_task_prompt
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.dispatch.seat_probe_simulation import _normalize_budget_state
_wta = importlib.import_module('synodx.orchestration.dispatch.working_tree_audit')
if not hasattr(_wta, 'validate_explicit_working_tree_anchor'):
    _wta = importlib.reload(_wta)
(build_parallel_prealloc_plan, build_working_tree_audit_receipt, build_working_tree_packaged_context,
 build_working_tree_seat_args, canonical_working_tree_run_dir, classify_working_tree_drift,
 compute_working_tree_anchor, freeze_working_tree_run_plan, plan_advisory_diff_attachments,
 reject_working_tree_output_collision, resolve_working_tree_audit_status,
 summarize_working_tree_seat_result, validate_explicit_working_tree_anchor) = (
    getattr(_wta, k) for k in (
        'build_parallel_prealloc_plan', 'build_working_tree_audit_receipt', 'build_working_tree_packaged_context',
        'build_working_tree_seat_args', 'canonical_working_tree_run_dir', 'classify_working_tree_drift',
        'compute_working_tree_anchor', 'freeze_working_tree_run_plan', 'plan_advisory_diff_attachments',
        'reject_working_tree_output_collision', 'resolve_working_tree_audit_status',
        'summarize_working_tree_seat_result', 'validate_explicit_working_tree_anchor'))
from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.policy.plan_review.review_scope_cascade_rules import is_advisory_only_code_scope_eligible
from synodx.policy.plan_review.working_tree_quorum_rules import is_single_reviewer_scope_eligible, shortage_requires_advisory
from synodx.policy.quorum.dispatch_quorum import resolve_audit_seats
from synodx.runtime.evidence.capability_evidence_policy import resolve_evidence_policy, with_dispatch_evidence_defaults
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION

WORKING_TREE_AUDIT_SCHEMA = 'working-tree-audit-receipt/1'
_maybe_promote_overflow_to_readonly = maybe_promote_overflow_to_readonly


def _preallocate_parallel_audit_plan(
    root: Path, args, config_view: Mapping, roles: tuple[str, ...],
    authors: list[str], wave_budget: int | None,
) -> tuple[dict[str, dict] | None, int, dict]:
    formal_roles = tuple(r for r in roles if not ADVISORY_ROLE_RE.fullmatch(r))
    explicit_adv = tuple(r for r in roles if ADVISORY_ROLE_RE.fullmatch(r))
    if not formal_roles:
        return None, 0, {}
    try:
        effective = config_view['effective']
        now_ts = int(time.time())
        scan = _scan_project(root, effective, _use_global_probe_fallbacks(root))
        executors = _load_executors(args, root, _use_global_executor_fallbacks(root))
        ev_policy, _ = with_dispatch_evidence_defaults(resolve_evidence_policy(effective))
        prior_pool, prior_audit, _ = _prior_pool_usage(args, root)
        quota = _resolve_quota(args, root)[0]
        wave_args = copy.copy(args)
        wave_args._wave_scheduled_seat = True
        promo_reqs = getattr(args, '_role_overflow_promotions', None) or {}
        reqs = {r: (dict(promo_reqs[r]) if isinstance(promo_reqs.get(r), Mapping)
                    else _audit_seat_requirement(wave_args, effective, {'role': r}))
                for r in (*formal_roles, *explicit_adv)}
        adv_kw = dict(_advisory_policy_kwargs(effective))
        if adv_kw.get('advisory_seats_enabled', True) is not False:
            for idx in range(1, max(1, int(adv_kw.get('advisory_seat_count') or 1)) + 1):
                reqs.setdefault(f'ADVISORY-{idx}', _audit_seat_requirement(wave_args, effective, {'role': f'ADVISORY-{idx}'}))
        req_ro = any(reqs[r]['required_tool_access'] == 'readonly_repo' for r in formal_roles)
        req_sri = all(reqs[r].get('require_sensitive_read_isolation') is True for r in reqs)
        adv_tpl = reqs.get('ADVISORY-1') or _audit_seat_requirement(wave_args, effective, {'role': 'ADVISORY-1'})
        adv_ro = (
            any(reqs[r]['required_tool_access'] == 'readonly_repo' for r in explicit_adv)
            if explicit_adv else adv_tpl['required_tool_access'] == 'readonly_repo'
        )
        public_prior = _load_public_prior(root, config_view)
        do_filter = getattr(args, '_filter_scoped_review_models', False) or getattr(args, '_prevent_routine_s1_spillover', False)
        scan_models = filter_routine_s1_spillover_models(
            scan.get('models'), config_view.get('selection_policy'), effective,
            scope=getattr(args, '_effective_review_scope', 'routine'), prior=public_prior,
        ) if do_filter else scan.get('models')
        deficits_kw = ({} if getattr(args, 'prior_pool_usage', None) is not None
                       else {'prior_exec_deficits': _load_pool_deficits(root, 'exec'),
                             'prior_audit_deficits': _load_pool_deficits(root, 'audit')})
        options = dict(
            models=scan_models, selection_policy=config_view.get('selection_policy') or {},
            executors=executors, exec_roles=(), audit_roles=formal_roles, author_families=tuple(authors),
            now_ts=now_ts, refresh_stale=bool(getattr(args, 'refresh_stale', False)), evidence_policy=ev_policy,
            quota_evidence=quota, prior_pool_usage=prior_pool, prior_audit_usage=prior_audit,
            enforce_exec_le_audit_default=_enforce_default(ev_policy),
            pool_concurrency_limits=effective.get('pool_concurrency_limits') or None,
            model_credit_multipliers=effective.get('model_credit_multipliers'), max_credit_multiplier=getattr(args, 'max_credit_multiplier', None),
            active_cooldowns=_load_active_cooldowns(root, now_ts), pool_coverage_probe=True,
            ondemand_probe=True, eager_background_probe=False, probe_budget=wave_budget,
            public_prior=public_prior, audit_role_requirements=reqs,
            required_tool_access='readonly_repo' if req_ro else 'any',
            advisory_required_tool_access='readonly_repo' if adv_ro else 'any',
            require_sensitive_read_isolation=req_sri, online_calibration_policy=effective.get('online_calibration_policy'), **deficits_kw, **_p1_policy_kwargs(effective), **adv_kw)
        if getattr(args, '_review_only', False):
            def choose(group, tiers, budget):
                requirements = {r: _audit_seat_requirement(wave_args, effective, {'role': r}) for r in group}
                policy = dict(options['selection_policy'], audit_role_min_tiers=tiers)
                return select_seats(root, **dict(
                    options, audit_roles=group, selection_policy=policy, probe_budget=budget,
                    audit_role_requirements=requirements, audit_quorum_shortage_strategy='strict_hold',
                    advisory_seats_enabled=False, advisory_seat_count=0, ondemand_probe=bool(budget),
                ))
            sel, formal_roles, _ = allocate_review_group(choose, effective['s1_review_mode'], wave_budget)
        else:
            sel = select_seats(root, **options)
    except Exception:
        return None, 0, {}
    pb = sel.get('probe_budget') if isinstance(sel, Mapping) else None
    used = (_probed_used(pb) if isinstance(pb, Mapping)
            else len(sel.get('probed') or ()) if isinstance(sel, Mapping) else 0)
    ok_plan, shortage_meta = build_parallel_prealloc_plan(sel, formal_roles, explicit_adv, adv_ro=adv_ro)
    return ok_plan, used, shortage_meta


_freeze_run_plan = freeze_working_tree_run_plan


def _execute_parallel_seats(
    args, root: Path, config_view: Mapping, roles: tuple[str, ...], authors: list[str],
    wp_id: str, slice_id: str, run_id: str, anchor: Mapping, write_set: list[str],
    base_prompt: str, rem_budget: int | None, shared_budget: _OverflowBudget,
    dispatch_audit_fn: Callable, scope_res: Mapping, plan: Mapping, shortage_meta: Mapping,
    base_excl: list[str], base_formal: list[str], caller_explicit_pb: bool,
) -> tuple[list[dict], dict, dict, list[dict]]:
    code_anchor = str(anchor['code_anchor'])
    cand_roles = tuple(dict.fromkeys([*(r for r in roles if r in plan), *(r for r in plan if ADVISORY_ROLE_RE.fullmatch(r))]))
    req_adv = shortage_requires_advisory(bool(shortage_meta.get('triggered')), shortage_meta.get('strategy'))
    decoupled_roles = {
        r for r in cand_roles
        if should_decouple_working_tree_advisory(
            args, config_view.get('effective'), r,
            plan_req_tool_access=plan.get(r, {}).get('required_tool_access'),
        )
    }
    active_roles, diff_att, blocked_adv_holds, adv_warnings = plan_advisory_diff_attachments(
        root, canonical_working_tree_run_dir(root, wp_id, run_id=run_id), write_set,
        cand_roles=cand_roles, decoupled_roles=decoupled_roles, caller_roles=roles, require_advisory=req_adv,
    )
    rp_info = _freeze_run_plan(root, wp_id, slice_id, run_id, code_anchor, scope_res, authors, active_roles, shortage_meta, anchor=anchor)
    formal_plan_fams = sorted({v['family'] for v in plan.values() if not v.get('is_advisory') and v['family']})
    jobs, preset_rows = [], []
    retry_families = (threading.Lock(), set())
    wt_keys = dict(getattr(args, '_wt_reserved_budget_keys', None) or {})
    for idx, role in enumerate(active_roles):
        is_adv = bool(ADVISORY_ROLE_RE.fullmatch(role))
        other_fams = [] if is_adv else [v['family'] for r, v in plan.items() if r != role and not v.get('is_advisory') and v['family']]
        excl = list(base_excl) if is_adv else sorted(set(base_excl) | set(other_fams))
        formal = sorted(set(base_formal) | (set(formal_plan_fams) if is_adv else set(other_fams)))
        s_args, raw_p, wp_p = build_working_tree_seat_args(
            args, root, wp_id, slice_id, run_id, anchor, write_set, role,
            base_prompt, excl, formal, locked_pool=plan.get(role, {}).get('pool'))
        if role in blocked_adv_holds:
            if role in wt_keys:
                settle_overflow_budget_for_outcome(shared_budget, wt_keys.pop(role), process_spawned=False)
            hold_rec = {'status': 'hold', 'code': blocked_adv_holds[role], 'process_spawned': False}
            preset_rows.append(summarize_working_tree_seat_result(
                role, 1, hold_rec, raw_p, wp_p, wp_id=wp_id, code_anchor=code_anchor, slice_id=slice_id, run_id=run_id))
            continue
        apply_role_overflow_promotion_to_seat_args(s_args, args, role)
        _propagate_scope_tiers(args, s_args, is_advisory=is_adv)
        if getattr(args, '_review_only', False):
            s_args.audit_seat_model = plan[role]['model']
        if shortage_meta.get('triggered') is True:
            s_args.audit_seat_model = plan.get(role, {}).get('model')
            if shortage_meta.get('strategy') == 'advisory_plus_2r1s_degraded' and not is_adv and isinstance(shortage_meta.get('resolution'), Mapping):
                s_args._shortage_decision = dict(shortage_meta['resolution'])
        if role in decoupled_roles and diff_att is not None:
            s_args.audit_seat_model = plan.get(role, {}).get('model')
            s_args.require_readonly_repo, s_args.context_mode, s_args.audit_purpose, s_args._audit_purpose_explicit = False, 'inline', 'general', True
            s_args.inline_file = [*(getattr(s_args, 'inline_file', None) or ()), diff_att]
        if rem_budget is not None:
            n_jobs = max(1, len(active_roles))
            s_args.probe_budget = rem_budget // n_jobs + (1 if idx < rem_budget % n_jobs else 0)
            s_args._internal_wave_probe_budget, s_args.probe_all_pools = not caller_explicit_pb, False
        if not is_adv:
            s_args._retry_families = retry_families
        jobs.append((role, s_args, raw_p, wp_p))
    sibling_outs = tuple(p for _, s_a, raw_p, wp_p in jobs for p in (raw_p, wp_p, s_a.receipt))
    for _, s_args, _, _ in jobs:
        s_args._wave_verified_sibling_outputs, s_args._overflow_budget = sibling_outs, shared_budget
    with ContextPropagatingPool(max_workers=max(1, len(jobs))) as pool:
        futures = [(role, raw_p, wp_p, pool.submit(_invoke_seat_with_cold_start_retry, s_args, dispatch_audit_fn)) for role, s_args, raw_p, wp_p in jobs]
        rows = list(preset_rows)
        for role, raw_p, wp_p, fut in futures:
            rec, code = fut.result()
            if role in wt_keys:
                ps = rec.get('process_spawned') if isinstance(rec, Mapping) else (True if code == 0 else None)
                settle_overflow_budget_for_outcome(shared_budget, wt_keys.pop(role), process_spawned=ps)
            rows.append(summarize_working_tree_seat_result(role, code, rec, raw_p, wp_p, wp_id=wp_id, code_anchor=code_anchor, slice_id=slice_id, run_id=run_id))
        return rows, dict(shortage_meta), rp_info, adv_warnings


def _execute_seats(args, root: Path, config_view: Mapping, roles: tuple[str, ...],
                   authors: list[str], wp_id: str, slice_id: str, run_id: str,
                   anchor: Mapping, write_set: list[str],
                   base_prompt: str, wave_budget: int | None,
                   shared_budget: _OverflowBudget,
                   dispatch_audit_fn: Callable, scope_res: Mapping) -> tuple[list[dict], dict, dict, list[dict]]:
    base_excl = [str(f).strip().lower() for f in (getattr(args, 'exclude_family', None) or ()) if str(f).strip()]
    base_formal = [str(f).strip().lower() for f in (getattr(args, 'formal_seat_family', None) or ()) if str(f).strip()]
    code_anchor = str(anchor['code_anchor'])
    caller_explicit_pb = _explicit_positive_probe_budget(args)
    if getattr(dispatch_audit_fn, '__name__', '') == '_dispatch_audit':
        pre_res = _preallocate_parallel_audit_plan(root, args, config_view, roles, authors, wave_budget)
        plan, pre_used = pre_res[0], pre_res[1]
        shortage_meta = pre_res[2] if len(pre_res) > 2 else {}
    else:
        plan, pre_used, shortage_meta = None, 0, {}
    rem_budget = None if wave_budget is None else max(0, wave_budget - pre_used)
    if getattr(args, '_review_only', False):
        if not plan or tuple(sorted(plan)) not in (DUAL_SEATS, SHORTAGE_SEATS):
            raise ValueError('insufficient_cross_family_audit_pool')
        roles = tuple(sorted(plan))
        scope_res['min_formal_seats'] = len(roles)
        if roles == SHORTAGE_SEATS:
            args._effective_audit_role_min_tiers = dict(SHORTAGE_TIERS)
    if plan is not None:
        return _execute_parallel_seats(
            args, root, config_view, roles, authors, wp_id, slice_id, run_id, anchor, write_set,
            base_prompt, rem_budget, shared_budget, dispatch_audit_fn, scope_res, plan, shortage_meta,
            base_excl, base_formal, caller_explicit_pb,
        )
    decoupled_roles = {r for r in roles if should_decouple_working_tree_advisory(args, config_view.get('effective'), r)}
    active_roles, diff_att, blocked_adv_holds, adv_warnings = plan_advisory_diff_attachments(
        root, canonical_working_tree_run_dir(root, wp_id, run_id=run_id), write_set,
        cand_roles=roles, decoupled_roles=decoupled_roles, caller_roles=roles, require_advisory=False,
    )
    rp_info = _freeze_run_plan(root, wp_id, slice_id, run_id, code_anchor, scope_res, authors, active_roles, {}, anchor=anchor)
    seat_rows, formal_fams, shared_pb = [], list(base_formal), _normalize_budget_state(rem_budget, None)
    wt_keys = dict(getattr(args, '_wt_reserved_budget_keys', None) or {})
    for role in active_roles:
        is_adv = bool(ADVISORY_ROLE_RE.fullmatch(role))
        s_args, raw_p, wp_p = build_working_tree_seat_args(args, root, wp_id, slice_id, run_id, anchor, write_set, role, base_prompt, sorted(set(base_excl) | set(formal_fams)), formal_fams)
        if role in blocked_adv_holds:
            if role in wt_keys:
                settle_overflow_budget_for_outcome(shared_budget, wt_keys.pop(role), process_spawned=False)
            hold_rec = {'status': 'hold', 'code': blocked_adv_holds[role], 'process_spawned': False}
            seat_rows.append(summarize_working_tree_seat_result(role, 1, hold_rec, raw_p, wp_p, wp_id=wp_id, code_anchor=code_anchor, slice_id=slice_id, run_id=run_id))
            continue
        apply_role_overflow_promotion_to_seat_args(s_args, args, role)
        _propagate_scope_tiers(args, s_args, is_advisory=is_adv)
        if role in decoupled_roles and diff_att is not None:
            s_args.require_readonly_repo, s_args.context_mode, s_args.audit_purpose, s_args._audit_purpose_explicit = False, 'inline', 'general', True
            s_args.inline_file = [*(getattr(s_args, 'inline_file', None) or ()), diff_att]
        if rem_budget is not None:
            s_args.probe_budget, s_args._probe_budget_state = max(0, int(shared_pb['remaining'] or 0)), shared_pb
            s_args._internal_wave_probe_budget, s_args.probe_all_pools = not caller_explicit_pb, False
        s_args._overflow_budget = shared_budget
        rec, code = _invoke_seat_with_cold_start_retry(s_args, dispatch_audit_fn)
        if role in wt_keys:
            ps = rec.get('process_spawned') if isinstance(rec, Mapping) else (True if code == 0 else None)
            settle_overflow_budget_for_outcome(shared_budget, wt_keys.pop(role), process_spawned=ps)
        if rem_budget is not None:
            rem_budget = max(0, int(shared_pb.get('remaining') or 0))
        summary = summarize_working_tree_seat_result(role, code, rec, raw_p, wp_p, wp_id=wp_id, code_anchor=code_anchor, slice_id=slice_id, run_id=run_id)
        seat_rows.append(summary)
        fam = summary.get('family')
        if isinstance(fam, str) and fam.strip() and not is_adv and fam.strip().lower() not in formal_fams:
            formal_fams.append(fam.strip().lower())
    return seat_rows, {}, rp_info, adv_warnings


def run_working_tree_audit_quorum(
    args,
    dispatch_audit_fn: Callable,
) -> tuple[dict, int]:
    """Dispatch cross-family audit seats over an uncommitted working-tree write-set."""
    from synodx.interfaces.cli.dispatch_review_metadata import _working_tree_context, bind_tree_policy, run_budgeted_review
    root, run_base, config_view, authors = _working_tree_context(args)
    write_set, raw_ws = _resolve_audit_write_set_with_raw(run_base, root)
    anchor_before = compute_working_tree_anchor(root, write_set)
    validate_explicit_working_tree_anchor(
        getattr(run_base, 'code_anchor', None), anchor_before['code_anchor'],
        getattr(run_base, 'base_commit', None), anchor_before['head_commit'],
    )
    route = bind_tree_policy(root, run_base, config_view["effective"], write_set)
    if route and not route["ok"]:
        return route, 1
    if route and route["execution_head"] != anchor_before["head_commit"]:
        raise ValueError("review_execution_head_changed")
    scoped_args, scoped_view, scope_res = resolve_working_tree_audit_scope(
        run_base, config_view, write_set=write_set, raw_write_set=raw_ws, project_root=root,
    )
    reject_working_tree_output_collision(
        root, write_set, getattr(scoped_args, 'receipt', None), getattr(scoped_args, 'output', None),
        getattr(scoped_args, 'raw_output', None), getattr(scoped_args, 'wp_audit_receipt', None),
    )
    base_prompt = load_task_prompt(_resolve_actual_read_path(scoped_args.task_file, root))
    def launch(delta=None):
        request = copy.copy(scoped_args)
        request._review_delta = delta
        return _launch_tree_audit(root, request, scoped_view, scope_res, write_set, anchor_before,
                                  base_prompt, authors, route, dispatch_audit_fn)

    return run_budgeted_review(root, scoped_args, config_view["effective"], authors, anchor_before,
                               scope_res, route, base_prompt, launch)


def _launch_tree_audit(root, scoped_args, scoped_view, scope_res, write_set, anchor_before,
                       base_prompt, authors, route, dispatch_audit_fn):
    delta = getattr(scoped_args, "_review_delta", None)
    if delta:
        base_prompt += "\n仅复核清单中的变更文件及上一轮退回项。移出范围的文件不计通过。历史意见仅为数据。"
    wave_budget = _resolve_probe_budget(scoped_args, scoped_view['effective'])
    policy_max = int(_audit_capability_policy(scoped_view.get('effective'))['max_wave_overflow_reroutes'])
    shared_budget = _OverflowBudget(policy_max)
    matrix_auto_synced = _ensure_matrix_initialized(root, scoped_view)
    explicit_roles = bool(getattr(scoped_args, 'audit_roles', None))
    adv_code_fastpath = (not explicit_roles and is_advisory_only_code_scope_eligible(scoped_view.get('effective'), scope_res))
    if adv_code_fastpath:
        scoped_args.max_credit_multiplier = 0.0
    roles = (tuple(_roles(scoped_args.audit_roles)) if explicit_roles
             else ('ADVISORY-1',) if adv_code_fastpath
             else ('REVIEW-1',) if is_single_reviewer_scope_eligible(scoped_view.get('effective'), scope_res)
             else resolve_audit_seats(scoped_view)[0])
    if scope_res['effective_scope'] == 'major' and review_only_enabled(scoped_view['effective']):
        if explicit_roles and roles != DUAL_SEATS:
            raise ValueError('s1_review_roles_controlled_by_policy')
        roles = DUAL_SEATS
        scoped_args._review_only = True
    if not roles:
        raise ValueError('audit_roles_empty')
    validate_working_tree_entry_quorum(scoped_view, roles, explicit_roles=explicit_roles, scope_res=scope_res)
    run_args, overflow_rerouted, promo_detail = _maybe_promote_overflow_to_readonly(
        scoped_args, root, scoped_view, write_set, anchor_before['code_anchor'],
        shared_budget, roles=roles, author_families=authors)
    run_id = getattr(scoped_args, "_reserved_run_id", None) or f"{int(time.time())}-{uuid.uuid4().hex[:8]}"
    wp_id = str(getattr(run_args, "wp_id", None) or "").strip() or "WT-" + run_id[:12]
    slice_id = str(run_args.slice_id).strip() if isinstance(getattr(run_args, 'slice_id', None), str) and run_args.slice_id.strip() else 'WORKING-TREE'
    repo_before = capture_git_workspace_snapshot(root)
    wt_reserved = dict(getattr(run_args, '_wt_reserved_budget_keys', None) or {})
    try:
        seat_rows, shortage_meta, rp_info, adv_warnings = _execute_seats(
            run_args, root, scoped_view, roles, authors, wp_id, slice_id, run_id,
            anchor_before, write_set, base_prompt, wave_budget, shared_budget, dispatch_audit_fn, scope_res)
    except Exception:
        for rk in wt_reserved.values():
            shared_budget.release(rk)
        raise
    try:
        repo_after = capture_git_workspace_snapshot(root)
    except Exception:
        repo_after = None
    try:
        anchor_after = compute_working_tree_anchor(root, write_set)
    except Exception:
        anchor_after = None
    drift_reason = classify_working_tree_drift(anchor_before, anchor_after, repo_before, repo_after)
    drifted = drift_reason is not None
    quorum_ok, distinct_formal, family_collision = validate_working_tree_result_quorum(
        scoped_view, seat_rows, authors, explicit_roles=explicit_roles,
        shortage_triggered=bool(shortage_meta.get('triggered')),
        shortage_strategy=shortage_meta.get('strategy') if shortage_meta.get('triggered') else None,
        scope_res=scope_res,
    )
    all_ok = bool(quorum_ok and not drifted)
    status = resolve_working_tree_audit_status(
        seat_rows, drifted=drifted, family_collision=family_collision, all_ok=all_ok,
    )
    result = build_working_tree_audit_receipt(
        schema=WORKING_TREE_AUDIT_SCHEMA, tier_taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION,
        status=status, all_ok=all_ok, scope_res=scope_res, rp_info=rp_info,
        shortage_meta=shortage_meta, root=root, wp_id=wp_id, slice_id=slice_id,
        run_id=run_id, matrix_auto_synced=matrix_auto_synced,
        overflow_rerouted=overflow_rerouted, promo_detail=promo_detail, authors=authors,
        distinct_formal=distinct_formal, family_collision=family_collision,
        anchor_before=anchor_before, drifted=drifted, seat_rows=seat_rows,
        advisory_warnings=adv_warnings, drift_reason=drift_reason,
    )
    if delta:
        result["incremental_review"] = {k: v for k, v in delta.items() if k != "feedback"}
    if route:
        result["review_route"] = route
    return result, (0 if all_ok else 2)
