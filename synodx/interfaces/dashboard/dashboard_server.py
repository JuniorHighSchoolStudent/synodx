"""Loopback HTTP and event stream for the dashboard."""

from __future__ import annotations

import json
import os
import secrets
import threading
import urllib.request
import webbrowser
from http.server import ThreadingHTTPServer
from pathlib import Path
from synodx.interfaces.dashboard.dashboard_scheduler_routes import live_revision
from synodx.orchestration.scheduler.unified_scheduler_hub import HubBridgeProxy, UnifiedSchedulerHub
from synodx.policy.lifecycle.device_pairing_policy import enforce_network_bind_guard
from synodx.storage.ledgers.event_stream_cursor import EventCursorBuffer
from synodx.storage.ledgers.persistent_event_cursor_stream import PersistentEventCursorStream
from synodx.policy.config.layered_config_manager import (
    default_project_config_path,
    load_effective_config,
)
from synodx.orchestration.projects.onboarded_project_registry import (
    build_dashboard_binding,
    list_registered_projects,
    register_onboarded_project,
)
from synodx.telemetry.watchdog.process_tree_stop_proof import issue_bound_stop_proof
from synodx.telemetry.gc.runtime_gc_executor import maybe_auto_gc_on_terminal
from synodx.telemetry.watchdog.watchdog_runtime_telemetry import reap_stale_active_processes

from synodx.interfaces.dashboard.dashboard_self_recovery import (
    attach_self_recovery_watcher,
    is_self_recovery_worker,
)
from synodx.interfaces.dashboard.dashboard_server_helpers import (
    _DashboardHandler,
    _DashboardServer,
    MAX_JSON_BODY_BYTES,
)

