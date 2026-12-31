"""Layer 6: Multi-seat cross-family working-tree audit runner for self-hosting."""

from __future__ import annotations

import copy, importlib, time, uuid
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from synodx.interfaces.cli.cli_dispatch_parser import _parse_cli_write_set
from synodx.interfaces.cli.dispatch_cmd_audit_preflight import _OverflowBudget, _audit_author_context, _audit_capability_policy
from synodx.interfaces.cli.dispatch_cmd_audit_seats import _atomic_write_file_bytes, _audit_seat_requirement
from synodx.interfaces.cli.dispatch_cmd_constants import (
    _extract_packaged_write_set, _normalized_cli_families, _resolve_probe_budget, _roles,
)
from synodx.interfaces.cli.dispatch_cmd_holds import _load_public_prior
from synodx.interfaces.cli.dispatch_cmd_local_targets import _resolve_actual_read_path
from synodx.interfaces.cli.dispatch_cmd_package_select import _advisory_policy_kwargs, _explicit_positive_probe_budget
from synodx.interfaces.cli.dispatch_cmd_plan_draft import _config_view_for_args, _dispatch_root
from synodx.interfaces.cli.dispatch_cmd_receipt_quota import (
    _enforce_default, _load_active_cooldowns, _load_executors, _prior_pool_usage,
    _resolve_quota, _scan_project, _use_global_executor_fallbacks, _use_global_probe_fallbacks,
)
from synodx.interfaces.cli.dispatch_working_tree_scope import (
    _ensure_matrix_initialized,
    _probed_used,
    _propagate_scope_tiers,
    _resolve_audit_write_set,
    _resolve_audit_write_set_with_raw,
    resolve_working_tree_audit_scope,
    validate_working_tree_entry_quorum,
    validate_working_tree_result_quorum,
)
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    DispatchProfileError, capture_git_workspace_snapshot, snapshots_content_differ,
)
from synodx.orchestration.dispatch.dispatch_prompt import dump_json_bytes, load_task_prompt
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.dispatch.seat_probe_simulation import _normalize_budget_state
_wta = importlib.import_module('synodx.orchestration.dispatch.working_tree_audit')
if not hasattr(_wta, 'validate_explicit_working_tree_anchor'):
    _wta = importlib.reload(_wta)
(build_working_tree_packaged_context, build_working_tree_seat_args, canonical_working_tree_run_dir,
 compute_working_tree_anchor, reject_working_tree_output_collision, summarize_working_tree_seat_result,
 validate_explicit_working_tree_anchor, write_working_tree_diff_attachment, write_working_tree_run_plan) = (
    getattr(_wta, k) for k in (
        'build_working_tree_packaged_context', 'build_working_tree_seat_args', 'canonical_working_tree_run_dir',
        'compute_working_tree_anchor', 'reject_working_tree_output_collision', 'summarize_working_tree_seat_result',
        'validate_explicit_working_tree_anchor', 'write_working_tree_diff_attachment', 'write_working_tree_run_plan'))
from synodx.orchestration.projects.project_capability_matrix import sync_project_capability_matrix
from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.policy.plan_review.working_tree_quorum_rules import (
    is_single_reviewer_scope_eligible,
    working_tree_logical_audit_id,
    working_tree_wave_id,
)
from synodx.policy.quorum.dispatch_quorum import resolve_audit_seats
from synodx.runtime.evidence.capability_evidence_policy import (
    resolve_evidence_policy, with_dispatch_evidence_defaults,
)
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixError, load_project_capability_matrix, resolve_project_matrix_path,
)

WORKING_TREE_AUDIT_SCHEMA = 'working-tree-audit-receipt/1'
_COLD_START_SELECTION_ERRORS = frozenset({
    'audit_seat_unavailable', 'no_eligible_audit_candidate', 'insufficient_cross_family_audit_pool',
    'audit_readonly_evidence_missing', 'audit_readonly_repo_evidence_missing',
})


def _maybe_promote_overflow_to_readonly(args, root: Path, config_view: Mapping,
                                        write_set: list[str], code_anchor: str,
                                        overflow_budget: _OverflowBudget) -> tuple[object, bool]:
    if (getattr(args, 'context_mode', None) not in (None, 'auto')
            or getattr(args, 'require_readonly_repo', False)):
        return args, False
    policy = _audit_capability_policy(config_view.get('effective'))
    pkg = build_working_tree_packaged_context(
        root, write_set=write_set, code_anchor=code_anchor,
        max_bytes=int(policy['packaged_context_max_bytes']),
        max_files=int(policy['packaged_context_max_files']))
    if (pkg.get('ok') or not (pkg.get('overflow') or pkg.get('unsupported_object'))
            or not overflow_budget.try_consume()):
        return args, False
    promoted = copy.copy(args)
    promoted.context_mode = 'readonly_repo'
    promoted.require_readonly_repo = True
    promoted._auto_overflow_promoted_ro = True
    return promoted, True


