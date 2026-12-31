"""Layer 6: Multi-seat cross-family working-tree audit runner for self-hosting."""

from __future__ import annotations

import copy, importlib, time, uuid
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from synodx.interfaces.cli.dispatch_cmd_audit_preflight import _OverflowBudget, _audit_author_context, _audit_capability_policy
from synodx.interfaces.cli.dispatch_cmd_audit_seats import _atomic_write_file_bytes, _audit_seat_requirement
from synodx.interfaces.cli.dispatch_cmd_constants import _resolve_probe_budget, _roles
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
    DispatchProfileError, capture_git_workspace_snapshot, snapshots_content_differ)
from synodx.orchestration.dispatch.dispatch_prompt import dump_json_bytes, load_task_prompt
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.dispatch.seat_probe_simulation import _normalize_budget_state
_wta = importlib.import_module('synodx.orchestration.dispatch.working_tree_audit')
if not hasattr(_wta, 'validate_explicit_working_tree_anchor'):
    _wta = importlib.reload(_wta)
(build_parallel_prealloc_plan, build_working_tree_audit_receipt, build_working_tree_packaged_context,
 build_working_tree_seat_args, canonical_working_tree_run_dir, compute_working_tree_anchor,
 freeze_working_tree_run_plan, plan_advisory_diff_attachments, reject_working_tree_output_collision,
 resolve_working_tree_audit_status, summarize_working_tree_seat_result, validate_explicit_working_tree_anchor) = (
    getattr(_wta, k) for k in (
        'build_parallel_prealloc_plan', 'build_working_tree_audit_receipt', 'build_working_tree_packaged_context',
        'build_working_tree_seat_args', 'canonical_working_tree_run_dir', 'compute_working_tree_anchor',
        'freeze_working_tree_run_plan', 'plan_advisory_diff_attachments', 'reject_working_tree_output_collision',
        'resolve_working_tree_audit_status', 'summarize_working_tree_seat_result', 'validate_explicit_working_tree_anchor'))
from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.policy.plan_review.review_scope_cascade_rules import is_advisory_only_code_scope_eligible
from synodx.policy.plan_review.working_tree_quorum_rules import is_single_reviewer_scope_eligible, shortage_requires_advisory
from synodx.policy.quorum.dispatch_quorum import resolve_audit_seats
from synodx.runtime.evidence.capability_evidence_policy import resolve_evidence_policy, with_dispatch_evidence_defaults
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION

WORKING_TREE_AUDIT_SCHEMA = 'working-tree-audit-receipt/1'
_COLD_START_SELECTION_ERRORS = frozenset({
    'audit_seat_unavailable', 'no_eligible_audit_candidate', 'insufficient_cross_family_audit_pool',
    'audit_readonly_evidence_missing', 'audit_readonly_repo_evidence_missing',
})


_maybe_promote_overflow_to_readonly = maybe_promote_overflow_to_readonly


