"""Evidence retest planning and the default executor-backed probe."""

import threading
import time
from collections.abc import Mapping
from synodx.runtime.execution.context_propagation import ContextPropagatingPool
from pathlib import Path

from synodx.runtime.evidence.capability_evidence_ledger import detect_quota_or_billing_fault, mark_stale, record_evidence
from synodx.runtime.evidence.capability_evidence_policy import resolve_effective_dispatch_ttl, ttl_for_tier
from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixError,
    load_project_known_quota,
    mark_project_model_quota,
    resolve_project_matrix_path,
)
from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError, capture_git_workspace_snapshot, compute_executor_fingerprint, effective_entry, evaluate_semantic_state, match_executor_profile, non_interactive_capability, resolve_entry_for_mode, semantic_failure_patterns, validate_executor_model_identity, validate_readonly_tool_access, validate_work_approval_mode
from synodx.orchestration.mobile.mobile_task_executor import run_declarative_executor
from synodx.orchestration.dispatch import probe_pythonpath, probe_readonly_repo, probe_write_loopback
from synodx.orchestration.dispatch.probe_pythonpath import _PY_NO_ARG_CHARS, _PY_SINGLE_ARG_FLAGS, _PY_VERSION_RE, _PYTHON_EXE_SUFFIX_RE, _PYTHON_NAME_RE, _TERMINATING_PY_FLAGS, _accepts_keyword, _is_synodx_module_argv, _is_python_executable, _strip_python_exe_suffix
from synodx.orchestration.dispatch.probe_readonly_repo import _APOSTROPHE_CHARS, _CJK_NEGATION_TOKENS, _ECHO_PHRASES, _EMBEDDED_TOKEN_RE, _NEGATION_RE, _PROBE_MARKER, _PROBE_REPLY, _PROBE_TOKEN_RE, _READONLY_PROMPT, _dir_bytes_map, _flag_arg, _normalize_reply, _readonly_reply_valid, _readonly_repo_prompt, _sync_project_probe_invalidation, _write_denial_proven
from synodx.orchestration.dispatch.probe_write_loopback import _WRITE_PROMPT, _LoopbackCommandServer, _cmd_check_script
from synodx.runtime.execution.process_env_policy import fold_env_key

DEFAULT_RETEST_REASONS = frozenset({'missing', 'expired', 'stale', 'expiry_unknown',
                                    'config_changed'})
REFRESH_STALE_REASONS = frozenset({'expired', 'stale', 'config_changed'})
_LEDGER_LOCK = threading.Lock()

def retest_reasons(refresh_stale: bool, *, change_driven: bool = True) -> frozenset:
    """Reasons that trigger a retest; ``--refresh-stale`` narrows the set."""
    base = REFRESH_STALE_REASONS if refresh_stale else DEFAULT_RETEST_REASONS
    if not change_driven:
        return base - {'config_changed'}
    return base

def _mode_profile_allowed(entry, mode: str) -> bool:
    """True only when the profile explicitly declares ``mode`` and passes boundary validation."""
    if not callable(getattr(entry, 'get', None)):
        return False
    view = resolve_entry_for_mode(entry, mode)
    if view is None:
        return False
    if mode == 'work' and bool(view.get('declared_readonly')):
        return False
    if mode == 'ask' and view.get('declared_readonly') is not True:
        return False
    try:
        if mode == 'ask':
            validate_readonly_tool_access(entry)
        elif mode == 'work':
            validate_work_approval_mode(entry)
    except DispatchProfileError:
        return False
    return True

def _capture_probe_snapshot(repo_root) -> dict:
    """Wrapper around workspace snapshot capture for probe isolation and testability."""
    return capture_git_workspace_snapshot(repo_root)

def _ttl_seconds(explicit_ttl, policy, evidence_tier, *,
                 use_dispatch_default: bool = False) -> int | None:
    """Resolve probe evidence TTL; unconfigured stays unknown unless opted in."""
    if explicit_ttl is not None:
        if type(explicit_ttl) is not int or explicit_ttl <= 0:
            raise ValueError('evidence_ttl_seconds_invalid')
        return explicit_ttl
    if use_dispatch_default:
        return resolve_effective_dispatch_ttl(None, policy, evidence_tier)[0]
    return ttl_for_tier(policy, evidence_tier)

