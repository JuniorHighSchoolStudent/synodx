"""Command handlers for capability discovery and project operations."""

import hashlib
import inspect
import json
import sys
import time
from collections.abc import Mapping
from pathlib import Path

from .acp_exec_bridge import load_prompt_text, run_acp_model_probe, run_acp_turn
from .business_dag_orchestrator import BusinessDagOrchestrator, OrchestrationError
from .capability_discovery_allocator import AllocationHoldError, allocate_diverse_topology
from .capability_evidence_allocation_options import allocation_options_from_effective
from .cli_docs_commands import _resolve_cli_root, execute_docs_subcommand
from .cli_gc_commands import execute_gc_subcommand
from .cli_import_commands import execute_import_subcommand
from .cli_inbox_commands import execute_inbox_subcommand
from .cli_mobile_commands import MOBILE_COMMANDS, execute_mobile_subcommand
from .cli_plan_review_commands import execute_plan_review_subcommand
from .cli_pool_gate_commands import (
    execute_pool_gate_subcommand, has_cli_pool_gate_input,
    load_effective_selection_policy,
)
from .cli_product_extensions import EXTENSION_COMMANDS, execute_extension_subcommand
from .cli_session_commands import execute_session_subcommand
from .collaboration_doc_governance import DocGovernanceError
from .collaboration_status_projector import (
    project_collaboration_and_roadmap_status, render_markdown_status_projection,
)
from .dispatch_analytics import (
    record_dispatch_telemetry, resolve_telemetry_project_id,
    sanitize_semantic_title,
)
from .dispatch_audit_wave import run_audit_wave
from .dispatch_command import execute_dispatch_subcommand
from .dispatch_quorum import allocate_audit_seats
from .governed_doc_lifecycle import get_effective_audit_quorum
from .headless_subprocess_watchdog import (
    make_watched_probe_driver, run_watched_headless_subprocess,
)
from .interfaces.cli_analytics_bootstrap import (
    _analytics_bootstrap_emit, _analytics_bootstrap_error,
    _analytics_bootstrap_ingest, _analytics_bootstrap_summary,
    _analytics_eval_failure, _analytics_eval_holdout, _analytics_eval_options,
    _analytics_l2_rollback, _analytics_l2_trial, _analytics_lessons,
)
from .interfaces.cli_analytics_report import (
    _analytics, _analytics_project_id, _analytics_report, _analytics_slice_map,
    _analytics_validate_args,
)
from .interfaces.cli_exec_and_wave_spec import (
    _AUDIT_WAVE_PATH_KEYS, _AUDIT_WAVE_PKG_KEYS, _AUDIT_WAVE_REQ_KEYS,
    _AUDIT_WAVE_REQUIRED_REQ_KEYS, _AUDIT_WAVE_TOP_KEYS,
    _acp_env_assignments, _acp_exec_env_policy, _acp_result_exit,
    _atomic_write_new_json, _build_audit_wave_request, _emit_acp_policy_error,
    _execute_patch_apply_exec, _parse_audit_wave_spec, _patch_apply_exec_error,
)
from .interfaces.cli_json_and_parsers import (
    _emit_json, _json_default, _json_text, _read_json, _register_acp_exec,
    _register_allocate, _register_analytics, _register_audit_wave,
    _register_discover, _register_patch_apply_exec, _register_selection,
    _register_status, _register_watched, _roles, register_product_subcommands,
)
from .layered_config_manager import LayeredConfigError, load_effective_config
from .live_capability_scanner import AdaptivePoolConcurrencyTracker
from .model_selection_config_helper import resolve_effective_pool_model_controls
from .paths import git_root, resolve_project_runtime_dir
from .pool_gate_policy import PoolGateBlockedError, require_pool_dispatch_allowed
from .runtime_environment_discovery import (
    discover_user_environment, inspect_environment_readiness,
)
from .user_selection_policy import (
    SelectionPolicyError, apply_user_selection_policy,
    normalize_pool_usage_weights, normalize_prior_pool_usage,
)