def _invoke_seat_with_cold_start_retry(
    seat_args,
    dispatch_audit_fn: Callable,
    *,
    max_probe_rounds: int = 3,
) -> tuple[dict, int]:
    last_err: Exception | None = None
    pb_state = getattr(seat_args, '_probe_budget_state', None)
    for _round in range(max_probe_rounds):
        if isinstance(pb_state, dict) and pb_state.get('remaining') is not None:
            seat_args.probe_budget = max(0, int(pb_state['remaining']))
        before_cnt = len(pb_state.get('probed_keys') or ()) if isinstance(pb_state, dict) else 0
        try:
            rec, code = dispatch_audit_fn(seat_args)
            if isinstance(pb_state, dict) and pb_state.get('remaining') is not None and isinstance(rec, Mapping):
                after_cnt = len(pb_state.get('probed_keys') or ())
                if after_cnt == before_cnt:
                    used = _probed_used(((rec.get('scheduling_decision') or {}).get('probe_budget') or {}))
                    pb_state['remaining'] = max(0, int(pb_state['remaining']) - used)
            rec_target = getattr(seat_args, 'receipt', None)
            if rec_target is not None and isinstance(rec, Mapping):
                _atomic_write_file_bytes(Path(rec_target), dump_json_bytes(dict(rec)))
            return rec, code
        except (ValueError, DispatchProfileError) as err:
            last_err = err
            err_s = str(err)
            if err_s in _COLD_START_SELECTION_ERRORS and isinstance(pb_state, dict) and pb_state.get('remaining') is not None:
                if len(pb_state.get('probed_keys') or ()) == before_cnt and int(pb_state['remaining']) > 0:
                    pb_state['remaining'] = max(0, int(pb_state['remaining']) - 1)
            if err_s not in _COLD_START_SELECTION_ERRORS and not (_round == 0 and err_s in ('audit_verdict_invalid', 'audit_verdict_missing')):
                break
    code_str = str(last_err) if last_err is not None else 'audit_seat_failed'
    is_hold = code_str in _COLD_START_SELECTION_ERRORS
    return {'status': 'hold' if is_hold else 'failed', 'code': code_str}, (1 if is_hold else 2)