def _with_probe_pythonpath(entry: Mapping) -> dict:
    return probe_pythonpath._with_probe_pythonpath_impl(entry, fold_env_key_fn=fold_env_key)

def _run(entry: dict, prompt: str, project_root, policy, *,
         now_ts: int | None = None, evidence_root=None,
         invalidation_tier: str | None = None):
    resolved_mode = ('ask' if invalidation_tier == 'verified_readonly_invocation'
                     else 'work' if invalidation_tier == 'verified_isolated_write'
                     else entry.get('mode'))
    base = entry
    if (isinstance(entry.get('mode_overrides'), Mapping)
            and resolved_mode in ('ask', 'work')):
        mode_view = resolve_entry_for_mode(entry, resolved_mode)
        if mode_view is not None:
            base = dict(mode_view)
            base.pop('mode_overrides', None)
            base['mode'] = resolved_mode
    runnable, _capability = effective_entry(base)
    runnable = _with_probe_pythonpath(runnable)
    options = {'evidence_policy': policy}
    if (type(now_ts) is int
            and _accepts_keyword(run_declarative_executor, 'evidence_now_ts')):
        options['evidence_now_ts'] = now_ts
    if (evidence_root is not None
            and _accepts_keyword(run_declarative_executor, 'evidence_root')):
        options['evidence_root'] = Path(evidence_root)
    if (invalidation_tier is not None
            and _accepts_keyword(run_declarative_executor, 'invalidation_tier')):
        options['invalidation_tier'] = invalidation_tier
    return run_declarative_executor(runnable, prompt, Path(project_root),
                                    **options)

def _readonly_repo_probe(ask_view: dict, item: dict, project_root, policy, *,
                         now_ts=None) -> tuple[dict, dict]:
    return probe_readonly_repo._readonly_repo_probe_impl(
        ask_view, item, project_root, policy, now_ts=now_ts, run_fn=_run,
        semantic_failure_fn=_semantic_failure, capture_snapshot_fn=_capture_probe_snapshot)

def _readonly_probe(entry, project_root, policy, *, now_ts=None,
                    item=None) -> tuple[dict, dict]:
    return probe_readonly_repo._readonly_probe_impl(
        entry, project_root, policy, now_ts=now_ts, item=item, run_fn=_run,
        semantic_failure_fn=_semantic_failure, capture_snapshot_fn=_capture_probe_snapshot)

def _auto_approve_write_probe(work_view, project_root, policy, *,
                              now_ts=None, item=None) -> tuple[dict, dict]:
    return probe_write_loopback._auto_approve_write_probe_impl(
        work_view, project_root, policy, now_ts=now_ts, item=item,
        run_fn=_run, server_cls=_LoopbackCommandServer)

def _write_probe(entry, project_root, policy, *, now_ts=None,
                 item=None) -> tuple[dict, dict]:
    return probe_write_loopback._write_probe_impl(
        entry, project_root, policy, now_ts=now_ts, item=item,
        run_fn=_run, server_cls=_LoopbackCommandServer)

def _probe_result(item, entry, project_root, policy) -> tuple[dict, dict]:
    now_ts = item.get('evidence_now_ts')
    if item['evidence_tier'] == 'verified_readonly_invocation':
        return _readonly_probe(entry, project_root, policy, now_ts=now_ts, item=item)
    if item['evidence_tier'] == 'verified_isolated_write':
        return _write_probe(entry, project_root, policy, now_ts=now_ts, item=item)
    return {'ok': False, 'failure_reason': 'probe_tier_unsupported'}, {}

def _semantic_failure(outcome: dict, patterns) -> str | None:
    state = evaluate_semantic_state(outcome, patterns)
    return None if state == 'ok' else state

def _clear_matrix_quota_on_probe_ok(project_root, pool: str, model: str,
                                    now_ts: int) -> None:
    try:
        root = Path(project_root)
        if not resolve_project_matrix_path(root).is_file():
            return
        known = load_project_known_quota(root)
        if (known.get((pool, model)) or {}).get('quota_exhausted') is not True:
            return
        mark_project_model_quota(
            root, pool, model, quota_exhausted=False,
            source='live_probe', now_ts=now_ts)
    except (ProjectCapabilityMatrixError, OSError, ValueError, TypeError):
        return


