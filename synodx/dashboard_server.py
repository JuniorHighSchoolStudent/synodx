"""Loopback HTTP and event stream for the dashboard."""
from __future__ import annotations

import hmac
import json
import os
import secrets
import socket
import threading
import time
import urllib.request
import webbrowser
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .api_analytics_unified_routes import handle_analytics_unified_get
from .interfaces.api_mobile_feed_routes import handle_mobile_feed_get
from .api_projects_routes import handle_projects_and_workspace_get, handle_projects_and_workspace_post
from .api_trace_unified_routes import handle_trace_unified_get
from .dashboard_archify_bridge import build_archify_workflow_spec, discover_archify_renderer, render_archify_workflow_html
from .dashboard_control_center_routes import handle_control_center_get, handle_control_center_post
from .dashboard_mobile_routes import authorize_config, authorize_read, handle_mobile_get, handle_mobile_post, is_direct_loopback_request, is_tunnel_active, publish_cursor
from .dashboard_preset_routes import handle_preset_get, handle_preset_post
from .dashboard_scheduler_routes import enforce_global_security_patch_owner, enforce_mode_promotion_owner, handle_scheduler_get, handle_scheduler_post, live_revision
from .dashboard_session_routes import handle_session_and_trace_get, handle_session_and_trace_post
from .unified_scheduler_hub import HubBridgeProxy, UnifiedSchedulerHub
from .dashboard_snapshot_service import apply_dashboard_config, build_dashboard_snapshot, preview_dashboard_config, send_event_stream, write_cached_snapshot
from .dashboard_ui_assets import read_dashboard_static_asset, render_dashboard_html, render_next_dashboard_html
from .device_pairing_policy import enforce_network_bind_guard
from .event_stream_cursor import EventCursorBuffer
from .layered_config_manager import default_project_config_path, load_effective_config
from .onboarded_project_registry import build_dashboard_binding, list_registered_projects, register_onboarded_project, resolve_registered_project
from .process_tree_stop_proof import issue_bound_stop_proof
from .runtime_gc_executor import maybe_auto_gc_on_terminal
from .watchdog_runtime_telemetry import reap_stale_active_processes


MAX_JSON_BODY_BYTES = 262144


class _PayloadTooLarge(ValueError):
    code = 'payload_too_large'
    status_code = 413

    def __init__(self):
        super().__init__('payload_too_large')


class _DashboardServer(ThreadingHTTPServer):
    daemon_threads = True


