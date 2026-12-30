"""Command handlers for capability discovery and project operations."""

import hashlib
import inspect
import time
from collections.abc import Mapping
from pathlib import Path
from synodx.orchestration.dispatch.business_dag_orchestrator import (
    BusinessDagOrchestrator,
    OrchestrationError,
)
from synodx.interfaces.cli.cli_docs_commands import execute_docs_subcommand
from synodx.interfaces.cli.cli_gc_commands import execute_gc_subcommand
from synodx.interfaces.cli.cli_import_commands import execute_import_subcommand
from synodx.interfaces.cli.cli_inbox_commands import execute_inbox_subcommand
from synodx.interfaces.cli.cli_lookback_commands import execute_lookback_command
from synodx.interfaces.cli.cli_mobile_commands import MOBILE_COMMANDS, execute_mobile_subcommand
from synodx.interfaces.cli.cli_plan_review_commands import execute_plan_review_subcommand
from synodx.interfaces.cli.cli_pool_gate_commands import (
    execute_pool_gate_subcommand,
    has_cli_pool_gate_input,
    load_effective_selection_policy,
)
from synodx.interfaces.cli.cli_product_extensions import (
    EXTENSION_COMMANDS,
    execute_extension_subcommand,
)
from synodx.interfaces.cli.cli_session_commands import execute_session_subcommand
from synodx.interfaces.governance.collaboration_doc_governance import DocGovernanceError
from synodx.interfaces.governance.collaboration_status_projector import (
    project_collaboration_and_roadmap_status,
    render_markdown_status_projection,
)
from synodx.storage.analytics.dispatch_analytics import (
    record_dispatch_telemetry,
    resolve_telemetry_project_id,
    sanitize_semantic_title,
)
from synodx.interfaces.cli.dispatch_audit_wave import run_audit_wave
from synodx.interfaces.cli.dispatch_command import execute_dispatch_subcommand
from synodx.interfaces.governance.governed_doc_lifecycle import get_effective_audit_quorum
from synodx.telemetry.watchdog.headless_subprocess_watchdog import run_watched_headless_subprocess
from synodx.interfaces.cli.cli_analytics_report import _analytics
from synodx.interfaces.cli.cli_exec_and_wave_spec import (
    _atomic_write_new_json,
    _execute_patch_apply_exec,
    _parse_audit_wave_spec,
)
from synodx.interfaces.cli.cli_json_and_parsers import _emit_json, _json_text
from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
from synodx.runtime.discovery.live_capability_scanner import AdaptivePoolConcurrencyTracker
from synodx.runtime.paths import git_root, resolve_project_runtime_dir
from synodx.policy.routing.pool_gate_policy import (
    PoolGateBlockedError,
    require_pool_dispatch_allowed,
)
from synodx.policy.routing.user_selection_policy import SelectionPolicyError

from synodx.interfaces.cli.cli_commands_helpers_core import (
    _discover,
    _execute_acp_exec,
    _policy_error,
    PRODUCT_COMMANDS,
)
from synodx.interfaces.cli.cli_commands_helpers_ext import (
    _allocate,
    _project_status_root,
    _validated_projection_input,
)

from synodx.interfaces.cli.cli_self_host_status import (
    build_live_self_host_status,
    render_self_host_status_markdown,
)
from synodx.interfaces.cli import (
    cli_commands_helpers_core as _cli_commands_helpers_core,
    cli_commands_helpers_ext as _cli_commands_helpers_ext,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _emit_status_outputs(args, payload: Mapping, markdown: str) -> int:
    text = _json_text(payload)
    if args.output_json is not None:
        args.output_json.write_text(text + '\n', encoding='utf-8')
    if args.output_md is not None:
        args.output_md.write_text(markdown, encoding='utf-8')
    if args.format in ('json', 'both'):
        print(text)
    if args.format in ('markdown', 'both'):
        print(markdown, end='')
    return 0


def _project_status(args):
    try:
        root = _project_status_root(args)
        if getattr(args, 'input', None) is None:
            live = build_live_self_host_status(
                root, sync=bool(getattr(args, 'sync', False)))
            return _emit_status_outputs(
                args, live, render_self_host_status_markdown(live))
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
    return _emit_status_outputs(args, projection, markdown)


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
                'acp-exec': _execute_acp_exec,
                'lookback': execute_lookback_command}
    return handlers[args.command](args)


from synodx.interfaces.cli.cli_analytics_bootstrap import (
    _analytics_bootstrap_emit,
    _analytics_bootstrap_error,
    _analytics_bootstrap_ingest,
    _analytics_bootstrap_summary,
    _analytics_eval_failure,
    _analytics_eval_holdout,
    _analytics_eval_options,
    _analytics_l2_rollback,
    _analytics_l2_trial,
    _analytics_lessons,
)
from synodx.interfaces.cli.cli_analytics_report import (
    _analytics_project_id,
    _analytics_report,
    _analytics_slice_map,
    _analytics_validate_args,
)
from synodx.interfaces.cli.cli_exec_and_wave_spec import (
    _AUDIT_WAVE_PATH_KEYS,
    _AUDIT_WAVE_PKG_KEYS,
    _AUDIT_WAVE_REQ_KEYS,
    _AUDIT_WAVE_REQUIRED_REQ_KEYS,
    _AUDIT_WAVE_TOP_KEYS,
    _acp_env_assignments,
    _build_audit_wave_request,
    _patch_apply_exec_error,
)
from synodx.interfaces.cli.cli_json_and_parsers import (
    _json_default,
    _register_acp_exec,
    _register_allocate,
    _register_analytics,
    _register_audit_wave,
    _register_discover,
    _register_patch_apply_exec,
    _register_selection,
    _register_status,
    _register_watched,
    register_product_subcommands,
)


install_facade_bridge(__name__, (_cli_commands_helpers_core, _cli_commands_helpers_ext))
