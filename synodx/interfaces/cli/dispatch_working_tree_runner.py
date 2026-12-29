"""Layer 6: Multi-seat cross-family working-tree audit runner for self-hosting."""

from __future__ import annotations

import copy, importlib, time, uuid
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from synodx.interfaces.cli.cli_dispatch_parser import _parse_cli_write_set
from synodx.interfaces.cli.dispatch_cmd_audit_preflight import _OverflowBudget, _audit_capability_policy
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
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    DispatchProfileError, capture_git_workspace_snapshot, snapshots_content_differ,
)
from synodx.orchestration.dispatch.dispatch_prompt import dump_json_bytes, load_task_prompt
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.dispatch.seat_probe_simulation import _normalize_budget_state
_wta = importlib.import_module('synodx.orchestration.dispatch.working_tree_audit')
if not hasattr(_wta, 'validate_explicit_working_tree_anchor'):
    _wta = importlib.reload(_wta)
(build_working_tree_packaged_context, build_working_tree_seat_args, compute_working_tree_anchor,
 reject_working_tree_output_collision, summarize_working_tree_seat_result,
 validate_explicit_working_tree_anchor, write_working_tree_diff_attachment) = (
    getattr(_wta, k) for k in (
        'build_working_tree_packaged_context', 'build_working_tree_seat_args', 'compute_working_tree_anchor',
        'reject_working_tree_output_collision', 'summarize_working_tree_seat_result',
        'validate_explicit_working_tree_anchor', 'write_working_tree_diff_attachment'))
from synodx.orchestration.projects.project_capability_matrix import sync_project_capability_matrix
from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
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


def _resolve_audit_write_set(args, root: Path) -> list[str]:
    cli_ws = _parse_cli_write_set(args)
    if cli_ws:
        return cli_ws
    actual_task = _resolve_actual_read_path(args.task_file, root)
    prompt = load_task_prompt(actual_task)
    extracted = _extract_packaged_write_set(prompt)
    if not extracted:
        raise ValueError('working_tree_write_set_required')
    return extracted


def _ensure_matrix_initialized(root: Path, config_view: Mapping) -> bool:
    matrix_path = resolve_project_matrix_path(root)
    doc = load_project_capability_matrix(root) if matrix_path.is_file() else None
    if isinstance(doc, Mapping) and (doc.get('models') or {}):
        return False
    try:
        sync_project_capability_matrix(
            root, effective_config=dict(config_view), allow_live_probe=False,
            use_global_fallbacks=True)
        return True
    except (ProjectCapabilityMatrixError, OSError, ValueError):
        return False


def _probed_used(pb) -> int:
    if not isinstance(pb, Mapping):
        return 0
    raw = pb.get('probed_count', pb.get('used', 0))
    return int(raw or 0) if isinstance(raw, int) and not isinstance(raw, bool) else 0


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
) -> tuple[dict[str, dict] | None, int]:
    formal_roles = tuple(r for r in roles if not ADVISORY_ROLE_RE.fullmatch(r))
    explicit_adv = tuple(r for r in roles if ADVISORY_ROLE_RE.fullmatch(r))
    if len(formal_roles) < 2:
        return None, 0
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
        return None, 0
    pb = sel.get('probe_budget') if isinstance(sel, Mapping) else None
    used = (_probed_used(pb) if isinstance(pb, Mapping)
            else len(sel.get('probed') or ()) if isinstance(sel, Mapping) else 0)
    if not isinstance(sel, Mapping) or sel.get('ok') is not True:
        return None, used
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
    return ok_plan, used