class _DashboardHandler(BaseHTTPRequestHandler):
    def _send(self, status, body, kind='application/json; charset=utf-8', extra=None):
        if status == 413:
            code = body.get('error', 'payload_too_large') if isinstance(body, dict) else 'payload_too_large'
            self._send_payload_too_large(code)
            return
        self._write_response(status, body, kind=kind, extra=extra)

    def _write_response(self, status, body, kind='application/json; charset=utf-8', extra=None):
        if not isinstance(body, bytes):
            def _fallback(obj):
                if isinstance(obj, (set, frozenset)):
                    return sorted(obj)
                raise TypeError(f'Object of type {type(obj).__name__} is not JSON serializable')
            body = json.dumps(body, ensure_ascii=False, default=_fallback).encode('utf-8')
        extra_headers = tuple(extra or ())
        has_cache_control = any(str(key).lower() == 'cache-control' for key, _ in extra_headers)
        self.send_response(status)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(body)))
        if not has_cache_control:
            self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        for key, value in extra_headers:
            self.send_header(key, value)
        self.send_header('Connection', 'close')
        self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def _send_payload_too_large(self, code='payload_too_large'):
        """Send a 413, half-close writes, then drain the unread request body.

        Draining with an absolute monotonic deadline and a fixed byte cap keeps
        the peer from observing a connection reset (WinError 10053) while it is
        still streaming an oversized body, without blocking on a stalled peer.
        """
        self._write_response(413, {'error': code})
        try:
            self.wfile.flush()
        except OSError:
            pass
        try:
            self.connection.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        deadline = time.monotonic() + 0.5
        max_drain = MAX_JSON_BODY_BYTES + 65536
        drained = 0
        while drained < max_drain:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                self.connection.settimeout(min(0.15, remaining))
                reader = getattr(self.rfile, 'read1', None) or self.rfile.read
                chunk = reader(min(8192, max_drain - drained))
            except (OSError, TimeoutError, ValueError):
                continue
            if not chunk:
                break
            drained += len(chunk)
        self._post_body_read = True

    _json = _send

    def _resolve_target(self, selector: str | None) -> tuple[Path, dict, dict, dict]:
        state = self.server.coop_state
        entry = resolve_registered_project(selector, state['root'], registry_path=state['registry_path'])
        target_root = Path(entry['target_root'])
        if target_root.resolve() == state['root'].resolve():
            cfg, opts = dict(state['config']), dict(state['snapshot_options'])
            if cfg.get('project_config_path') is None and entry.get('config_path'):
                cfg['project_config_path'] = Path(entry['config_path'])
                opts['project_config_path'] = cfg['project_config_path']
            return target_root, entry, cfg, opts
        cfg_path = Path(entry['config_path']) if entry.get('config_path') else None
        cfg = {'global_config_path': state['config']['global_config_path'], 'project_config_path': cfg_path}
        opts = {**cfg, 'candidates_path': state['candidates_path'], 'status_projection_path': None}
        return target_root, entry, cfg, opts

    def _snapshot(self, audit=False, selector=None):
        state = self.server.coop_state
        target_root, _entry, _cfg, opts = self._resolve_target(selector)
        snap = build_dashboard_snapshot(
            target_root, run_doc_audit=audit, primary_root=state['root'], **opts)
        binding = build_dashboard_binding(snap['project_id'], target_root, self.server.server_port, probe_live=False)
        binding['config_path'] = snap['config_view']['project_path']
        snap['bound_project'] = binding
        snap['registered_projects'] = list_registered_projects(registry_path=state['registry_path'], primary_root=state['root'])
        return snap

    def _send_html(self, page, *, extra=()):
        self._send(200, page.encode('utf-8'), 'text/html; charset=utf-8', extra=extra)

    def _page_title(self, selector):
        state = self.server.coop_state
        fallback = state['root'].resolve().name or 'synodx'
        try:
            found = resolve_registered_project(selector, state['root'], registry_path=state['registry_path'])
        except (ValueError, OSError):
            return fallback
        return found.get('project_id') or fallback

    def _archify_fallback(self, reason):
        detail = escape(str(reason or 'unavailable'))
        return f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Archify workflow</title></head><body><p>{detail}</p><p><a href="/api/v1/archify/spec">Archify spec</a></p></body></html>'

    def _send_archify_workflow(self, selector=None):
        res = render_archify_workflow_html(self._snapshot(selector=selector))
        page = res['html'] if res['rendered'] is True and res['html'] else self._archify_fallback(res.get('reason'))
        self._send_html(page)

    def _send_dashboard_page(self, path, query, selector, state):
        loopback = is_direct_loopback_request(self) and not is_tunnel_active(self)
        extra = (('Set-Cookie', f"synodx_loopback_session={state['token']}; HttpOnly; Path=/; SameSite=Strict"),) if loopback else ()
        title = self._page_title(selector)
        legacy = (path == '/legacy' or query.get('ui') == ['legacy']
                  or state.get('ui_mode') == 'legacy' or 'pair_cid' in query or 'pair_code' in query)
        if legacy:
            page = render_dashboard_html(state['token'], title, include_session_token=loopback,
                                         page_route='/legacy' if path == '/legacy' else '/')
        else:
            page = render_next_dashboard_html(state['token'], title, include_session_token=loopback,
                                              static_dir=state.get('static_dir'), page_route='/')
            if page is None:
                page = render_dashboard_html(state['token'], title, include_session_token=loopback, page_route='/')
        self._send_html(page, extra=extra)

    def _route_get(self, path, query, selector, state):
        if path == '/' or path == '/legacy':
            self._send_dashboard_page(path, query, selector, state)
            return
        if path.startswith('/assets/'):
            asset = read_dashboard_static_asset(path[len('/assets/'):], static_dir=state.get('static_dir'))
            if asset is None:
                self._send(404, {'error': 'not_found'})
                return
            data, mime = asset
            self._send(200, data, kind=mime, extra=(('Cache-Control', 'public, max-age=31536000, immutable'),))
            return
        if path == '/api/v1/snapshot':
            return write_cached_snapshot(self, query, selector)
        if path == '/api/v1/events':
            return send_event_stream(self, query, selector)
        if path == '/api/v1/archify/spec':
            snap = self._snapshot(selector=selector)
            self._send(200, {'available': discover_archify_renderer() is not None, 'spec': build_archify_workflow_spec(snap)})
            return
        if path == '/archify/workflow':
            self._send_archify_workflow(selector)
            return
        self._send(404, {'error': 'not_found'})

    def do_GET(self):
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        selector = query.get('project', [None])[0]
        try:
            if handle_projects_and_workspace_get(self, parts.path, query, selector) \
                    or handle_trace_unified_get(self, parts.path, query, selector) \
                    or handle_analytics_unified_get(self, parts.path, query, selector) \
                    or handle_mobile_feed_get(self, parts.path, query, selector) \
                    or handle_mobile_get(self, parts.path, query, selector) \
                    or handle_control_center_get(self, parts.path, query, selector) \
                    or handle_preset_get(self, parts.path, query, selector) \
                    or handle_scheduler_get(self, parts.path, query, selector) \
                    or handle_session_and_trace_get(self, parts.path, query, selector):
                return
            guarded = ('/api/v1/snapshot', '/api/v1/events', '/api/v1/archify/spec', '/archify/workflow')
            if parts.path in guarded and not authorize_read(self):
                return
            self._route_get(parts.path, query, selector, self.server.coop_state)
        except (ValueError, OSError) as error:
            self._send(400, {'error': getattr(error, 'code', str(error))})

    def _drain_unread_body(self):
        if getattr(self, '_post_body_read', False):
            return
        self._post_body_read = True
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except (TypeError, ValueError):
            return
        if length > MAX_JSON_BODY_BYTES:
            return
        pending = min(max(length, 0), MAX_JSON_BODY_BYTES)
        if pending > 0:
            self.rfile.read(pending)

    def _body(self):
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except (TypeError, ValueError):
            raise ValueError('invalid_body_length') from None
        if length < 0:
            raise ValueError('invalid_body_length')
        if length > MAX_JSON_BODY_BYTES:
            raise _PayloadTooLarge()
        self._post_body_read = True
        try:
            value = json.loads(self.rfile.read(length).decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError('invalid_json') from None
        if not isinstance(value, dict):
            raise ValueError('invalid_json_object')
        return value

    def _read_json_body(self):
        return self._body()

    def _dispatch(self, path, body):
        state = self.server.coop_state
        query = parse_qs(urlsplit(self.path).query)
        selector = body.get('project_id') or query.get('project', [None])[0]
        root, _entry, cfg, _opts = self._resolve_target(selector)
        scope = body.get('target_scope', 'project')
        if path == '/api/v1/config/preview':
            return preview_dashboard_config(root, body.get('patch'), target_scope=scope, candidates_path=state['candidates_path'], **cfg)
        if path != '/api/v1/config/apply':
            from .verification import run_repository_doc_audit
            return run_repository_doc_audit(root)
        enforce_mode_promotion_owner(self, root, cfg, body.get('patch'))
        enforce_global_security_patch_owner(self, body.get('patch'))
        if 'expected_sha256' not in body:
            raise ValueError('expected_sha256_required')
        with state['write_lock']:
            result = apply_dashboard_config(
                root, body.get('patch'), target_scope=scope,
                expected_sha256=body['expected_sha256'], primary_root=state['root'], **cfg)
        publish_cursor(self, 'config_updated', {'target_scope': scope, 'applied': True})
        return result

    def _shutdown_service(self):
        self._drain_unread_body()
        expected_ctrl = self.server.coop_state.get('control_token')
        supplied_ctrl = self.headers.get('X-Synodx-Service-Control-Token', '')
        if not expected_ctrl or not hmac.compare_digest(supplied_ctrl.encode('utf-8'), expected_ctrl.encode('utf-8')):
            self._send(403, {'error': 'forbidden_service_control_token'})
            return
        self._send(200, {'ok': True, 'stopping': True})
        self.server.coop_state['task_bridge'].stop()
        threading.Thread(target=self.server.shutdown, daemon=True).start()

    def do_POST(self):
        path = urlsplit(self.path).path
        if path == '/api/v1/service/shutdown':
            self._shutdown_service()
            return
        if handle_projects_and_workspace_post(self, path):
            return
        if handle_mobile_post(self, path) or handle_control_center_post(self, path) or handle_preset_post(self, path) or handle_scheduler_post(self, path) \
                or handle_session_and_trace_post(self, path, None, None):
            return
        allowed = ('/api/v1/config/preview', '/api/v1/config/apply', '/api/v1/docs/audit')
        if path not in allowed:
            self._drain_unread_body()
            self._send(404, {'error': 'not_found'})
            return
        if not authorize_config(self):
            return
        try:
            self._send(200, self._dispatch(path, self._body()))
        except (ValueError, OSError) as error:
            code = getattr(error, 'code', str(error))
            status = getattr(error, 'status_code', None) or (409 if code in ('config_cas_conflict', 'effective_config_drifted') else 400)
            self._send(status, {'error': code})
        except Exception as error:
            self._send(500, {'error': f'internal_error:{type(error).__name__}'})

    def log_message(self, format, *args):
        return


def _publish_server_event(server, event_type, payload):
    state = server.coop_state
    state['cursor_buffer'].append_event(event_type, dict(payload), state_revision=str(state['version']))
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
    server._state['last_auto_gc'] = summary
    if summary['triggered']:
        _publish_server_event(server, 'runtime_auto_gc', summary)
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
                server._state['last_auto_gc'] = summary
                _publish_server_event(server, 'runtime_auto_gc', summary)

    thread = threading.Thread(target=_loop, daemon=True, name='coop-auto-gc')
    server._auto_gc_thread = thread
    thread.start()
    return stop_event
def _resolve_ui_mode(ui_mode: str | None) -> str:
    """Resolve the dashboard UI track from explicit argument, env, or default."""
    chosen = ui_mode if ui_mode is not None else (os.environ.get('SYNODX_DASHBOARD_UI') or 'next')
    if chosen not in ('next', 'legacy'):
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
        'cursor_buffer': EventCursorBuffer(), 'mcp_sessions': set(),
        'enable_device_pairing': bool(enable_device_pairing), 'secure_transport': bool(secure_transport), 'allow_lan_pairing': bool(allow_lan_pairing),
        'discovery_scan_cache': {}, 'discovery_scanner': None,
        'ui_mode': _resolve_ui_mode(ui_mode),
        'static_dir': Path(static_dir) if static_dir is not None else None,
    }
    hub = UnifiedSchedulerHub(Path(project_root), registry_path=registry_path, executor_fn=turn_executor_fn,
                              event_sink=lambda et, pl: _publish_server_event(server, et, pl),
                              revision_fn=live_revision, config_paths=config,
                              stop_proof_fn=issue_bound_stop_proof)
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
        return isinstance(data, dict) and data.get('short_name') == 'CoopSync'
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
    if explicit_cfg:
        return explicit_cfg, existing.get('mode') or 'observe'
    if existing.get('config_path'):
        return Path(existing['config_path']), existing.get('mode') or 'observe'
    return default_project_config_path(resolved), 'observe'


def _run_dashboard_server(server, resolved, pid, port, cfg_for_reg, mode_for_reg, auto_gc_interval_sec, registry_path, open_browser):
    with server:
        stop_auto_gc = start_periodic_auto_gc(server, resolved, interval_sec=auto_gc_interval_sec)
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
            return binding
        finally:
            stop_auto_gc.set()
            thread = getattr(server, '_auto_gc_thread', None)
            if thread is not None:
                thread.join()
            server.coop_state['task_bridge'].stop()
def serve_dashboard(project_root: Path, port: int = 8765, *, registry_path: Path | None = None,
                    open_browser: bool = False, project_id: str | None = None,
                    strict_port: bool = False, auto_gc_interval_sec: float = 300.0, **kwargs) -> dict:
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
    return _run_dashboard_server(server, resolved, pid, port, cfg_for_reg, mode_for_reg, auto_gc_interval_sec, registry_path, open_browser)