PRODUCT_COMMANDS = ('discover', 'allocate', 'pool-gate', 'project-status', 'watched-exec', 'docs', *EXTENSION_COMMANDS, *MOBILE_COMMANDS, 'dispatch', 'audit-wave', 'gc', 'import-sources', 'inbox', 'session', 'plan-review', 'analytics', 'patch-apply-exec', 'acp-exec')
_P1_ALLOCATION_KEYS = (
    'cost_tolerance_ratio', 'cost_tolerance_abs', 'advisory_paid_cost_cap_ratio',
    'deficit_decay_half_life_sec', 'deficit_clamp_max',
)


def _execute_acp_exec(args):
    backend_command = list(args.backend_command)
    if backend_command and backend_command[0] == '--':
        backend_command.pop(0)
    if not backend_command:
        _emit_json({'schema': 'acp-exec-result/1', 'ok': False,
                    'error_code': 'backend_command_missing',
                    'error_message': 'acp-exec requires a backend command'})
        return 2
    try:
        env, blocked_env_keys = _acp_exec_env_policy(args)
    except ValueError as exc:
        return _emit_acp_policy_error(str(exc) or "invalid_env_policy")
    if args.probe_models:
        result = run_acp_model_probe(
            backend_command,
            cwd=args.workspace,
            models_method=args.models_method,
            command_timeout_sec=args.command_timeout,
            env=env,
            blocked_env_keys=blocked_env_keys,
        )
        _emit_json(result)
        return _acp_result_exit(result)
    session_meta = None
    if args.session_meta_json:
        try:
            parsed_meta = json.loads(args.session_meta_json)
        except ValueError as exc:
            _emit_json({'schema': 'acp-exec-result/1', 'ok': False,
                        'error_code': 'invalid_session_meta_json',
                        'error_message': str(exc)})
            return 2
        if not isinstance(parsed_meta, dict):
            _emit_json({'schema': 'acp-exec-result/1', 'ok': False,
                        'error_code': 'invalid_session_meta_json',
                        'error_message': 'session-meta-json must be an object'})
            return 2
        session_meta = parsed_meta
    try:
        prompt = load_prompt_text(args.prompt_file, use_stdin=args.stdin)
    except (OSError, ValueError) as exc:
        _emit_json({'schema': 'acp-exec-result/1', 'ok': False,
                    'error_code': 'prompt_missing',
                    'error_message': str(exc)})
        return 2
    result = run_acp_turn(
        backend_command,
        prompt=prompt,
        cwd=args.workspace,
        model=args.model,
        effort=args.effort,
        session_mode=args.session_mode,
        permission_policy=args.permission_policy,
        session_meta=session_meta,
        session_info_method=args.session_info_method,
        usage_method=args.usage_method,
        permission_log_filter=args.permission_log_filter,
        idle_timeout_sec=args.idle_timeout,
        wall_timeout_sec=args.wall_timeout,
        command_timeout_sec=args.command_timeout,
        capacity_retries=args.capacity_retries,
        capacity_backoff_sec=args.capacity_backoff_sec,
        env=env,
        blocked_env_keys=blocked_env_keys,
        heartbeat_stream=sys.stderr if args.heartbeat_stderr else None,
    )
    _emit_json(result)
    return _acp_result_exit(result)


def _probe_driver(specification):
    if 'probe_outcomes' in specification:
        outcomes = specification['probe_outcomes']

        def lookup(spec, executable):
            return outcomes[spec['adapter_id']]

        return lookup
    commands = specification['probe_commands']

    def argv_builder(spec, executable):
        return commands[spec['adapter_id']]

    def response_parser(spec, executable, outcome):
        return json.loads(outcome['stdout_bytes'].decode('utf-8'))

    return make_watched_probe_driver(argv_builder, response_parser)


