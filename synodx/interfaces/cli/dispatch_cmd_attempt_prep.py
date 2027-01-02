"""Extracted submodule ``dispatch_cmd_attempt_prep`` from ``dispatch_command.py``."""

import copy
import hashlib
import os
import signal
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.runtime.execution.replay_seam import require_replay_seam_or_none
from synodx.runtime.execution.replay_seam_handles import check_verifier_reentrancy
from synodx.policy.allocator.capability_discovery_allocator import ROLE_RANK
from synodx.orchestration.dispatch.dispatch_executor_profile import evaluate_semantic_state
from synodx.policy.config.layered_config_manager import (
    LayeredConfigError,
    compute_effective_governance_policy_digest,
    load_effective_config,
)
from synodx.runtime.execution.process_env_policy import fold_env_key
from synodx.telemetry.gc.runtime_gc_admission import GcAdmissionError
from synodx.telemetry.gc.runtime_root_layout import resolve_managed_runtime_layout
from synodx.telemetry.gc.runtime_gc_executor import (
    RuntimeGcExecutionError,
    maybe_auto_gc_on_terminal,
)
from synodx.policy.lifecycle.runtime_gc_policy import RuntimeGcPolicyError
from synodx.storage.ledgers.store_project_capability_matrix import record_project_pool_dispatch
from synodx.orchestration.dispatch import escalation_workspace as _ew

from synodx.interfaces.cli.dispatch_cmd_constants import (
    _deficit_step_for_seat,
    _json_safe_probe_budget,
    _normalized_cli_families,
)


def _build_dispatch_state(root, config_view, effective, policy, dispatch_policy,
                          policy_meta, prompt, task_prompt, executors, scan,
                          audit_roles, quota, prior_usage, prior_audit, args,
                          anchor_intent, recent_records, policy_bundle,
                          quota_low_pools, probe_budget, now_ts, plan_id,
                          plan_anchor_digest, package_kwargs, project_id,
                          exec_root, resolved_ws, cascade_policy, cascade_plan,
                          trait):
    return {
        'root': root, 'config_view': config_view, 'effective': effective,
        'policy': policy, 'dispatch_policy': dispatch_policy,
        'policy_meta': policy_meta, 'prompt': prompt, 'task_prompt': task_prompt,
        'executors': executors, 'scan': scan, 'audit_roles': audit_roles,
        'quota': quota, 'prior_usage': prior_usage, 'prior_audit': prior_audit,
        'args': args, 'anchor_intent': anchor_intent, 'recent_records': recent_records,
        'policy_bundle': policy_bundle, 'quota_low_pools': quota_low_pools,
        'initial_author_families': set(_normalized_cli_families(getattr(args, 'author_family', None))),
        'cumulative_exec_families': set(), 'probe_budget': probe_budget,
        'now_ts': now_ts, 'probe_budget_state': {},
        'policy_digest': compute_effective_governance_policy_digest(effective),
        'plan_id': plan_id, 'plan_anchor_digest': plan_anchor_digest,
        'package_kwargs': package_kwargs, 'failed_attempts': [],
        'prefetched_selection': None, 'project_id': project_id,
        'exec_root': exec_root, 'resolved_ws': resolved_ws,
        'cascade_policy': cascade_policy, 'cascade_plan': cascade_plan,
        'task_trait': trait,
        'current_min_rank': cascade_plan['baseline_min_rank'],
        'current_free_trial_min_rank': cascade_plan['free_trial_min_rank'],
        'free_trials_used': 0, 'base_prompt': prompt,
    }