def _preallocate_parallel_audit_plan(
    root: Path, args, config_view: Mapping, roles: tuple[str, ...],
    authors: list[str], wave_budget: int | None,
) -> tuple[dict[str, dict] | None, int, dict]:
    formal_roles = tuple(r for r in roles if not ADVISORY_ROLE_RE.fullmatch(r))
    explicit_adv = tuple(r for r in roles if ADVISORY_ROLE_RE.fullmatch(r))
    if not formal_roles:
        return None, 0, {}
    caller_ro = bool((getattr(args, 'require_readonly_repo', False)
                      or getattr(args, 'require_sensitive_read_isolation', False)
                      or getattr(args, 'context_mode', None) == 'readonly_repo')
                     and not getattr(args, '_auto_overflow_promoted_ro', False))
    try:
        effective = config_view['effective']
        now_ts = int(time.time())
        scan = _scan_project(root, effective, _use_global_probe_fallbacks(root))
        executors = _load_executors(args, root, _use_global_executor_fallbacks(root))
        ev_policy, _ = with_dispatch_evidence_defaults(resolve_evidence_policy(effective))
        prior_pool, prior_audit, _ = _prior_pool_usage(args, root)
        quota = _resolve_quota(args, root)[0]
        reqs = {r: _audit_seat_requirement(args, effective, {'role': r}) for r in formal_roles}
        req_ro = any(req['required_tool_access'] == 'readonly_repo' for req in reqs.values())
        sel = select_seats(
            root, models=scan.get('models'),
            selection_policy=config_view.get('selection_policy') or {},
            executors=executors, exec_roles=(), audit_roles=formal_roles,
            author_families=tuple(authors), now_ts=now_ts,
            refresh_stale=bool(getattr(args, 'refresh_stale', False)),
            evidence_policy=ev_policy, quota_evidence=quota,
            prior_pool_usage=prior_pool, prior_audit_usage=prior_audit,
            enforce_exec_le_audit_default=_enforce_default(ev_policy),
            pool_concurrency_limits=effective.get('pool_concurrency_limits') or None,
            model_credit_multipliers=effective.get('model_credit_multipliers'),
            active_cooldowns=_load_active_cooldowns(root, now_ts),
            pool_coverage_probe=True, ondemand_probe=True,
            eager_background_probe=False, probe_budget=wave_budget,
            public_prior=_load_public_prior(root, config_view),
            audit_role_requirements=reqs,
            required_tool_access='readonly_repo' if req_ro else 'any',
            advisory_required_tool_access='readonly_repo' if caller_ro else 'any',
            **_advisory_policy_kwargs(effective),
        )
    except Exception:
        return None, 0, {}
    pb = sel.get('probe_budget') if isinstance(sel, Mapping) else None
    used = (_probed_used(pb) if isinstance(pb, Mapping)
            else len(sel.get('probed') or ()) if isinstance(sel, Mapping) else 0)
    if not isinstance(sel, Mapping) or sel.get('ok') is not True:
        return None, used, {}
    plan = {
        str(s['role']): {
            'pool': str(s['pool']), 'model': str(s.get('model') or s['model_id']),
            'family': str(s.get('family') or '').strip().lower(), 'is_advisory': False,
        }
        for s in (sel.get('audit_seats') or ())
        if isinstance(s, Mapping) and s.get('role') in formal_roles
    }
    fams = [v['family'] for v in plan.values() if v['family']]
    qsr = sel.get('quorum_shortage_resolution') if isinstance(sel, Mapping) else None
    shortage_triggered = isinstance(qsr, Mapping) and qsr.get('triggered') is True
    adv_rows = [s for s in (sel.get('advisory_seats') or ())
                if isinstance(s, Mapping) and s.get('role')]
    req_adv = (shortage_triggered
               and qsr.get('strategy') in ('advisory_plus_1r1s', 'advisory_plus_2r1s_degraded'))
    shortage_ok = shortage_triggered and len(plan) >= 2 and (not req_adv or bool(adv_rows))
    if adv_rows:
        qsr_reqs = (qsr.get('audit_role_requirements') if isinstance(qsr, Mapping) else None) or {}
        for s in adv_rows:
            r_name = str(s['role'])
            r_ta = 'readonly_repo' if caller_ro else (qsr_reqs.get(r_name) or {}).get('required_tool_access', 'any')
            plan[r_name] = {
                'pool': str(s['pool']), 'model': str(s.get('model') or s['model_id']),
                'family': str(s.get('family') or '').strip().lower(),
                'is_advisory': True, 'required_tool_access': r_ta,
            }
    ok_plan = (plan if len(fams) == len(set(fams))
               and all(r in plan for r in explicit_adv)
               and (len([v for v in plan.values() if not v.get('is_advisory')]) == len(formal_roles)
                    or shortage_ok) else None)
    shortage_meta = (
        {'triggered': True, 'strategy': qsr.get('strategy'), 'resolution': dict(qsr)}
        if shortage_ok and isinstance(qsr, Mapping) else {}
    )
    return ok_plan, used, shortage_meta


def _freeze_run_plan(root: Path, wp_id: str, slice_id: str, run_id: str, code_anchor: str,
                     scope_res: Mapping, authors: list[str], active_roles: tuple[str, ...],
                     shortage_meta: Mapping) -> dict:
    formal_roles = [r for r in active_roles if not ADVISORY_ROLE_RE.fullmatch(r)]
    payload = {
        'schema': 'working-tree-audit-run-plan/1', 'wp_id': wp_id, 'slice_id': slice_id, 'run_id': run_id,
        'wave_id': working_tree_wave_id(run_id), 'code_anchor': code_anchor,
        'review_scope': scope_res['effective_scope'], 'author_families': list(authors),
        'required_formal_roles': formal_roles, 'dispatched_roles': list(active_roles),
        'logical_audit_ids': {r: working_tree_logical_audit_id(run_id, r) for r in active_roles},
        'shortage_triggered': bool(shortage_meta.get('triggered')),
        'shortage_strategy': shortage_meta.get('strategy') if shortage_meta.get('triggered') else None,
    }
    rp_path, rp_sha = write_working_tree_run_plan(root, canonical_working_tree_run_dir(root, wp_id, run_id=run_id), payload)
    return {'run_plan_path': str(rp_path), 'run_plan_sha256': rp_sha, 'required_formal_roles': formal_roles}