def _selection(args, profiles, effective_policy=None, audit_roles=None):
    if effective_policy is not None:
        return apply_user_selection_policy(
            profiles, effective_policy,
            audit_roles=audit_roles if audit_roles is not None else _roles(args.audit_roles),
        )
    return None


def _weight_options(args, selection):
    weights = dict(selection['pool_usage_weights']) if selection is not None else {}
    if getattr(args, 'pool_weights', None) is not None:
        weights.update(normalize_pool_usage_weights(_read_json(args.pool_weights)))
    prior = (normalize_prior_pool_usage(_read_json(args.prior_pool_usage))
             if getattr(args, 'prior_pool_usage', None) is not None else {})
    options = {}
    if weights:
        options['pool_usage_weights'] = weights
    if prior:
        options['prior_pool_usage'] = prior
    return options


def _selection_options(selection):
    if selection is None:
        return {}
    options = {key: selection[key] for key in (
        'audit_role_min_rank', 'prefer_higher_capability', 'pool_gate_policy',
    )}
    if selection.get('pool_allowed_roles'):
        options['pool_allowed_roles'] = selection['pool_allowed_roles']
    if selection.get('role_model_bindings'):
        options['role_model_bindings'] = dict(selection['role_model_bindings'])
    mode = selection.get('cost_balance_mode')
    if selection.get('explicit_cost_balance_mode') or (
            mode is not None and mode != 'weighted_then_cost'):
        options['cost_balance_mode'] = mode
    return options


def _discover_snapshot(args, effective_policy, now):
    specification = _read_json(args.spec)
    options = {}
    if (effective_policy is not None
            and 'pool_gate_policy' in inspect.signature(discover_user_environment).parameters):
        options['pool_gate_policy'] = effective_policy
    return discover_user_environment(
        specification['adapter_specs'], probe_driver=_probe_driver(specification),
        lineage_policy=specification['lineage_policy'],
        tier_policy=specification['tier_policy'], now_ts=now,
        ttl_seconds=args.ttl_seconds, policy_digest=args.policy_digest, **options,
    )


def _policy_error(args, error):
    _emit_json({'status': 'invalid_selection_policy', 'code': error.code,
                'message': str(error)}, getattr(args, 'output', None))
    return 1


def _discover(args):
    try:
        effective_policy = load_effective_selection_policy(args)
        now = int(time.time()) if args.now_ts is None else args.now_ts
        snapshot = _discover_snapshot(args, effective_policy, now)
        configured = _read_json(args.pool_limits) if args.pool_limits else None
        tracker = AdaptivePoolConcurrencyTracker(configured)
        pools = {p['backend_pool_id'] for p in snapshot['dispatchable_profiles']}
        limits = tracker.effective_limits(pools, now_ts=now)
        selection = _selection(args, snapshot['dispatchable_profiles'], effective_policy)
        selected_snapshot = (dict(snapshot, dispatchable_profiles=selection['selected_profiles'])
                             if selection is not None else snapshot)
        options = _selection_options(selection)
        options.update(_weight_options(args, selection))
        readiness = inspect_environment_readiness(
            selected_snapshot, exec_roles=_roles(args.exec_roles),
            audit_roles=_roles(args.audit_roles), now_ts=now,
            pool_concurrency_limits=limits, **options,
        )
    except SelectionPolicyError as error:
        return _policy_error(args, error)
    result = {'snapshot': snapshot, 'pool_limits': limits, 'readiness': readiness}
    if selection is not None:
        result['selection'] = selection
    _emit_json(result, args.output)
    return 0 if readiness.get('ready', False) else 1


def _allocate_audit_seats(view, args):
    """Audit seats from the effective config quorum; explicit roles win."""
    return allocate_audit_seats(view, explicit_roles=args.audit_roles)