from synodx.interfaces.dashboard import (
    dashboard_server_helpers as _dashboard_server_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _publish_server_event(server, event_type, payload):
    state = server.coop_state
    rev = str(state['version'])
    state['cursor_buffer'].append_event(event_type, dict(payload), state_revision=rev)
    p_stream = state.get('persistent_event_stream')
    if p_stream is not None and not state.get('closed'):
        p_stream.append_event(event_type, dict(payload), state_revision=rev)
    with state['changed']:
        state['version'] += 1
        state['changed'].notify_all()


def _auto_gc_cycle(server, project_root: Path) -> dict:
    """One background sweep; the summary is always recorded for the dashboard."""
    try:
        reap = reap_stale_active_processes(project_root=project_root)
        if reap.get('reaped_count'):
            _publish_server_event(server, 'watchdog_orphan_reap', reap)
    except Exception:
        pass
    options = server._state.get('snapshot_options') or {}
    config = load_effective_config(project_root, global_config_path=options.get('global_config_path'),
                                   project_config_path=options.get('project_config_path'))
    policy = config['effective'].get('runtime_gc_policy')
    result = maybe_auto_gc_on_terminal(project_root, policy=policy)
    receipt = result.get('receipt') or {}
    summary = {'triggered': bool(result.get('triggered')), 'reason': result.get('reason'),
               'deleted_count': receipt.get('deleted_count', 0),
               'freed_bytes': receipt.get('freed_bytes', 0)}
    if summary['triggered']:
        _publish_server_event(server, 'runtime_auto_gc', summary)
    server._state['last_auto_gc'] = summary
    return summary


def start_periodic_auto_gc(server, project_root: Path, *,
                           interval_sec: float = 300.0) -> threading.Event:
    """Daemon sweep loop; `stop_event.set()` drains the thread without leaking it."""
    stop_event = threading.Event()
    server._state = server.coop_state
    server._auto_gc_stop = stop_event

    def _loop():
        while not stop_event.wait(max(0.05, float(interval_sec))):
            try:
                _auto_gc_cycle(server, Path(project_root))
            except Exception as error:  # the daemon must never die silently
                code = getattr(error, 'code', type(error).__name__)
                summary = {'triggered': False, 'reason': f'auto_gc_error:{code}',
                           'error': str(error)}
                _publish_server_event(server, 'runtime_auto_gc', summary)
                server._state['last_auto_gc'] = summary

    thread = threading.Thread(target=_loop, daemon=True, name='coop-auto-gc')
    server._auto_gc_thread = thread
    thread.start()
    return stop_event


def _resolve_ui_mode(ui_mode: str | None) -> str:
    """Resolve the dashboard UI track from explicit argument, env, or default."""
    chosen = ui_mode if ui_mode is not None else (os.environ.get('SYNODX_DASHBOARD_UI') or 'next')
    if chosen != 'next':
        raise ValueError('invalid_ui_mode')
    return chosen


def make_dashboard_server(project_root: Path, port: int = 8765, *, global_config_path: Path | None = None, project_config_path: Path | None = None, candidates_path: Path | None = None, status_projection_path: Path | None = None, session_token: str | None = None, registry_path: Path | None = None, control_token: str | None = None, bind_host: str = '127.0.0.1', enable_device_pairing: bool = False, secure_transport: bool = False, device_ledger_path: Path | None = None, allow_lan_pairing: bool = False, auto_start_task_bridge: bool = False, turn_executor_fn=None, ui_mode: str | None = None, static_dir: Path | None = None) -> tuple[ThreadingHTTPServer, str]:
    enforce_network_bind_guard(bind_host, pairing_enabled=enable_device_pairing, secure_transport=secure_transport, allow_lan_pairing=allow_lan_pairing)
    token = secrets.token_urlsafe(24) if session_token is None else session_token
    if control_token is None:
        control_token = os.environ.get('SYNODX_SERVICE_CONTROL_TOKEN') or None
    config = {'global_config_path': global_config_path, 'project_config_path': project_config_path}
    options = {**config, 'candidates_path': candidates_path, 'status_projection_path': status_projection_path}
    server = _DashboardServer((bind_host, port), _DashboardHandler)
    server.state = server.coop_state = {
        'root': Path(project_root), 'token': token, 'control_token': control_token, 'config': config,
        'snapshot_options': options, 'candidates_path': candidates_path, 'registry_path': registry_path,
        'changed': threading.Condition(), 'write_lock': threading.Lock(), 'version': 0,
        'bind_host': bind_host, 'device_ledger_path': device_ledger_path,
        'cursor_buffer': EventCursorBuffer(),
        'persistent_event_stream': PersistentEventCursorStream(Path(project_root)),
        'mcp_sessions': set(),
        'enable_device_pairing': bool(enable_device_pairing), 'secure_transport': bool(secure_transport), 'allow_lan_pairing': bool(allow_lan_pairing),
        'discovery_scan_cache': {}, 'discovery_scanner': None,
        'ui_mode': _resolve_ui_mode(ui_mode),
        'static_dir': Path(static_dir) if static_dir is not None else None,
    }
    hub = UnifiedSchedulerHub(Path(project_root), registry_path=registry_path, executor_fn=turn_executor_fn,
                              event_sink=lambda et, pl: _publish_server_event(server, et, pl),
                              revision_fn=live_revision, config_paths=config,
                              stop_proof_fn=issue_bound_stop_proof,
                              session_ledger_path=server.coop_state.get('session_ledger_path'))
    server.coop_state['scheduler_hub'] = hub
    server.coop_state['task_bridge'] = HubBridgeProxy(hub, Path(project_root))
    if auto_start_task_bridge:
        hub.start()
    return server, token


def probe_coop_dashboard_api(port: int, timeout_sec: float = 0.4) -> bool:
    try:
        url = f'http://127.0.0.1:{int(port)}/manifest.webmanifest'
        with urllib.request.urlopen(url, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode('utf-8')) if resp.status == 200 else None
        return (
            isinstance(data, dict)
            and data.get('short_name') == 'SynodX'
            and data.get('id') == 'synodx-dashboard'
        )
    except (OSError, ValueError):
        return False


def _maybe_open_browser(url: str, open_browser: bool, delay_sec: float = 0.0) -> bool:
    if not open_browser or os.environ.get('SYNODX_NO_BROWSER') == '1':
        return False
    def _open():
        try:
            webbrowser.open(url)
        except Exception:
            return None
    if delay_sec > 0:
        timer = threading.Timer(delay_sec, _open)
        timer.daemon = True
        timer.start()
        return True
    _open()
    return True


def _primary_registration_defaults(resolved: Path, explicit_cfg, registry_path):
    entries = list_registered_projects(registry_path=registry_path, primary_root=resolved)
    existing = next((item for item in entries if Path(item['target_root']).resolve() == resolved), {})
    cfg_path = explicit_cfg or (Path(existing['config_path']) if existing.get('config_path') else default_project_config_path(resolved))
    try:
        from synodx.policy.config.layered_config_manager import load_effective_config
        eff_mode = str(load_effective_config(resolved, project_config_path=cfg_path)['effective'].get('mode') or 'observe')
    except Exception:
        eff_mode = 'observe'
    return cfg_path, eff_mode


def _run_dashboard_server(
    server, resolved, pid, port, cfg_for_reg, mode_for_reg, auto_gc_interval_sec,
    registry_path, open_browser, *, enable_self_recovery: bool = False,
    self_recovery_watch_root: Path | None = None, self_recovery_poll_interval_sec: float = 5.0,
):
    with server:
        stop_auto_gc = start_periodic_auto_gc(server, resolved, interval_sec=auto_gc_interval_sec)
        drift_watcher = (
            attach_self_recovery_watcher(
                server,
                watch_root=self_recovery_watch_root,
                poll_interval_sec=self_recovery_poll_interval_sec,
                publish_event_fn=_publish_server_event,
            )
            if enable_self_recovery else None
        )
        try:
            actual_port = server.server_port
            if actual_port != port:
                register_onboarded_project(pid, resolved, cfg_for_reg, mode_for_reg, actual_port, registry_path=registry_path)
            binding = build_dashboard_binding(pid, resolved, actual_port, probe_live=False)
            binding['server_running'], binding['reused_running_server'] = True, False
            print(binding['dashboard_url'], flush=True)
            binding['browser_opened'] = _maybe_open_browser(binding['dashboard_url'], open_browser, delay_sec=0.2)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            binding['self_recovery_restart'] = bool(server.coop_state.get('self_recovery_restart'))
            return binding
        finally:
            if drift_watcher is not None:
                drift_watcher.stop()
            stop_auto_gc.set()
            thread = getattr(server, '_auto_gc_thread', None)
            if thread is not None:
                thread.join()
            server.coop_state['task_bridge'].stop()


def serve_dashboard(project_root: Path, port: int = 8765, *, registry_path: Path | None = None,
                    open_browser: bool = False, project_id: str | None = None,
                    strict_port: bool = False, auto_gc_interval_sec: float = 300.0,
                    enable_self_recovery: bool | None = None,
                    self_recovery_watch_root: Path | None = None,
                    self_recovery_poll_interval_sec: float = 5.0, **kwargs) -> dict:
    kwargs['auto_start_task_bridge'] = True
    resolved = Path(project_root).resolve()
    pid = project_id.strip() if isinstance(project_id, str) and project_id.strip() else (resolved.name or 'project')
    cfg_for_reg, mode_for_reg = _primary_registration_defaults(resolved, kwargs.get('project_config_path'), registry_path)
    register_onboarded_project(pid, resolved, cfg_for_reg, mode_for_reg, port if port > 0 else 8765, registry_path=registry_path)
    if port > 0 and kwargs.get('bind_host', '127.0.0.1') == '127.0.0.1' and probe_coop_dashboard_api(port):
        binding = build_dashboard_binding(pid, resolved, port, probe_live=False)
        binding['server_running'], binding['reused_running_server'] = True, True
        print(binding['dashboard_url'], flush=True)
        binding['browser_opened'] = _maybe_open_browser(binding['dashboard_url'], open_browser)
        return binding
    try:
        server, _token = make_dashboard_server(resolved, port, registry_path=registry_path, **kwargs)
    except OSError:
        if strict_port or port == 0:
            raise
        server, _token = make_dashboard_server(resolved, 0, registry_path=registry_path, **kwargs)
    recovery_enabled = is_self_recovery_worker() if enable_self_recovery is None else bool(enable_self_recovery)
    return _run_dashboard_server(
        server, resolved, pid, port, cfg_for_reg, mode_for_reg, auto_gc_interval_sec,
        registry_path, open_browser,
        enable_self_recovery=recovery_enabled,
        self_recovery_watch_root=self_recovery_watch_root,
        self_recovery_poll_interval_sec=self_recovery_poll_interval_sec,
    )


install_facade_bridge(__name__, (_dashboard_server_helpers,))
