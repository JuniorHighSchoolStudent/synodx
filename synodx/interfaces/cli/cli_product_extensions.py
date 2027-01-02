"""Product CLI extensions: layered config, onboarding, dashboard, and MCP."""
import json
import sys
from pathlib import Path

from synodx.interfaces.dashboard.dashboard_self_recovery import (
    SELF_RECOVERY_RESTART_EXIT_CODE,
    run_dashboard_supervisor,
    should_run_supervisor,
)
from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server, serve_dashboard
from synodx.interfaces.dashboard.dashboard_service_manager import get_dashboard_service_status, start_dashboard_service, stop_dashboard_service
from synodx.interfaces.dashboard.dashboard_snapshot_service import build_dashboard_snapshot
from synodx.policy.lifecycle.device_pairing_policy import default_device_ledger_path
from synodx.policy.config.config_impact_analysis import build_config_impact_analysis
from synodx.policy.config.layered_config_manager import LayeredConfigError, apply_config_patch, attach_preview_allocation, load_effective_config, preview_config_patch
from synodx.storage.analytics.dispatch_analytics import load_dispatch_telemetry, resolve_local_pricing_context, resolve_telemetry_project_id
from synodx.interfaces.remote.mcp_gateway import serve_gateway
from synodx.interfaces.remote.mcp_release import manage_release
from synodx.interfaces.remote.mobile_quick_connect import build_quick_connect_bundle
from synodx.orchestration.projects.project_external_onboarder import ExternalOnboardingError, inspect_external_project, onboard_external_project

EXTENSION_COMMANDS = ('config', 'onboard', 'dashboard', 'mcp')
_CONFIG_ERRORS = (LayeredConfigError, ExternalOnboardingError, ValueError)


def _add_project_paths(parser, *, port=False, candidates=False, output=False, positional='target_root'):
    if positional == 'dashboard_args':
        parser.add_argument('dashboard_args', nargs='*', default=())
    else:
        parser.add_argument('target_root', type=Path, nargs='?', default=None)
    parser.add_argument('--project', type=Path, default=None)
    if port:
        parser.add_argument('--port', type=int, default=None)
    parser.add_argument('--global-config', type=Path, default=None)
    parser.add_argument('--project-config', type=Path, default=None)
    if candidates:
        parser.add_argument('--candidates', type=Path, default=None)
    if output:
        parser.add_argument('--output', type=Path, default=None)


def _add_patch_args(parser):
    parser.add_argument('--scope', choices=('project', 'global'), default='project')
    parser.add_argument('--patch-json', '--set-json', dest='patch_json', type=str, default=None)
    parser.add_argument('--patch-file', type=Path, default=None)
    parser.add_argument('--candidates', type=Path, default=None)
    parser.add_argument('--expected-sha256', type=str, default=None)
    parser.add_argument('--owner-proof', type=Path, default=None)
    parser.add_argument('--no-cas', action='store_true')


def _register_config(commands):
    actions = commands.add_parser('config').add_subparsers(dest='config_action', required=True)
    _add_project_paths(actions.add_parser('show'), output=True)
    for name in ('preview', 'set'):
        sub = actions.add_parser(name)
        _add_project_paths(sub, output=True)
        _add_patch_args(sub)
        if name == 'preview':
            sub.add_argument('--impact', action='store_true')


def _register_onboard(commands):
    command = commands.add_parser('onboard')
    command.add_argument('target_root', type=Path, nargs='?', default=None)
    command.add_argument('--project', type=Path, default=None)
    command.add_argument('--port', type=int, default=None)
    command.add_argument('--mode', choices=('observe', 'active'), default='observe')
    command.add_argument('--project-id', type=str, default=None)
    command.add_argument('--state-dir', type=Path, default=None)
    command.add_argument('--owner-proof', type=Path, default=None)
    command.add_argument('--output', type=Path, default=None)
    for flag in ('--serve', '--foreground', '--inspect-only', '--force', '--strict-new', '--no-open'):
        command.add_argument(flag, action='store_true')


def _register_dashboard(commands):
    command = commands.add_parser('dashboard')
    _add_project_paths(command, port=True, candidates=True, output=True, positional='dashboard_args')
    flags = (
        '--dump-snapshot', '--doc-audit', '--no-open', '--strict-port',
        '--foreground', '--once', '--quick-connect', '--remote', '--no-auto-reload',
    )
    for flag in flags:
        command.add_argument(flag, action='store_true')


def _register_mcp(commands):
    command = commands.add_parser('mcp')
    _add_project_paths(command)
    command.add_argument('--release', choices=('status', 'publish', 'rollback'))
    command.add_argument('--expect-generation', type=int)