def _allocate_options(args, view, audit_roles, selection, effective_policy=None):
    """Allocator options from effective config; explicit CLI overrides win.

    Weights, concurrency limits, and audit floors come from the layered
    effective config; a ``--selection-policy`` file and ``--pool-weights`` /
    ``--pool-limits`` flags override them. Nothing defaults silently.
    """
    effective = view['effective']
    weights = dict(selection['pool_usage_weights']) if selection is not None else {}
    if not weights:
        weights = dict(effective.get('pool_usage_weights') or {})
    if getattr(args, 'pool_weights', None) is not None:
        weights.update(normalize_pool_usage_weights(_read_json(args.pool_weights)))
    explicit = {}
    if weights:
        explicit['pool_usage_weights'] = weights
    if selection is not None:
        policy_value = selection.get('pool_gate_policy')
        if policy_value:
            explicit['pool_gate_policy'] = policy_value
        copy_audit_floor = (
            effective_policy is None
            or (isinstance(effective_policy, Mapping)
                and 'audit_role_min_tiers' in effective_policy))
        value = selection.get('audit_role_min_rank')
        if copy_audit_floor and value:
            explicit['audit_role_min_rank'] = value
    if selection is not None and (
            selection.get('explicit_pool_allowed_roles')
            or selection.get('pool_allowed_roles')):
        pool_allowed_roles = selection.get('pool_allowed_roles') or {}
    else:
        pool_allowed_roles = effective.get('pool_allowed_roles') or {}
    if selection is not None and selection.get('explicit_cost_balance_mode'):
        cost_balance_mode = selection.get('cost_balance_mode')
    elif (selection is not None
          and selection.get('cost_balance_mode') != 'weighted_then_cost'
          and selection.get('explicit_cost_balance_mode') is not False):
        cost_balance_mode = selection.get('cost_balance_mode')
    else:
        cost_balance_mode = effective.get('cost_balance_mode')
    for key, value in (('pool_allowed_roles', pool_allowed_roles),
                       ('cost_balance_mode', cost_balance_mode)):
        if value:
            explicit[key] = value
    if selection is not None and (
            selection.get('explicit_cost_balance_mode') is True
            or (isinstance(effective_policy, Mapping)
                and 'cost_balance_mode' in effective_policy)):
        explicit['explicit_cost_balance_mode'] = True
    explicit_bindings = (
        selection is not None
        and isinstance(effective_policy, Mapping)
        and 'role_model_bindings' in effective_policy)
    if selection is not None and (
            explicit_bindings or selection.get('role_model_bindings')):
        role_model_bindings = dict(selection.get('role_model_bindings') or {})
    else:
        role_model_bindings = dict(effective.get('role_model_bindings') or {})
    if role_model_bindings or explicit_bindings:
        explicit['role_model_bindings'] = role_model_bindings
    for key in _P1_ALLOCATION_KEYS:
        if (selection is not None
                and isinstance(effective_policy, Mapping)
                and key in effective_policy
                and selection.get(key) is not None):
            explicit[key] = selection[key]
        elif effective.get(key) is not None:
            explicit[key] = effective[key]
    options = allocation_options_from_effective(
        effective, audit_roles=audit_roles or None, explicit=explicit)
    options.pop('audit_roles', None)
    if getattr(args, 'pool_limits', None) is not None:
        merged = dict(options.get('pool_concurrency_limits') or {})
        merged.update(dict(_read_json(args.pool_limits)))
        options['pool_concurrency_limits'] = merged
    return options


def _propagate_candidates_taxonomy_version(data):
    """Propagate container tier_taxonomy_version to candidates lacking one."""
    top_ver = data.get('tier_taxonomy_version') if isinstance(data, dict) else None
    candidates = data['candidates'] if isinstance(data, dict) else data
    if top_ver is None or not isinstance(candidates, list):
        return candidates
    result = []
    for item in candidates:
        if isinstance(item, dict) and item.get('tier_taxonomy_version') is None:
            enriched = dict(item)
            enriched['tier_taxonomy_version'] = top_ver
            result.append(enriched)
        else:
            result.append(item)
    return result