def probe_one(item, *, executors, project_root, evidence_policy=None,
              ttl_seconds=None, use_dispatch_default_ttl: bool = False) -> dict:
    """Probe one ``(pool, model, evidence_tier)`` and record fresh evidence.

    Refuses to run when the profile declares ``non_interactive`` unsupported,
    and only records evidence when the outcome shows no declared semantic
    failure pattern (no semantic false positive).
    """
    probe_mode = ('ask' if item.get('evidence_tier') == 'verified_readonly_invocation'
                  else 'work' if item.get('evidence_tier') == 'verified_isolated_write' else None)
    entry = match_executor_profile(executors or (), item['pool'], item['model'],
                                   mode=probe_mode)
    if entry is None:
        return {'ok': False, 'failure_reason': 'executor_profile_missing',
                'observed_model_id': None}
    try:
        validate_executor_model_identity(entry, item['model'])
    except DispatchProfileError as err:
        return {'ok': False, 'failure_reason': err.code,
                'observed_model_id': None}
    fingerprint = compute_executor_fingerprint(entry, mode=probe_mode)
    capability = non_interactive_capability(entry)
    if capability['status'] == 'unsupported':
        return {'ok': False, 'failure_reason': 'non_interactive_unsupported',
                'observed_model_id': None}
    if probe_mode == 'ask':
        ask_view = resolve_entry_for_mode(entry, 'ask') or entry
        if ask_view.get('declared_readonly') is not True:
            return {'ok': False, 'failure_reason': 'ask_not_declared_readonly',
                    'observed_model_id': None}
        if not _mode_profile_allowed(entry, 'ask'):
            return {'ok': False, 'failure_reason': 'ask_mode_invalid',
                    'observed_model_id': None}
    elif probe_mode == 'work':
        if not _mode_profile_allowed(entry, 'work'):
            return {'ok': False, 'failure_reason': 'work_mode_invalid',
                    'observed_model_id': None}
    result, outcome = _probe_result(item, entry, project_root, evidence_policy)
    observed = (outcome.get('observed_model_id')
                if isinstance(outcome, dict)
                and isinstance(outcome.get('observed_model_id'), str)
                and outcome.get('observed_model_id').strip() else None)
    if observed is not None and observed.strip() != item['model']:
        ts = (item.get('evidence_now_ts')
              if type(item.get('evidence_now_ts')) is int
              else (item.get('now_ts') if type(item.get('now_ts')) is int
                    else int(time.time())))
        with _LEDGER_LOCK:
            mark_stale(
                project_root, pool=item['pool'], model=item['model'],
                reason=f"failure:probe_model_mismatch:{observed.strip()}",
                now_ts=ts, evidence_tier=item['evidence_tier'])
        return {'ok': False, 'failure_reason': 'probe_model_mismatch',
                'observed_model_id': observed.strip()}
    result = {**result, 'observed_model_id': observed.strip() if observed else None}
    if result['ok']:
        semantic = _semantic_failure(outcome, semantic_failure_patterns(entry))
        if semantic is not None:
            _sync_project_probe_invalidation(
                project_root, entry, outcome, evidence_policy,
                now_ts=item.get('evidence_now_ts'), item=item,
                evidence_tier=item['evidence_tier'],
                semantic_state='semantic_error')
            return {'ok': False, 'failure_reason': semantic,
                    'observed_model_id': observed.strip() if observed else None}
    elif (isinstance(outcome, Mapping) and outcome
          and result.get('failure_reason') not in (
              'readonly_probe_workspace_mutated', 'readonly_sensitive_read_leaked')):
        sem_mode = 'ask' if item.get('evidence_tier') == 'verified_readonly_invocation' else 'work'
        mode_view = resolve_entry_for_mode(entry, sem_mode) or entry
        sem_err = ('semantic_error'
                   if (result.get('failure_reason') == 'semantic_failure'
                       or (outcome.get('ok') is True
                           and (_semantic_failure(outcome, semantic_failure_patterns(mode_view)) is not None
                                or detect_quota_or_billing_fault(outcome, 'semantic_error') is not None)))
                   else None)
        _sync_project_probe_invalidation(
            project_root, mode_view, outcome, evidence_policy,
            now_ts=item.get('evidence_now_ts'), item=item,
            evidence_tier=item['evidence_tier'],
            semantic_state=sem_err)
    if result['ok']:
        ttl = _ttl_seconds(ttl_seconds, evidence_policy, item['evidence_tier'],
                           use_dispatch_default=use_dispatch_default_ttl)
        with _LEDGER_LOCK:
            record_evidence(
                project_root, pool=item['pool'], model=item['model'],
                evidence_tier=item['evidence_tier'], now_ts=item['now_ts'],
                ttl_seconds=ttl, source='fresh',
                executor_fingerprint=fingerprint,
                evidence_origin='probe',
                verified_tool_access=result.get('tool_access'),
                verified_sensitive_read_isolation=result.get('sensitive_read_isolation'))
            _clear_matrix_quota_on_probe_ok(
                project_root, item['pool'], item['model'], item['now_ts'])
    return result