def _invoke_seat_with_cold_start_retry(seat_args, dispatch_audit_fn: Callable, *, max_probe_rounds: int = 3) -> tuple[dict, int]:
    last_err: Exception | None = None
    pb_state = getattr(seat_args, '_probe_budget_state', None)
    any_true, all_false = False, True
    for _round in range(max_probe_rounds):
        if isinstance(pb_state, dict) and pb_state.get('remaining') is not None:
            seat_args.probe_budget = max(0, int(pb_state['remaining']))
        before_cnt = len(pb_state.get('probed_keys') or ()) if isinstance(pb_state, dict) else 0
        try:
            rec, code = dispatch_audit_fn(seat_args)
            rec_ps = rec.get('process_spawned') if isinstance(rec, Mapping) else None
            if rec_ps is True or code == 0:
                any_true, all_false = True, False
            elif rec_ps is not False:
                all_false = False
            if isinstance(pb_state, dict) and pb_state.get('remaining') is not None and isinstance(rec, Mapping):
                after_cnt = len(pb_state.get('probed_keys') or ())
                if after_cnt == before_cnt:
                    used = _probed_used(((rec.get('scheduling_decision') or {}).get('probe_budget') or {}))
                    pb_state['remaining'] = max(0, int(pb_state['remaining']) - used)
            rec_out = dict(rec) if isinstance(rec, Mapping) else rec
            if isinstance(rec_out, dict):
                rec_out['process_spawned'] = True if any_true else (False if all_false else None)
            rec_target = getattr(seat_args, 'receipt', None)
            if rec_target is not None and isinstance(rec_out, Mapping):
                _atomic_write_file_bytes(Path(rec_target), dump_json_bytes(dict(rec_out)))
            return rec_out, code
        except (ValueError, DispatchProfileError) as err:
            last_err = err
            err_ps = getattr(err, '_process_spawned', None)
            if err_ps is True:
                any_true, all_false = True, False
            elif err_ps is not False:
                all_false = False
            err_s = str(err)
            if err_s in _COLD_START_SELECTION_ERRORS and isinstance(pb_state, dict) and pb_state.get('remaining') is not None:
                if len(pb_state.get('probed_keys') or ()) == before_cnt and int(pb_state['remaining']) > 0:
                    pb_state['remaining'] = max(0, int(pb_state['remaining']) - 1)
            if err_s not in _COLD_START_SELECTION_ERRORS and not (_round == 0 and err_s in ('audit_verdict_invalid', 'audit_verdict_missing')):
                break
    code_str = (getattr(last_err, 'code', None) or str(last_err)) if last_err is not None else 'audit_seat_failed'
    is_hold = code_str in _COLD_START_SELECTION_ERRORS or code_str in (
        'overflow_to_readonly_repo_blocked', 'overflow_unmediated_readonly_blocked',
    )
    agg_ps = True if any_true else (False if all_false else None)
    return {'status': 'hold' if is_hold else 'failed', 'code': code_str, 'process_spawned': agg_ps}, (1 if is_hold else 2)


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
        reqs = {
            r: (dict(promo_reqs[r]) if isinstance(promo_reqs.get(r), Mapping)
                else _audit_seat_requirement(wave_args, effective, {'role': r}))
            for r in (*formal_roles, *explicit_adv)
        }
        adv_kw = dict(_advisory_policy_kwargs(effective))
        if adv_kw.get('advisory_seats_enabled', True) is not False:
            for idx in range(1, max(1, int(adv_kw.get('advisory_seat_count') or 1)) + 1):
                adv_r = f'ADVISORY-{idx}'
                if adv_r not in reqs:
                    reqs[adv_r] = _audit_seat_requirement(wave_args, effective, {'role': adv_r})
        req_ro = any(reqs[r]['required_tool_access'] == 'readonly_repo' for r in formal_roles)
        req_sri = all(reqs[r].get('require_sensitive_read_isolation') is True for r in reqs)
        adv_tpl = reqs.get('ADVISORY-1') or _audit_seat_requirement(wave_args, effective, {'role': 'ADVISORY-1'})
        adv_ro = (
            any(reqs[r]['required_tool_access'] == 'readonly_repo' for r in explicit_adv)
            if explicit_adv else adv_tpl['required_tool_access'] == 'readonly_repo'
        )
        scan_models = (
            filter_routine_s1_spillover_models(scan.get('models'), config_view.get('selection_policy'), effective)
            if getattr(args, '_prevent_routine_s1_spillover', False) else scan.get('models')
        )
        sel = select_seats(
            root, models=scan_models, selection_policy=config_view.get('selection_policy') or {},
            executors=executors, exec_roles=(), audit_roles=formal_roles, author_families=tuple(authors),
            now_ts=now_ts, refresh_stale=bool(getattr(args, 'refresh_stale', False)), evidence_policy=ev_policy,
            quota_evidence=quota, prior_pool_usage=prior_pool, prior_audit_usage=prior_audit,
            enforce_exec_le_audit_default=_enforce_default(ev_policy),
            pool_concurrency_limits=effective.get('pool_concurrency_limits') or None,
            model_credit_multipliers=effective.get('model_credit_multipliers'),
            active_cooldowns=_load_active_cooldowns(root, now_ts), pool_coverage_probe=True,
            ondemand_probe=True, eager_background_probe=False, probe_budget=wave_budget,
            public_prior=_load_public_prior(root, config_view), audit_role_requirements=reqs,
            required_tool_access='readonly_repo' if req_ro else 'any',
            advisory_required_tool_access='readonly_repo' if adv_ro else 'any',
            require_sensitive_read_isolation=req_sri, **adv_kw,
        )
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
        jobs.append((role, s_args, raw_p, wp_p))
    sibling_outs = tuple(p for _, s_a, raw_p, wp_p in jobs for p in (raw_p, wp_p, s_a.receipt))
    for _, s_args, _, _ in jobs:
        s_args._wave_verified_sibling_outputs, s_args._overflow_budget = sibling_outs, shared_budget
    with ThreadPoolExecutor(max_workers=max(1, len(jobs))) as pool:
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
    if (getattr(args, 'plan_draft', False)
            or getattr(args, 'audit_exec_seat', None) is not None
            or getattr(args, 'advisory_bridge_raw', None) is not None
            or getattr(args, 'ephemeral_worktree', False)):
        raise ValueError('conflicting_working_tree_audit_flags')
    run_base = copy.copy(args)
    if (not getattr(run_base, '_audit_purpose_explicit', False)
            and getattr(run_base, 'audit_purpose', 'general') in (None, 'general')):
        run_base.audit_purpose = 'diff_review'
    root = _dispatch_root(run_base)
    config_view = _config_view_for_args(root, run_base)
    authors = sorted(_audit_author_context(run_base)['effective_tainted'])
    if not authors:
        raise ValueError('audit_author_family_required')
    write_set, raw_ws = _resolve_audit_write_set_with_raw(run_base, root)
    anchor_before = compute_working_tree_anchor(root, write_set)
    validate_explicit_working_tree_anchor(
        getattr(run_base, 'code_anchor', None), anchor_before['code_anchor'],
        getattr(run_base, 'base_commit', None), anchor_before['head_commit'],
    )
    scoped_args, scoped_view, scope_res = resolve_working_tree_audit_scope(
        run_base, config_view, write_set=write_set, raw_write_set=raw_ws, project_root=root,
    )
    reject_working_tree_output_collision(
        root, write_set, getattr(scoped_args, 'receipt', None), getattr(scoped_args, 'output', None),
        getattr(scoped_args, 'raw_output', None), getattr(scoped_args, 'wp_audit_receipt', None),
    )
    base_prompt = load_task_prompt(_resolve_actual_read_path(scoped_args.task_file, root))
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
    if not roles:
        raise ValueError('audit_roles_empty')
    validate_working_tree_entry_quorum(scoped_view, roles, explicit_roles=explicit_roles, scope_res=scope_res)
    run_args, overflow_rerouted, promo_detail = _maybe_promote_overflow_to_readonly(
        scoped_args, root, scoped_view, write_set, anchor_before['code_anchor'],
        shared_budget, roles=roles, author_families=authors)
    wp_id = str(run_args.wp_id).strip() if isinstance(getattr(run_args, 'wp_id', None), str) and run_args.wp_id.strip() else f"WT-{int(time.time())}"
    slice_id = str(run_args.slice_id).strip() if isinstance(getattr(run_args, 'slice_id', None), str) and run_args.slice_id.strip() else 'WORKING-TREE'
    run_id, repo_before = f"{int(time.time())}-{uuid.uuid4().hex[:8]}", capture_git_workspace_snapshot(root)
    wt_reserved = dict(getattr(run_args, '_wt_reserved_budget_keys', None) or {})
    try:
        seat_rows, shortage_meta, rp_info, adv_warnings = _execute_seats(
            run_args, root, scoped_view, roles, authors, wp_id, slice_id, run_id,
            anchor_before, write_set, base_prompt, wave_budget, shared_budget, dispatch_audit_fn, scope_res)
    except Exception:
        for rk in wt_reserved.values():
            shared_budget.release(rk)
        raise
    anchor_after = compute_working_tree_anchor(root, write_set)
    drifted = anchor_after['working_tree_sha256'] != anchor_before['working_tree_sha256'] or snapshots_content_differ(repo_before, capture_git_workspace_snapshot(root))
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
    return build_working_tree_audit_receipt(
        schema=WORKING_TREE_AUDIT_SCHEMA, tier_taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION,
        status=status, all_ok=all_ok, scope_res=scope_res, rp_info=rp_info,
        shortage_meta=shortage_meta, root=root, wp_id=wp_id, slice_id=slice_id,
        run_id=run_id, matrix_auto_synced=matrix_auto_synced,
        overflow_rerouted=overflow_rerouted, promo_detail=promo_detail, authors=authors,
        distinct_formal=distinct_formal, family_collision=family_collision,
        anchor_before=anchor_before, drifted=drifted, seat_rows=seat_rows,
        advisory_warnings=adv_warnings,
    ), (0 if all_ok else 2)