def _allocate(args):
    try:
        view = load_effective_config(Path(args.project_root))
        audit_roles, quorum = _allocate_audit_seats(view, args)
        effective_policy = load_effective_selection_policy(args)
        data = _read_json(args.candidates)
        candidates = _propagate_candidates_taxonomy_version(data)
        now_ts = int(time.time()) if args.now_ts is None else args.now_ts
        selection = _selection(args, candidates, effective_policy, audit_roles=audit_roles)
        if selection is not None:
            candidates = selection['selected_profiles']
        options = _allocate_options(
            args, view, audit_roles, selection, effective_policy=effective_policy)
        controls = resolve_effective_pool_model_controls(view['effective'])
        excluded = view['effective'].get('exclude_models') or []
        if controls or excluded:
            normalized_controls = {
                pool: {key: row[key] for key in
                       ('denied_models', 'allowed_models', 'default_auto_call')}
                for pool, row in controls.items()}
            layered_policy = {'pool_model_controls': normalized_controls,
                              'exclude_models': excluded,
                              'role_model_bindings': options.get('role_model_bindings', {})}
            candidates = apply_user_selection_policy(
                candidates, layered_policy, audit_roles=audit_roles)['selected_profiles']
        prior = (normalize_prior_pool_usage(_read_json(args.prior_pool_usage))
                 if getattr(args, 'prior_pool_usage', None) is not None else {})
        if prior:
            options['prior_pool_usage'] = prior
        prefer = (selection['prefer_higher_capability'] if selection is not None
                  else view['effective'].get('ranking_preference') == 'capability_first')
        result = allocate_diverse_topology(
            candidates, exec_roles=_roles(args.exec_roles), audit_roles=audit_roles,
            now_ts=now_ts, max_credit_multiplier=args.max_credit_multiplier,
            pool_concurrency_limits=options.pop('pool_concurrency_limits', None),
            prior_tainted_families=frozenset(_roles(args.prior_tainted)),
            prefer_higher_capability=prefer, **options)
    except LayeredConfigError as error:
        _emit_json({'status': 'invalid_config', 'code': error.code,
                    'message': str(error)}, args.output)
        return 2
    except SelectionPolicyError as error:
        return _policy_error(args, error)
    except AllocationHoldError as error:
        _emit_json({'status': 'hold', 'code': error.code, 'message': str(error),
                    'quorum': quorum}, args.output)
        return 1
    output = {'status': 'allocated', 'allocation': result, 'quorum': quorum}
    if selection is not None:
        output.update(selection_policy_digest=selection['selection_policy_digest'],
                      deselected_profiles=selection['deselected_profiles'])
    _emit_json(output, args.output)
    return 0


_PROJECTION_INPUT_FIELDS = frozenset({
    'project_id', 'recorded_at', 'capabilities', 'roadmap_items', 'doc_refs',
    'active_pins', 'staged_successors', 'pool_states', 'watchdog_invocations',
    'open_blockers',
})


def _project_status_root(args):
    return _resolve_cli_root(getattr(args, 'project_root', None))


def _validated_projection_input(path):
    payload = _read_json(path)
    if not isinstance(payload, Mapping):
        raise DocGovernanceError('invalid_projection_input')
    if any(key not in _PROJECTION_INPUT_FIELDS for key in payload):
        raise DocGovernanceError('invalid_projection_input')
    return payload


def _project_status(args):
    try:
        root = _project_status_root(args)
        payload = _validated_projection_input(args.input)
        config_view = get_effective_audit_quorum(root)
        projection = project_collaboration_and_roadmap_status(
            **payload, config_view=config_view)
    except LayeredConfigError as error:
        _emit_json({'status': 'invalid_config', 'code': error.code,
                    'message': str(error)})
        return 2
    except DocGovernanceError as error:
        _emit_json({'status': 'rejected', 'code': error.code,
                    'message': str(error)})
        return 2
    markdown = render_markdown_status_projection(projection)
    text = _json_text(projection)
    if args.output_json is not None:
        args.output_json.write_text(text + '\n', encoding='utf-8')
    if args.output_md is not None:
        args.output_md.write_text(markdown, encoding='utf-8')
    if args.format in ('json', 'both'):
        print(text)
    if args.format in ('markdown', 'both'):
        print(markdown, end='')
    return 0


