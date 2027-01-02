"""Extracted submodule ``dashboard_server_helpers`` from ``dashboard_server.py``."""

from __future__ import annotations

import hmac
import json
import socket
import threading
import time
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from synodx.interfaces.api.api_analytics_unified_routes import handle_analytics_unified_get
from synodx.interfaces.api.api_mobile_feed_routes import handle_mobile_feed_get
from synodx.interfaces.api.api_projects_routes import (
    handle_projects_and_workspace_get,
    handle_projects_and_workspace_post,
)
from synodx.interfaces.api.api_trace_unified_routes import handle_trace_unified_get
from synodx.interfaces.dashboard.dashboard_archify_bridge import (
    build_archify_workflow_spec,
    discover_archify_renderer,
    render_archify_workflow_html,
)
from synodx.interfaces.dashboard.dashboard_control_center_routes import (
    handle_control_center_get,
    handle_control_center_post,
)
from synodx.interfaces.dashboard.dashboard_mobile_routes import (
    authorize_config,
    authorize_read,
    handle_mobile_get,
    handle_mobile_post,
    is_direct_loopback_request,
    is_tunnel_active,
    publish_cursor,
)
from synodx.interfaces.dashboard.dashboard_preset_routes import (
    handle_preset_get,
    handle_preset_post,
)
from synodx.interfaces.dashboard.dashboard_scheduler_routes import (
    enforce_global_security_patch_owner,
    enforce_mode_promotion_owner,
    handle_scheduler_get,
    handle_scheduler_post,
)
from synodx.interfaces.dashboard.dashboard_self_recovery import (
    maybe_trigger_self_recovery_on_error,
)
from synodx.interfaces.dashboard.dashboard_session_routes import (
    handle_session_and_trace_get,
    handle_session_and_trace_post,
)
from synodx.interfaces.dashboard.dashboard_snapshot_service import (
    apply_dashboard_config,
    build_dashboard_snapshot,
    preview_dashboard_config,
    send_event_stream,
    write_cached_snapshot,
)
from synodx.interfaces.dashboard.dashboard_ui_assets import (
    read_dashboard_static_asset,
    render_next_dashboard_html,
)
from synodx.orchestration.projects.onboarded_project_registry import (
    build_dashboard_binding,
    list_registered_projects,
    resolve_registered_project,
)


MAX_JSON_BODY_BYTES = 262144


class _PayloadTooLarge(ValueError):
    code = 'payload_too_large'
    status_code = 413

    def __init__(self):
        super().__init__('payload_too_large')


class _DashboardServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_close(self):
        stop = getattr(self, '_auto_gc_stop', None)
        if stop is not None:
            stop.set()
        thread = getattr(self, '_auto_gc_thread', None)
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        state = getattr(self, 'coop_state', None)
        if isinstance(state, dict):
            state['closed'] = True
        super().server_close()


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
        page = render_next_dashboard_html(
            state['token'], title, include_session_token=loopback,
            static_dir=state.get('static_dir'), page_route='/',
        )
        if page is None:
            self._send(503, {'error': 'dashboard_static_missing'})
            return
        self._send_html(page, extra=extra)

    def _route_get(self, path, query, selector, state):
        if path == '/':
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
            if maybe_trigger_self_recovery_on_error(self.server, error):
                self._send(503, {'error': 'dashboard_reloading_for_code_update'})
                return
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
            from synodx.interfaces.governance.verification import run_repository_doc_audit
            return run_repository_doc_audit(root)
        enforce_mode_promotion_owner(self, root, cfg, body.get('patch'))
        enforce_global_security_patch_owner(self, body.get('patch'))
        if 'expected_sha256' not in body:
            raise ValueError('expected_sha256_required')
        owner_proof = None
        patch_obj = body.get('patch')
        if scope == 'project' and isinstance(patch_obj, dict) and patch_obj.get('mode') == 'active':
            from synodx.interfaces.dashboard.dashboard_mobile_routes import resolve_actor
            from synodx.policy.config.layered_config_manager import load_effective_config
            from synodx.policy.config.owner_elevation_guard import issue_owner_mode_authorization
            actor = resolve_actor(self, 'owner')
            cur_eff = load_effective_config(root, **cfg)['effective']
            eff_pid = str(patch_obj.get('project_id') or cur_eff['project_id'])
            owner_proof = issue_owner_mode_authorization(
                root, project_id=eff_pid, actor_id=str(actor.get('actor_id') or 'local-owner'))
        with state['write_lock']:
            result = apply_dashboard_config(
                root, patch_obj, target_scope=scope,
                expected_sha256=body['expected_sha256'], primary_root=state['root'],
                owner_proof=owner_proof, **cfg)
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
