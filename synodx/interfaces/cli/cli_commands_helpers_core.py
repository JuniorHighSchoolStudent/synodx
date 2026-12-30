"""Extracted submodule ``cli_commands_helpers_core`` from ``cli_commands.py``."""

import inspect
import json
import sys
import time
from synodx.orchestration.dispatch.acp_exec_bridge import (
    load_prompt_text,
    run_acp_model_probe,
    run_acp_turn,
)
from synodx.interfaces.cli.cli_mobile_commands import MOBILE_COMMANDS
from synodx.interfaces.cli.cli_pool_gate_commands import load_effective_selection_policy
from synodx.interfaces.cli.cli_product_extensions import EXTENSION_COMMANDS
from synodx.policy.quorum.dispatch_quorum import allocate_audit_seats
from synodx.telemetry.watchdog.headless_subprocess_watchdog import make_watched_probe_driver
from synodx.interfaces.cli.cli_exec_and_wave_spec import (
    _acp_exec_env_policy,
    _acp_result_exit,
    _emit_acp_policy_error,
)
from synodx.interfaces.cli.cli_json_and_parsers import _emit_json, _read_json, _roles
from synodx.runtime.discovery.live_capability_scanner import AdaptivePoolConcurrencyTracker
from synodx.runtime.discovery.runtime_environment_discovery import (
    discover_user_environment,
    inspect_environment_readiness,
)
from synodx.policy.routing.user_selection_policy import (
    SelectionPolicyError,
    apply_user_selection_policy,
    normalize_pool_usage_weights,
    normalize_prior_pool_usage,
)


PRODUCT_COMMANDS = ('discover', 'allocate', 'pool-gate', 'project-status', 'watched-exec', 'docs', *EXTENSION_COMMANDS, *MOBILE_COMMANDS, 'dispatch', 'audit-wave', 'gc', 'import-sources', 'inbox', 'session', 'plan-review', 'analytics', 'patch-apply-exec', 'acp-exec', 'lookback')


from synodx.policy.allocator.allocator_shortage_policy import P1_OBJECTIVE_POLICY_KEYS

_P1_ALLOCATION_KEYS = P1_OBJECTIVE_POLICY_KEYS
_ALLOWED_ACP_EXEC_VALUE_ERRORS = frozenset({
    'invalid_readonly_budget_limit',
    'invalid_cancel_drain_timeout',
    'invalid_permission_policy',
})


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
    budget_kw = {}
    if getattr(args, 'max_readonly_tool_calls', None) is not None:
        budget_kw['max_readonly_tool_calls'] = args.max_readonly_tool_calls
    if getattr(args, 'max_readonly_return_bytes', None) is not None:
        budget_kw['max_readonly_return_bytes'] = args.max_readonly_return_bytes
    try:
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
            **budget_kw,
        )
    except ValueError as exc:
        code = str(exc).strip()
        return _emit_acp_policy_error(
            code if code in _ALLOWED_ACP_EXEC_VALUE_ERRORS else 'invalid_acp_exec_argument',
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