def _watched_exec_repo_root(cwd) -> Path | None:
    try:
        base = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
        candidate = git_root(base) or base
        runtime_dir = resolve_project_runtime_dir(candidate)
    except (OSError, ValueError):
        return None
    if not ((candidate / '.git').exists() or runtime_dir.is_dir()):
        return None
    if not runtime_dir.is_dir():
        return None
    return candidate


def _maybe_record_watched_telemetry(repo_root: Path, result: Mapping,
                                    code: int, started_at: float,
                                    *, task_title: str | None = None) -> None:
    status = str(result.get('status') or '')
    try:
        record_dispatch_telemetry(
            repo_root, pool='local-exec', model='watched-exec', role='WATCHED-EXEC',
            ok=(code == 0), semantic_state='ok' if code == 0 else str(status or 'failed'),
            error_code=None if code == 0 else str(status or f'exit_{code}'),
            timed_out=status in ('wall_timed_out', 'idle_stalled'),
            cancelled=status in ('cancelled', 'canceled'), task_terminal=True,
            now_ts=started_at,
            duration_ms=round(float(result.get('elapsed_sec') or 0.0) * 1000.0, 1),
            dispatch_id=(
                f"watched-{hashlib.sha256(f'{started_at}|{time.time_ns()}|{code}'.encode()).hexdigest()[:16]}"
            ),
            attempt_index=1,
            project_id=resolve_telemetry_project_id(repo_root),
            source_kind='watched_exec', task_title=task_title,
        )
    except (OSError, ValueError):
        return


def _watched_exec(args):
    try:
        if getattr(args, 'backend_pool', None) is not None or has_cli_pool_gate_input(args):
            effective_policy = load_effective_selection_policy(args)
            if effective_policy is not None:
                require_pool_dispatch_allowed(args.backend_pool, effective_policy)
    except SelectionPolicyError as error:
        return _policy_error(args, error)
    except PoolGateBlockedError as err:
        _emit_json({'status': 'blocked_by_pool_gate', 'code': err.code,
                    'backend_pool_id': err.backend_pool_id, 'reason': err.reason, 'returncode': 2})
        return 2
    command = list(args.cmd)
    if command and command[0] == '--':
        command.pop(0)
    if not command:
        raise ValueError('watched-exec requires a command')
    use_isolated = args.cwd is None and not args.no_scratch_cwd
    repo_root = _watched_exec_repo_root(args.cwd) if not use_isolated else None
    started_at = time.time()
    result = run_watched_headless_subprocess(
        command, idle_timeout_sec=args.idle_timeout, wall_timeout_sec=args.wall_timeout,
        cwd=args.cwd, use_isolated_scratch_cwd=use_isolated,
        protected_paths=args.protected_path, completion_artifact_path=args.completion_artifact,
        liveness_mode=args.liveness_mode,
    )
    stdout, stderr = result.pop('stdout_bytes'), result.pop('stderr_bytes')
    result.update(stdout=stdout.decode('utf-8', errors='replace'),
                  stderr=stderr.decode('utf-8', errors='replace'),
                  stdout_sha256=hashlib.sha256(stdout).hexdigest())
    code = 0 if result['status'] == 'completed' and result['returncode'] == 0 else 1
    if repo_root is not None:
        task_title = sanitize_semantic_title(
            f"watched-exec: {Path(command[0]).name}")
        _maybe_record_watched_telemetry(
            repo_root, result, code, started_at, task_title=task_title)
    _emit_json(result)
    return code


def _audit_wave_contract_ref(artifact_id: str, char: str) -> dict:
    return {'artifact_id': artifact_id, 'sha256': char * 64}