def _record_selection_summary(receipt, selection):
    receipt.setdefault('retests', []).extend(selection.get('retests') or [])
    for warning in selection.get('warnings') or []:
        if warning not in receipt.setdefault('warnings', []):
            receipt['warnings'].append(warning)
    if 'probe_budget' in selection:
        receipt['probe_budget'] = _json_safe_probe_budget(selection.get('probe_budget'))
    if 'uncovered_enabled_pools' in selection:
        receipt['uncovered_enabled_pools'] = list(
            selection.get('uncovered_enabled_pools') or [])
    if isinstance(selection, Mapping) and 'selection_diagnostics' in selection:
        receipt['selection_diagnostics'] = copy.deepcopy(
            selection.get('selection_diagnostics'))
    receipt.update(gate_summary=selection.get('gate_summary') or {},
                   skipped=selection.get('skipped') or {},
                   cost_routing=selection.get('cost_routing'))


def _build_dispatch_role_steps(plan, package_kwargs, cascade_plan):
    if package_kwargs is not None and plan.get('auto_escalate') is True:
        eligible = package_kwargs.get('eligible_exec_roles') or ()
        start_rank = cascade_plan.get('effective_start_min_rank', 1)
        roles = [role for role in ('EXEC-E3', 'EXEC-E2', 'EXEC-E1')
                 if role in eligible and ROLE_RANK[role] >= start_rank]
        if roles:
            return roles
    chain = plan['escalation_chain']
    return (list(chain) if plan['auto_escalate'] and len(chain) > 1
            else [tuple(plan['initial_roles'])])


def _pre_record(args, root, exec_seat, audit_pools, *, selection=None,
                attempt_id=None, effective=None) -> dict | None:
    if args.no_record_usage or args.prior_pool_usage is not None:
        return None
    result = record_project_pool_dispatch(
        root, exec_pools=[exec_seat['pool']], audit_reservations=list(audit_pools),
        role=exec_seat['role'], model=exec_seat['model'], now_ts=args.now_ts,
        attempt_id=attempt_id,
        exec_deficit_step=_deficit_step_for_seat(
            (selection or {}).get('allocation', selection), exec_seat['role'], exec_seat['pool']),
        **_deficit_record_options(effective))
    return {'recorded': True, 'pool': exec_seat['pool'], 'usage': result['exec_usage'],
            'audit_usage': result['audit_usage']}


def _deficit_record_options(effective):
    policy = effective if isinstance(effective, Mapping) else {}
    return {
        'weights': policy.get('pool_usage_weights'),
        'half_life_sec': policy.get('deficit_decay_half_life_sec', 86400.0),
        'clamp_max': policy.get('deficit_clamp_max', 2.0),
    }


def _verify_work_dir(args, root, exec_root=None) -> Path:
    """Resolve the effective directory in which verification must run."""
    if exec_root is not None:
        return Path(exec_root).resolve()
    workspace = getattr(args, 'work_workspace', None)
    if workspace is not None:
        return Path(workspace).resolve()
    return Path(root).resolve()


def _verify_git_head(work_dir: Path, *, run_subprocess=None):
    return _ew._verify_git_head(work_dir, run_subprocess=subprocess.run if run_subprocess is None else run_subprocess)


def _as_text(value) -> str:
    if isinstance(value, bytes):
        return value.decode('utf-8', errors='replace')
    return value if isinstance(value, str) else ''


def _verify_output_excerpt(stdout, stderr, max_chars=4000) -> str:
    text = _as_text(stdout) + _as_text(stderr)
    limit = (max_chars if isinstance(max_chars, int)
             and not isinstance(max_chars, bool) and max_chars >= 0 else 4000)
    if limit <= 0:
        return ''
    return text[-limit:]


def _stop_verify_process_tree(proc) -> bool:
    pid = getattr(proc, 'pid', None)
    tree_killed = False
    if isinstance(pid, int) and pid > 0:
        if os.name == 'nt':
            try:
                res = subprocess.run(
                    ['taskkill', '/F', '/T', '/PID', str(pid)],
                    capture_output=True, timeout=30)
                tree_killed = res.returncode == 0
            except (OSError, subprocess.SubprocessError):
                tree_killed = False
        else:
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
                tree_killed = True
            except ProcessLookupError:
                tree_killed = True
            except (OSError, AttributeError):
                try:
                    os.killpg(pid, signal.SIGKILL)
                    tree_killed = True
                except ProcessLookupError:
                    tree_killed = True
                except OSError:
                    tree_killed = False
    try:
        proc.kill()
    except (OSError, AttributeError):
        pass
    try:
        proc.wait(timeout=30)
    except (subprocess.TimeoutExpired, OSError):
        return False
    poll = getattr(proc, 'poll', None)
    parent_exited = (poll() is not None if callable(poll)
                     else getattr(proc, 'returncode', None) is not None)
    return bool(tree_killed and parent_exited)