def _execute_seats(args, root: Path, config_view: Mapping, roles: tuple[str, ...],
                   authors: list[str], wp_id: str, slice_id: str, run_id: str,
                   anchor: Mapping, write_set: list[str],
                   base_prompt: str, wave_budget: int | None,
                   shared_budget: _OverflowBudget,
                   dispatch_audit_fn: Callable) -> list[dict]:
    base_excl = [str(f).strip().lower() for f in (getattr(args, 'exclude_family', None) or ()) if str(f).strip()]
    base_formal = [str(f).strip().lower() for f in (getattr(args, 'formal_seat_family', None) or ()) if str(f).strip()]
    code_anchor = str(anchor['code_anchor'])
    caller_explicit_pb = _explicit_positive_probe_budget(args)
    is_real_fn = getattr(dispatch_audit_fn, '__name__', '') == '_dispatch_audit'
    plan, pre_used = (_preallocate_parallel_audit_plan(root, args, config_view, roles, authors, wave_budget)
                      if is_real_fn else (None, 0))
    rem_budget = None if wave_budget is None else max(0, wave_budget - pre_used)
    if plan is not None:
        active_roles = tuple(dict.fromkeys([
            *(r for r in roles if r in plan),
            *(r for r in plan if ADVISORY_ROLE_RE.fullmatch(r)),
        ]))
        formal_plan_fams = sorted({v['family'] for v in plan.values() if not v.get('is_advisory') and v['family']})
        jobs = []
        for idx, role in enumerate(active_roles):
            is_adv = bool(ADVISORY_ROLE_RE.fullmatch(role))
            other_fams = ([] if is_adv else [
                v['family'] for r, v in plan.items() if r != role and not v.get('is_advisory') and v['family']
            ])
            excl = list(base_excl) if is_adv else sorted(set(base_excl) | set(other_fams))
            formal = sorted(set(base_formal) | (set(formal_plan_fams) if is_adv else set(other_fams)))
            s_args, raw_p, wp_p = build_working_tree_seat_args(
                args, root, wp_id, slice_id, run_id, anchor, write_set, role,
                base_prompt, excl, formal, locked_pool=plan.get(role, {}).get('pool'))
            if (is_adv and bool(getattr(args, '_auto_overflow_promoted_ro', False))
                    and plan.get(role, {}).get('required_tool_access') != 'readonly_repo'):
                s_args.audit_seat_model = plan.get(role, {}).get('model')
                s_args.require_readonly_repo = False
                s_args.context_mode = None
                s_args.audit_purpose = 'general'
                s_args._audit_purpose_explicit = True
                diff_att = write_working_tree_diff_attachment(root, raw_p.parent, write_set)
                if diff_att is not None:
                    s_args.inline_file = [*(getattr(s_args, 'inline_file', None) or ()), diff_att]
            if rem_budget is not None:
                n_jobs = max(1, len(active_roles))
                s_args.probe_budget = rem_budget // n_jobs + (1 if idx < rem_budget % n_jobs else 0)
                s_args._internal_wave_probe_budget = not caller_explicit_pb
                s_args.probe_all_pools = False
            jobs.append((role, s_args, raw_p, wp_p))
        sibling_outs = tuple(p for _, s_a, raw_p, wp_p in jobs for p in (raw_p, wp_p, s_a.receipt))
        for _, s_args, _, _ in jobs:
            s_args._wave_verified_sibling_outputs = sibling_outs
            s_args._overflow_budget = shared_budget
        with ThreadPoolExecutor(max_workers=max(1, len(jobs))) as pool:
            futures = [
                (role, raw_p, wp_p, pool.submit(
                    _invoke_seat_with_cold_start_retry, s_args, dispatch_audit_fn))
                for role, s_args, raw_p, wp_p in jobs
            ]
            return [
                summarize_working_tree_seat_result(
                    role, code, rec, raw_p, wp_p, wp_id=wp_id, code_anchor=code_anchor)
                for role, raw_p, wp_p, fut in futures
                for rec, code in (fut.result(),)
            ]
    seat_rows: list[dict] = []
    formal_fams = list(base_formal)
    shared_pb = _normalize_budget_state(rem_budget, None)
    for role in roles:
        excl = sorted(set(base_excl) | set(formal_fams))
        s_args, raw_p, wp_p = build_working_tree_seat_args(
            args, root, wp_id, slice_id, run_id, anchor, write_set, role,
            base_prompt, excl, formal_fams)
        if rem_budget is not None:
            s_args.probe_budget = max(0, int(shared_pb['remaining'] or 0))
            s_args._probe_budget_state = shared_pb
            s_args._internal_wave_probe_budget = not caller_explicit_pb
            s_args.probe_all_pools = False
        s_args._overflow_budget = shared_budget
        rec, code = _invoke_seat_with_cold_start_retry(s_args, dispatch_audit_fn)
        if rem_budget is not None:
            rem_budget = max(0, int(shared_pb.get('remaining') or 0))
        summary = summarize_working_tree_seat_result(
            role, code, rec, raw_p, wp_p, wp_id=wp_id, code_anchor=code_anchor)
        seat_rows.append(summary)
        fam = summary.get('family')
        if (isinstance(fam, str) and fam.strip()
                and not ADVISORY_ROLE_RE.fullmatch(role)):
            norm_fam = fam.strip().lower()
            if norm_fam not in formal_fams:
                formal_fams.append(norm_fam)
    return seat_rows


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
    if (not getattr(args, '_audit_purpose_explicit', False)
            and getattr(args, 'audit_purpose', 'general') in (None, 'general')):
        args = copy.copy(args)
        args.audit_purpose = 'diff_review'
    root = _dispatch_root(args)
    config_view = _config_view_for_args(root, args)
    authors = sorted(_normalized_cli_families(getattr(args, 'author_family', None)))
    if not authors:
        raise ValueError('audit_author_family_required')
    write_set = _resolve_audit_write_set(args, root)
    reject_working_tree_output_collision(root, write_set, getattr(args, 'receipt', None), getattr(args, 'output', None), getattr(args, 'raw_output', None), getattr(args, 'wp_audit_receipt', None))
    base_prompt = load_task_prompt(_resolve_actual_read_path(args.task_file, root))
    wave_budget = _resolve_probe_budget(args, config_view['effective'])
    policy_max = int(_audit_capability_policy(config_view.get('effective'))['max_wave_overflow_reroutes'])
    shared_budget = _OverflowBudget(policy_max)
    anchor_before = compute_working_tree_anchor(root, write_set)
    validate_explicit_working_tree_anchor(getattr(args, 'code_anchor', None), anchor_before['code_anchor'],
                                          getattr(args, 'base_commit', None), anchor_before['head_commit'])
    run_args, overflow_rerouted = _maybe_promote_overflow_to_readonly(
        args, root, config_view, write_set, anchor_before['code_anchor'], shared_budget)
    matrix_auto_synced = _ensure_matrix_initialized(root, config_view)
    roles = (tuple(_roles(args.audit_roles)) if getattr(args, 'audit_roles', None)
             else resolve_audit_seats(config_view)[0])
    if not roles:
        raise ValueError('audit_roles_empty')
    if not any(not ADVISORY_ROLE_RE.fullmatch(r) for r in roles):
        raise ValueError('formal_audit_roles_required')
    wp_id = str(args.wp_id).strip() if isinstance(getattr(args, 'wp_id', None), str) and args.wp_id.strip() else f"WT-{int(time.time())}"
    slice_id = str(args.slice_id).strip() if isinstance(getattr(args, 'slice_id', None), str) and args.slice_id.strip() else 'WORKING-TREE'
    run_id, repo_before = f"{int(time.time())}-{uuid.uuid4().hex[:8]}", capture_git_workspace_snapshot(root)
    seat_rows = _execute_seats(
        run_args, root, config_view, roles, authors, wp_id, slice_id, run_id,
        anchor_before, write_set, base_prompt, wave_budget, shared_budget, dispatch_audit_fn)
    anchor_after = compute_working_tree_anchor(root, write_set)
    drifted = anchor_after['working_tree_sha256'] != anchor_before['working_tree_sha256'] or snapshots_content_differ(repo_before, capture_git_workspace_snapshot(root))
    formal_rows = [r for r in seat_rows if not ADVISORY_ROLE_RE.fullmatch(r['role'])]
    formal_fams = [str(r['family']).strip().lower() for r in formal_rows if r.get('family')]
    distinct_formal, author_set = sorted(set(formal_fams)), {a.lower() for a in authors}
    family_collision = len(distinct_formal) < len(formal_fams) or bool(set(distinct_formal) & author_set)
    all_ok = (bool(formal_rows) and not drifted and not family_collision
              and len(distinct_formal) == len(formal_rows)
              and all(row['ok'] for row in seat_rows))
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