def register_extension_subcommands(commands):
    _register_config(commands)
    _register_onboard(commands)
    _register_dashboard(commands)
    _register_mcp(commands)


def _json_default(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(f'Object of type {type(value).__name__} is not JSON serializable')


def _emit(value, output):
    text = json.dumps(value, ensure_ascii=False, indent=2, default=_json_default) + '\n'
    if output is not None:
        Path(output).write_text(text, encoding='utf-8')
    print(text, end='')


def _fail(error, output):
    code = getattr(error, 'code', 'invalid_argument')
    _emit({'ok': False, 'code': code, 'message': str(error)}, output)
    return 2


def _read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def _patch_document(args):
    inline, file_path = args.patch_json, args.patch_file
    if (inline is None) == (file_path is None):
        raise ValueError('config_patch_required')
    payload = json.loads(inline) if inline is not None else _read_json(file_path)
    if not isinstance(payload, dict):
        raise ValueError('config_patch_not_object')
    return payload


def _candidate_rows(path):
    if path is None:
        return None
    data = _read_json(path)
    if isinstance(data, dict):
        data = data.get('candidates', [])
    if not isinstance(data, list):
        raise ValueError('candidates_invalid')
    return data


def _config_paths(args):
    return {'global_config_path': args.global_config, 'project_config_path': args.project_config}


def _project_root(args) -> Path:
    return args.project if args.project is not None else (
        args.target_root if getattr(args, 'target_root', None) is not None else Path('.'))


def _config_payload(args):
    root = _project_root(args)
    paths = _config_paths(args)
    if args.config_action == 'show':
        return load_effective_config(root, **paths)
    patch = _patch_document(args)
    if args.config_action == 'preview':
        cands = _candidate_rows(args.candidates)
        preview = preview_config_patch(
            root, patch, target_scope=args.scope, candidates=cands, **paths)
        if getattr(args, 'impact', False):
            current = load_effective_config(root, **paths)
            base_alloc = (attach_preview_allocation(
                {'selection_policy': current['selection_policy'],
                 'next_effective': current['effective']}, cands).get('allocation_preview')
                if cands is not None else None)
            pricing_ctx = resolve_local_pricing_context(
                root, effective=preview['next_effective'], **paths)
            records, _corrupt = load_dispatch_telemetry(
                root, window_days=30, project_id=resolve_telemetry_project_id(root))
            preview['impact_analysis'] = build_config_impact_analysis(
                current['effective'], preview['next_effective'],
                base_allocation=base_alloc,
                next_allocation=preview.get('allocation_preview'),
                candidates=cands, telemetry_records=records,
                pricing_context=pricing_ctx)
        return preview
    if args.config_action == 'set':
        owner_proof = _read_json(args.owner_proof) if getattr(args, 'owner_proof', None) is not None else None
        return apply_config_patch(
            root, patch, target_scope=args.scope, expected_sha256=args.expected_sha256,
            require_cas=not args.no_cas, owner_proof=owner_proof, **paths)
    raise ValueError('unknown_config_action')


def _onboard_payload(args, root):
    if args.inspect_only:
        return inspect_external_project(root)
    owner_proof = _read_json(args.owner_proof) if getattr(args, 'owner_proof', None) is not None else None
    return onboard_external_project(
        root, mode=args.mode, project_id=args.project_id, state_dir=args.state_dir,
        force_update=args.force, dashboard_port=args.port, reuse_existing=not args.strict_new,
        owner_proof=owner_proof)


def _parse_dashboard_invocation(args) -> tuple[str, Path]:
    tokens = list(getattr(args, 'dashboard_args', ()) or ())
    action, pos_root = 'start', None
    for tok in tokens:
        named = tok in ('start', 'status', 'stop')
        if named and action == 'start' and pos_root is None and not (Path(tok).is_dir() and args.dump_snapshot):
            action = tok
        elif named and pos_root is not None:
            action = tok
        elif pos_root is None:
            pos_root = Path(tok)
        else:
            raise ValueError('unexpected_dashboard_argument')
    root = args.project if args.project is not None else (pos_root if pos_root is not None else Path('.'))
    return action, root

def _dashboard_payload(args):
    _action, root = _parse_dashboard_invocation(args)
    return build_dashboard_snapshot(
        root, global_config_path=args.global_config,
        project_config_path=args.project_config, candidates_path=args.candidates,
        run_doc_audit=args.doc_audit)

def _extension_payload(args):
    if args.command == 'config':
        return _config_payload(args)
    raise ValueError('unknown_extension_command')

def _dashboard_runtime(args, root):
    effective = load_effective_config(root, **_config_paths(args))['effective']
    port = args.port if args.port is not None else effective['dashboard_port']
    return port, effective['project_id']

def _with_quick_connect(args, payload, root, port):
    if not getattr(args, 'quick_connect', False):
        return payload
    stamped = dict(payload)
    stamped['quick_connect'] = build_quick_connect_bundle(
        default_device_ledger_path(root), port=int(port), include_ansi=False)
    return stamped

def _remote_kwargs(args):
    if not getattr(args, 'remote', False):
        return {}
    return {'bind_host': '0.0.0.0', 'enable_device_pairing': True, 'allow_lan_pairing': True}

def _serve_dashboard_foreground(args, root):
    port, project_id = _dashboard_runtime(args, root)
    if getattr(args, 'quick_connect', False) and int(port or 0) > 0:
        body = {'ok': True, 'mode': 'foreground', 'port': int(port)}
        _emit(_with_quick_connect(args, body, root, port), args.output)
    if not getattr(args, 'no_auto_reload', False) and should_run_supervisor():
        child_args = [tok for tok in sys.argv[1:] if tok != '--quick-connect']
        if '--foreground' not in child_args:
            child_args.append('--foreground')
        return run_dashboard_supervisor([sys.executable, '-B', '-m', 'synodx', *child_args])
    binding = serve_dashboard(
        root, port, open_browser=not args.no_open, project_id=project_id,
        strict_port=args.strict_port, global_config_path=args.global_config,
        project_config_path=args.project_config, candidates_path=args.candidates,
        enable_self_recovery=False if getattr(args, 'no_auto_reload', False) else None,
        **_remote_kwargs(args))
    return SELF_RECOVERY_RESTART_EXIT_CODE if binding.get('self_recovery_restart') else 0

def _start_detached_dashboard(args, root):
    port, project_id = _dashboard_runtime(args, root)
    svc = start_dashboard_service(
        root, port, open_browser=not args.no_open, project_id=project_id,
        global_config_path=args.global_config, project_config_path=args.project_config,
        candidates_path=args.candidates, remote=bool(getattr(args, 'remote', False)))
    bound = svc.get('port') or port
    _emit(_with_quick_connect(args, svc, root, bound), args.output)
    return 0

def _run_dashboard(args):
    if args.dump_snapshot:
        _emit(_dashboard_payload(args), getattr(args, 'output', None))
        return 0
    action, root = _parse_dashboard_invocation(args)
    if action == 'status':
        _emit(get_dashboard_service_status(root, port=args.port), args.output)
        return 0
    if action == 'stop':
        _emit(stop_dashboard_service(port=args.port), args.output)
        return 0
    if getattr(args, 'once', False):
        port, _project_id = _dashboard_runtime(args, root)
        server, _token = make_dashboard_server(root, port, global_config_path=args.global_config, project_config_path=args.project_config, candidates_path=args.candidates, **_remote_kwargs(args))
        try:
            actual = int(server.server_port)
            _emit(_with_quick_connect(args, {'ok': True, 'mode': 'once', 'port': actual}, root, actual), args.output)
        finally:
            server.server_close()
        return 0
    if args.foreground:
        return _serve_dashboard_foreground(args, root)
    return _start_detached_dashboard(args, root)

def _run_onboard(args):
    root = _project_root(args)
    payload = _onboard_payload(args, root)
    output = getattr(args, 'output', None)
    if not args.serve or args.inspect_only:
        _emit(payload, output)
        return 0
    if args.foreground:
        _emit(payload, output)
        serve_dashboard(
            root, payload['dashboard_binding']['port'], open_browser=not args.no_open,
            project_id=payload['project_id'])
        return 0
    svc = start_dashboard_service(
        root, payload['dashboard_binding']['port'], open_browser=not args.no_open,
        project_id=payload['project_id'], remote=bool(getattr(args, 'remote', False)))
    payload['dashboard_service'] = svc
    payload['dashboard_binding'] = svc['dashboard_binding']
    _emit(payload, output)
    return 0


def execute_extension_subcommand(args) -> int:
    try:
        if args.command == 'mcp':
            if args.release:
                _emit(manage_release(args.release, args.expect_generation), None)
                return 0
            if args.expect_generation is not None:
                raise ValueError('release_action_required')
            return serve_gateway(_project_root(args), **_config_paths(args))
        if args.command == 'dashboard':
            return _run_dashboard(args)
        if args.command == 'onboard':
            return _run_onboard(args)
        _emit(_extension_payload(args), getattr(args, 'output', None))
    except _CONFIG_ERRORS as error:
        return _fail(error, getattr(args, 'output', None))
    return 0