def _execute_seats(args, root: Path, config_view: Mapping, roles: tuple[str, ...],
                   authors: list[str], wp_id: str, slice_id: str, run_id: str,
                   anchor: Mapping, write_set: list[str],
                   base_prompt: str, wave_budget: int | None,
                   shared_budget: _OverflowBudget,
                   dispatch_audit_fn: Callable, scope_res: Mapping) -> tuple[list[dict], dict, dict]:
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
        active_roles = tuple(dict.fromkeys([*(r for r in roles if r in plan), *(r for r in plan if ADVISORY_ROLE_RE.fullmatch(r))]))
        rp_info = _freeze_run_plan(root, wp_id, slice_id, run_id, code_anchor, scope_res, authors, active_roles, shortage_meta)
        formal_plan_fams = sorted({v['family'] for v in plan.values() if not v.get('is_advisory') and v['family']})
        jobs = []
        for idx, role in enumerate(active_roles):
            is_adv = bool(ADVISORY_ROLE_RE.fullmatch(role))
            other_fams = [] if is_adv else [v['family'] for r, v in plan.items() if r != role and not v.get('is_advisory') and v['family']]
            excl = list(base_excl) if is_adv else sorted(set(base_excl) | set(other_fams))
            formal = sorted(set(base_formal) | (set(formal_plan_fams) if is_adv else set(other_fams)))
            s_args, raw_p, wp_p = build_working_tree_seat_args(
                args, root, wp_id, slice_id, run_id, anchor, write_set, role,
                base_prompt, excl, formal, locked_pool=plan.get(role, {}).get('pool'))
            _propagate_scope_tiers(args, s_args, is_advisory=is_adv)
            if shortage_meta.get('triggered') is True:
                s_args.audit_seat_model = plan.get(role, {}).get('model')
                if shortage_meta.get('strategy') == 'advisory_plus_2r1s_degraded' and not is_adv and isinstance(shortage_meta.get('resolution'), Mapping):
                    s_args._shortage_decision = dict(shortage_meta['resolution'])
            if is_adv and bool(getattr(args, '_auto_overflow_promoted_ro', False)) and plan.get(role, {}).get('required_tool_access') != 'readonly_repo':
                s_args.audit_seat_model = plan.get(role, {}).get('model')
                s_args.require_readonly_repo, s_args.context_mode, s_args.audit_purpose, s_args._audit_purpose_explicit = False, None, 'general', True
                diff_att = write_working_tree_diff_attachment(root, raw_p.parent, write_set)
                if diff_att is not None:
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
            return [summarize_working_tree_seat_result(role, code, rec, raw_p, wp_p, wp_id=wp_id, code_anchor=code_anchor, slice_id=slice_id, run_id=run_id) for role, raw_p, wp_p, fut in futures for rec, code in (fut.result(),)], shortage_meta, rp_info
    rp_info = _freeze_run_plan(root, wp_id, slice_id, run_id, code_anchor, scope_res, authors, roles, {})
    seat_rows, formal_fams, shared_pb = [], list(base_formal), _normalize_budget_state(rem_budget, None)
    for role in roles:
        is_adv = bool(ADVISORY_ROLE_RE.fullmatch(role))
        s_args, raw_p, wp_p = build_working_tree_seat_args(args, root, wp_id, slice_id, run_id, anchor, write_set, role, base_prompt, sorted(set(base_excl) | set(formal_fams)), formal_fams)
        _propagate_scope_tiers(args, s_args, is_advisory=is_adv)
        if rem_budget is not None:
            s_args.probe_budget, s_args._probe_budget_state = max(0, int(shared_pb['remaining'] or 0)), shared_pb
            s_args._internal_wave_probe_budget, s_args.probe_all_pools = not caller_explicit_pb, False
        s_args._overflow_budget = shared_budget
        rec, code = _invoke_seat_with_cold_start_retry(s_args, dispatch_audit_fn)
        if rem_budget is not None:
            rem_budget = max(0, int(shared_pb.get('remaining') or 0))
        summary = summarize_working_tree_seat_result(role, code, rec, raw_p, wp_p, wp_id=wp_id, code_anchor=code_anchor, slice_id=slice_id, run_id=run_id)
        seat_rows.append(summary)
        fam = summary.get('family')
        if isinstance(fam, str) and fam.strip() and not is_adv and fam.strip().lower() not in formal_fams:
            formal_fams.append(fam.strip().lower())
    return seat_rows, {}, rp_info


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
    anchor_before = compute_working_tree_anchor(root, write_set)
    validate_explicit_working_tree_anchor(
        getattr(scoped_args, 'code_anchor', None), anchor_before['code_anchor'],
        getattr(scoped_args, 'base_commit', None), anchor_before['head_commit'],
    )
    run_args, overflow_rerouted = _maybe_promote_overflow_to_readonly(
        scoped_args, root, scoped_view, write_set, anchor_before['code_anchor'], shared_budget)
    matrix_auto_synced = _ensure_matrix_initialized(root, scoped_view)
    explicit_roles = bool(getattr(run_args, 'audit_roles', None))
    roles = (tuple(_roles(run_args.audit_roles)) if explicit_roles
             else ('REVIEW-1',) if is_single_reviewer_scope_eligible(scoped_view.get('effective'), scope_res)
             else resolve_audit_seats(scoped_view)[0])
    if not roles:
        raise ValueError('audit_roles_empty')
    validate_working_tree_entry_quorum(scoped_view, roles, explicit_roles=explicit_roles, scope_res=scope_res)
    wp_id = str(run_args.wp_id).strip() if isinstance(getattr(run_args, 'wp_id', None), str) and run_args.wp_id.strip() else f"WT-{int(time.time())}"
    slice_id = str(run_args.slice_id).strip() if isinstance(getattr(run_args, 'slice_id', None), str) and run_args.slice_id.strip() else 'WORKING-TREE'
    run_id, repo_before = f"{int(time.time())}-{uuid.uuid4().hex[:8]}", capture_git_workspace_snapshot(root)
    seat_rows, shortage_meta, rp_info = _execute_seats(
        run_args, root, scoped_view, roles, authors, wp_id, slice_id, run_id,
        anchor_before, write_set, base_prompt, wave_budget, shared_budget, dispatch_audit_fn, scope_res)
    anchor_after = compute_working_tree_anchor(root, write_set)
    drifted = anchor_after['working_tree_sha256'] != anchor_before['working_tree_sha256'] or snapshots_content_differ(repo_before, capture_git_workspace_snapshot(root))
    quorum_ok, distinct_formal, family_collision = validate_working_tree_result_quorum(
        scoped_view, seat_rows, authors, explicit_roles=explicit_roles,
        shortage_triggered=bool(shortage_meta.get('triggered')),
        shortage_strategy=shortage_meta.get('strategy') if shortage_meta.get('triggered') else None,
        scope_res=scope_res,
    )
    all_ok = bool(quorum_ok and not drifted)
    status = ('working_tree_drifted' if drifted
              else 'quorum_family_collision' if family_collision
              else 'passed' if all_ok
              else 'changes_requested' if any(row.get('verdict') for row in seat_rows)
              else 'failed')
    return {
        'schema': WORKING_TREE_AUDIT_SCHEMA,
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        'status': status,
        'all_passed': all_ok,
        'review_scope': scope_res['effective_scope'],
        'requested_review_scope': scope_res['requested_scope'],
        'review_depth': scope_res['review_depth'],
        'min_formal_seats': int(scope_res['min_formal_seats']),
        'escalated_from_routine': bool(scope_res['escalated_from_routine']),
        'escalated_to_major': bool(scope_res['escalated_to_major']),
        'escalation_reason': scope_res['escalation_reason'],
        'effective_audit_role_min_tiers': dict(scope_res['effective_audit_role_min_tiers']),
        'required_formal_roles': rp_info['required_formal_roles'],
        'shortage_triggered': bool(shortage_meta.get('triggered')),
        'shortage_strategy': shortage_meta.get('strategy') if shortage_meta.get('triggered') else None,
        'run_plan_path': rp_info['run_plan_path'],
        'run_plan_sha256': rp_info['run_plan_sha256'],
        'project_root': str(root),
        'wp_id': wp_id, 'slice_id': slice_id, 'run_id': run_id,
        'matrix_auto_synced': matrix_auto_synced,
        'overflow_rerouted_to_readonly_repo': overflow_rerouted,
        'author_families': authors,
        'distinct_formal_families': distinct_formal,
        'family_collision': family_collision,
        'working_tree_anchor': anchor_before,
        'working_tree_drifted': drifted,
        'seats': seat_rows,
    }, (0 if all_ok else 2)