def _build_audit_wave_orchestrator(root: Path) -> BusinessDagOrchestrator:
    cfg = load_effective_config(root)['effective']
    max_parallel = int(cfg.get('global_max_parallel') or 4)
    ref = _audit_wave_contract_ref
    workflow = {
        'schema': 'stage-contracts/1',
        'workflow_id': 'audit-wave',
        'revision': 1,
        'workflow_bindings': {'audit-wave-slot': 'audit-wave-role'},
        'coverage_requirements': [{
            'coverage_id': 'audit-wave-coverage',
            'contract_ref': ref('audit-wave-coverage', 'a'),
            'required_stage_ids': ['audit-wave'],
        }],
        'stages': [{
            'id': 'audit-wave',
            'slot': 'audit-wave-slot',
            'depends_on': [],
            'input_contract_refs': [ref('audit-wave-input', 'b')],
            'output_contract_refs': [ref('audit-wave-output', 'c')],
            'coverage_ids': ['audit-wave-coverage'],
        }],
    }
    roles = {
        'audit-wave-role': {
            'contract_ref': ref('audit-wave-role', 'd'),
            'profile_ref': ref('audit-wave-profile', 'e'),
            'requires': [],
            'independent_from': [],
        }
    }
    stage_specs = {
        'audit-wave': {
            'task_trait': 'domain_module',
            'write_set': ['audit-wave/sentinel.txt'],
            'worktree_id': 'audit-wave',
            'input_digest': 'audit-wave',
            'policy_digest': 'audit-wave',
            'worktree_root': str(root),
        }
    }
    return BusinessDagOrchestrator(
        workflow, roles, stage_specs,
        pool_tracker=AdaptivePoolConcurrencyTracker(default_limit=max_parallel),
        global_max_parallel=max_parallel,
    )


def _audit_wave(args) -> int:
    try:
        root, packages = _parse_audit_wave_spec(args)
        orchestrator = _build_audit_wave_orchestrator(root)
        if 'wave_output_path' in inspect.signature(run_audit_wave).parameters:
            result = run_audit_wave(orchestrator, packages, wave_output_path=args.output)
        else:
            result = run_audit_wave(orchestrator, packages)
    except (OSError, ValueError, TypeError, LayeredConfigError, OrchestrationError) as error:
        code = getattr(error, 'code', None) or str(error) or 'audit_wave_preflight_failed'
        _emit_json({'status': 'rejected', 'code': code, 'message': str(error)})
        return 2
    packages_list = result.get('packages')
    is_completed = (
        result.get('status') == 'completed'
        or (
            not result.get('deferred')
            and isinstance(packages_list, list)
            and bool(packages_list)
            and all(isinstance(pkg, dict) and pkg.get('status') == 'completed'
                    for pkg in packages_list)
        )
    )
    if 'status' not in result:
        result = {**result, 'status': 'completed' if is_completed else 'deferred'}
    if args.output is not None:
        _atomic_write_new_json(args.output, result)
    _emit_json(result)
    return 0 if is_completed else 1


def execute_product_subcommand(args) -> int:
    if args.command == 'session':
        return execute_session_subcommand(args)
    if args.command == 'plan-review':
        return execute_plan_review_subcommand(args)
    if args.command in MOBILE_COMMANDS:
        return execute_mobile_subcommand(args)
    if args.command in EXTENSION_COMMANDS:
        return execute_extension_subcommand(args)
    handlers = {'analytics': _analytics, 'discover': _discover, 'allocate': _allocate,
                'pool-gate': execute_pool_gate_subcommand, 'project-status': _project_status,
                'watched-exec': _watched_exec, 'docs': execute_docs_subcommand,
                'dispatch': execute_dispatch_subcommand, 'audit-wave': _audit_wave,
                'gc': execute_gc_subcommand,
                'import-sources': execute_import_subcommand,
                'inbox': execute_inbox_subcommand,
                'patch-apply-exec': _execute_patch_apply_exec,
                'acp-exec': _execute_acp_exec}
    return handlers[args.command](args)