def _run_explicit_verify(verify_cmd: str, work_dir: Path, *,
                         max_excerpt_chars: int = 4000) -> tuple:
    """Run verify in its own process group; report timeout and stop proof."""
    check_verifier_reentrancy(verify_cmd)
    seam = require_replay_seam_or_none("io.verifier.dispatch_explicit")
    if seam is not None:
        started = seam.clock.wall_time_ts()
        ex = seam.intercept_verifier(verify_cmd, work_dir)
        finished = max(started, seam.clock.wall_time_ts())
        excerpt = _verify_output_excerpt(ex.stdout_text, ex.stderr_text, max_excerpt_chars)
        return (int(ex.exit_code), started, finished, excerpt, bool(ex.timed_out), bool(ex.stop_proven))
    timeout = runtime_timeout("VERIFY_COMMAND")
    started = time.time()
    group = ({'creationflags': getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)}
             if os.name == 'nt' else {'start_new_session': True})
    env = dict(os.environ)
    bcb_fold = fold_env_key('PYTHONDONTWRITEBYTECODE')
    if not any(fold_env_key(k) == bcb_fold for k in env):
        env['PYTHONDONTWRITEBYTECODE'] = '1'
    try:
        proc = subprocess.Popen(
            verify_cmd, shell=True, cwd=str(work_dir), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding='utf-8', errors='replace', **group)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        finished = time.time()
        return 1, started, max(finished, started), '', False, True
    timed_out, stop_proven, excerpt = False, True, ''
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        try:
            exit_code = int(proc.returncode)
        except (TypeError, ValueError):
            exit_code = 1
        excerpt = _verify_output_excerpt(stdout, stderr, max_excerpt_chars)
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = 1
        stop_proven = _stop_verify_process_tree(proc)
        try:
            rest_out, rest_err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            stop_proven = False
            rest_out, rest_err = '', ''
        except (subprocess.SubprocessError, OSError, ValueError, TypeError):
            rest_out, rest_err = '', ''
        combined = ''.join((
            _as_text(getattr(exc, 'output', None)),
            _as_text(getattr(exc, 'stderr', None)),
            _as_text(rest_out), _as_text(rest_err)))
        excerpt = _verify_output_excerpt(combined, '', max_excerpt_chars)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        exit_code, excerpt = 1, ''
    finished = time.time()
    return (exit_code, started, max(finished, started), excerpt,
            timed_out, stop_proven)


def _packaged_verify_exit_code(outcome) -> tuple[int, bool]:
    if not isinstance(outcome, Mapping):
        return 1, False
    code = outcome.get('exit_code')
    if isinstance(code, bool) or not isinstance(code, int):
        return 1, False
    if code != 0:
        return code, False
    if outcome.get('ok') is False or outcome.get('error_code'):
        return 1, False
    return 0, True