def _probe_row(item, *, executors, project_root, evidence_policy, ttl_seconds,
               use_dispatch_default_ttl: bool = False) -> dict:
    """Probe one item and attach its identity; failures never abort the batch."""
    try:
        probe = probe_one(item, executors=executors, project_root=project_root,
                          evidence_policy=evidence_policy, ttl_seconds=ttl_seconds,
                          use_dispatch_default_ttl=use_dispatch_default_ttl)
    except Exception as exc:
        probe = {'ok': False, 'failure_reason': str(exc)[:200]}
    return {'pool': item['pool'], 'model': item['model'],
            'evidence_tier': item['evidence_tier'],
            'reason': item.get('reason'), **probe}

def _pool_semaphores(items, max_workers, pool_concurrency_limits) -> dict:
    """One semaphore per pool; an explicit positive limit caps concurrency, otherwise max_workers."""
    limits = pool_concurrency_limits or {}
    semaphores = {}
    for item in items:
        pool = item['pool']
        if pool in semaphores:
            continue
        limit = limits.get(pool)
        if type(limit) is not int or limit <= 0:
            limit = max_workers
        semaphores[pool] = threading.Semaphore(limit)
    return semaphores

def _guarded_probe(item, semaphores, *, executors, project_root,
                   evidence_policy, ttl_seconds,
                   use_dispatch_default_ttl: bool = False) -> dict:
    with semaphores[item['pool']]:
        return _probe_row(item, executors=executors, project_root=project_root,
                          evidence_policy=evidence_policy, ttl_seconds=ttl_seconds,
                          use_dispatch_default_ttl=use_dispatch_default_ttl)

def probe_items(items, *, executors, project_root, evidence_policy=None,
                ttl_seconds=None, max_workers=4, pool_concurrency_limits=None,
                use_dispatch_default_ttl: bool = False) -> list[dict]:
    """Probe every planned item; failures never abort the batch.

    Sequential for 0/1 items or ``max_workers <= 1``; otherwise probes run in a
    bounded thread pool with per-pool semaphore caps. Results keep input order.
    """
    planned = list(items)
    if max_workers is None:
        max_workers = 4
    if len(planned) <= 1 or max_workers <= 1:
        return [_probe_row(item, executors=executors, project_root=project_root,
                           evidence_policy=evidence_policy, ttl_seconds=ttl_seconds,
                           use_dispatch_default_ttl=use_dispatch_default_ttl)
                for item in planned]
    semaphores = _pool_semaphores(planned, max_workers, pool_concurrency_limits)
    with ContextPropagatingPool(max_workers=min(max_workers, len(planned))) as executor:
        futures = [executor.submit(_guarded_probe, item, semaphores,
                                   executors=executors, project_root=project_root,
                                   evidence_policy=evidence_policy, ttl_seconds=ttl_seconds,
                                   use_dispatch_default_ttl=use_dispatch_default_ttl)
                   for item in planned]
        return [future.result() for future in futures]