def _record_explicit_verification(args, receipt, root, *,
                                  verify_handled_by_executor: bool,
                                  executor_outcome=None, exec_root=None) -> None:
    """Bind one real verification run into the top-level receipt."""
    verify_cmd = getattr(args, 'verify_cmd', None)
    if not isinstance(verify_cmd, str) or not verify_cmd.strip():
        return
    work_dir = _verify_work_dir(args, root, exec_root)
    timed_out, stop_proven, output_excerpt = False, True, ''
    if verify_handled_by_executor:
        started = time.time()
        finished = max(time.time(), started)
        exit_code, passed = _packaged_verify_exit_code(executor_outcome)
        if isinstance(executor_outcome, Mapping):
            raw = executor_outcome.get('verify_output_excerpt')
            if not isinstance(raw, str):
                raw = executor_outcome.get('stderr_excerpt') or ''
            output_excerpt = _verify_output_excerpt(raw, '', 4000)
    else:
        (exit_code, started, finished, output_excerpt, timed_out,
         stop_proven) = _run_explicit_verify(verify_cmd, work_dir)
        passed = exit_code == 0
    receipt['verification'] = {
        'verify_cmd_sha256': hashlib.sha256(
            verify_cmd.encode('utf-8')).hexdigest(),
        'worktree_root': str(work_dir),
        'git_commit': _verify_git_head(work_dir),
        'exit_code': exit_code,
        'started_at': started,
        'finished_at': finished,
        'status': 'passed' if passed else 'failed',
        'output_excerpt': output_excerpt,
        'timed_out': bool(timed_out),
        'stop_proven': bool(stop_proven),
    }


def _execution_block(task, exec_seat) -> dict:
    watchdog = {'killed_tree': False, 'qualified_stop_proven': False, 'stall_reason': None,
                'liveness_mode': None, 'was_active_at_timeout': False,
                'last_activity_age_sec': None}
    if task['status'] == 'non_interactive_unsupported':
        return {'ran_seat_role': exec_seat['role'], 'non_interactive': task['capability'],
                'semantic_state': None, 'exit_code': None,
                'error_code': 'non_interactive_unsupported', 'duration_ms': None,
                'stderr_excerpt': None, **watchdog}
    outcome = task['outcome']
    observed = outcome.get('observed_model_id')
    # The current invocation is the sole source; never infer identity from seat selection.
    observed = observed.strip() if isinstance(observed, str) else ''
    return {'ran_seat_role': exec_seat['role'], 'non_interactive': task['capability'],
            'observed_model_id': observed or 'unknown',
            **{k: outcome[k] for k in ('upstream_error', 'quota_isolation', 'fault_kind', 'stop_reason')
               if k in outcome},
            'semantic_state': evaluate_semantic_state(outcome, task['patterns']),
            'exit_code': outcome['exit_code'], 'error_code': outcome['error_code'],
            'duration_ms': outcome['duration_ms'], 'stderr_excerpt': outcome['stderr_excerpt'],
            'killed_tree': bool(outcome.get('killed_tree', False)),
            'qualified_stop_proven': bool(outcome.get('qualified_stop_proven', False)),
            'stall_reason': outcome.get('stall_reason'), 'liveness_mode': outcome.get('liveness_mode'),
            'was_active_at_timeout': bool(outcome.get('was_active_at_timeout', False)),
            'last_activity_age_sec': outcome.get('last_activity_age_sec')}


def _maybe_auto_gc(root: Path) -> dict:
    """Terminal cleanup hook: summary only, never an exception out of `dispatch`."""
    try:
        policy = load_effective_config(root)['effective'].get('runtime_gc_policy')
        result = maybe_auto_gc_on_terminal(root, policy=policy)
    except (RuntimeGcExecutionError, RuntimeGcPolicyError, LayeredConfigError,
            GcAdmissionError, OSError, ValueError) as error:
        return {'triggered': False,
                'reason': f"auto_gc_error:{getattr(error, 'code', type(error).__name__)}"}
    receipt = result.get('receipt') or {}
    plan_id = (result.get('plan') or {}).get('plan_id')
    receipt_path = None
    if result.get('receipt') is not None and plan_id:
        runtime_root = Path(resolve_managed_runtime_layout(root)['runtime_root'])
        receipt_path = str(runtime_root / 'gc-receipts' / f'auto-gc-{plan_id}.json')
    return {'triggered': bool(result.get('triggered')), 'reason': result.get('reason'),
            'deleted_count': receipt.get('deleted_count'),
            'freed_bytes': receipt.get('freed_bytes'), 'receipt_path': receipt_path}
