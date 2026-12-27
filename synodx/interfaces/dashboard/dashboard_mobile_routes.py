"""Zero-trust mobile routes, cursor SSE, and streamable HTTP MCP."""
from __future__ import annotations

import hmac
import importlib
import secrets
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from synodx.interfaces.dashboard.dashboard_ui_assets import build_pwa_manifest, build_pwa_service_worker_js
from synodx.policy.lifecycle.device_pairing_policy import DevicePairingError, complete_device_pairing, create_pairing_challenge, default_device_ledger_path, is_loopback_host, list_paired_devices, revoke_paired_device, verify_device_access
from synodx.orchestration.scheduler.owner_intent_gateway import OwnerIntentError, apply_owner_intent, get_action_inbox, submit_owner_help_request
from synodx.interfaces.remote.mobile_quick_connect import build_android_scan_url, resolve_pairing_endpoint
from synodx.interfaces.remote.qr_matrix_svg import render_qr_svg
from synodx.orchestration.scheduler.voice_input_intake import VoiceCapabilityError
from synodx.interfaces.dashboard.dashboard_tunnel_routes import get_tunnel_status, post_tunnel_nginx_snippet, post_tunnel_prefs, post_tunnel_start, post_tunnel_stop
from synodx.interfaces.dashboard.dashboard_voice_routes import get_voice_capabilities, get_voice_intakes, post_device_logout, post_voice_intake, post_voice_transcribe
from synodx.interfaces.dashboard.dashboard_turn_routes import handle_turn_get, handle_turn_post, wake_project_bridge
from synodx.interfaces.remote.public_tunnel_manager import PublicTunnelError
from synodx.telemetry.watchdog.watchdog_runtime_telemetry import read_dev_execution_telemetry

_INTENT_ROLES = {'resolve_help_request': 'owner', 'set_dispatch_control': 'operator'}
_PROXY_HEADERS = ('X-Forwarded-For', 'X-Real-IP', 'X-Forwarded-Proto', 'X-Forwarded-Host', 'Forwarded', 'CF-Connecting-IP')

def _request_host(raw):
    if raw.startswith('['):
        end = raw.find(']')
        return raw[:end + 1] if end > 0 else raw
    return raw.split(':', 1)[0] if raw.count(':') == 1 else raw
def is_direct_loopback_request(handler) -> bool:
    peer = is_loopback_host(handler.client_address[0])
    raw = (handler.headers.get('Host') or '').strip()
    host_ok = not raw or is_loopback_host(_request_host(raw))
    proxied = any(handler.headers.get(name) for name in _PROXY_HEADERS)
    return bool(peer and host_ok and not proxied)
def is_tunnel_active(handler) -> bool:
    mgr = handler.server.coop_state.get('tunnel_manager')
    return bool(mgr is not None and mgr.status().get('active'))
class AuthDenied(Exception):
    def __init__(self, code, status=403):
        self.code, self.status = code, status
        super().__init__(code)
def _ledger(handler):
    state = handler.server.coop_state
    explicit = state.get('device_ledger_path')
    return Path(explicit) if explicit is not None else default_device_ledger_path(state['root'])
def _selector(handler, body):
    project = body.get('project_id') if isinstance(body, dict) else None
    if isinstance(project, str) and project.strip():
        return project.strip()
    return parse_qs(urlsplit(handler.path).query).get('project', [None])[0]

def _task_count(project_root=None):
    active = read_dev_execution_telemetry(project_root=project_root).get('active_count', 0)
    return active if isinstance(active, int) and not isinstance(active, bool) else 0

def _session_actor(handler):
    if not is_direct_loopback_request(handler):
        return None
    supplied = handler.headers.get('X-Synodx-Session-Token', '') or _cookie_value(handler, 'synodx_loopback_session') or ''
    expected = handler.server.coop_state['token']
    if not supplied or not hmac.compare_digest(supplied.encode('utf-8'), expected.encode('utf-8')):
        return None
    return {'auth_mode': 'loopback_session', 'actor_id': 'local-loopback', 'role': 'owner'}

def _cookie_value(handler, name):
    jar = SimpleCookie()
    try:
        jar.load(handler.headers.get('Cookie') or '')
    except CookieError:
        return None
    morsel = jar.get(name)
    return morsel.value if morsel is not None and morsel.value else None

def _device_token(handler):
    header = handler.headers.get('Authorization', '')
    if header.lower().startswith('bearer ') and header[7:].strip():
        return header[7:].strip()
    return _cookie_value(handler, 'synodx_device_token')

def resolve_actor(handler, required_role):
    session = _session_actor(handler)
    if session is not None:
        return session
    token = _device_token(handler)
    if not token:
        raise AuthDenied('forbidden_csrf_token')
    record = verify_device_access(_ledger(handler), token, required_role=required_role)
    return {'auth_mode': 'paired_device', 'actor_id': record['device_id'], 'role': record['role']}

def _reject(handler, status, code):
    if not getattr(handler, '_post_body_read', False):
        handler._drain_unread_body()
    handler._send(status, {'error': code})

def authorize_config(handler):
    try:
        resolve_actor(handler, 'operator')
    except AuthDenied as denied:
        _reject(handler, denied.status, denied.code)
        return False
    except DevicePairingError as error:
        _reject(handler, error.status_code, error.code)
        return False
    return True

def authorize_read(handler) -> bool:
    pairing_on = bool(handler.server.coop_state.get('enable_device_pairing')) or is_tunnel_active(handler)
    direct_local = is_direct_loopback_request(handler)
    if not pairing_on and direct_local:
        return True
    try:
        resolve_actor(handler, 'viewer')
    except AuthDenied as denied:
        handler._send(denied.status, {'error': denied.code})
        return False
    except DevicePairingError as error:
        handler._send(error.status_code, {'error': error.code})
        return False
    return True

def publish_cursor(handler, event_type, payload):
    state = handler.server.coop_state
    envelope = state['cursor_buffer'].append_event(
        event_type, dict(payload), state_revision=str(state['version']))
    with state['changed']:
        state['version'] += 1
        state['changed'].notify_all()
    return envelope

def _guard(handler, route, args, *, post):
    try:
        route(*args)
    except AuthDenied as denied:
        sender = _reject if post else handler._send
        sender(handler, denied.status, denied.code) if post else sender(denied.status, {'error': denied.code})
    except (DevicePairingError, OwnerIntentError, VoiceCapabilityError, PublicTunnelError) as error:
        if post:
            _reject(handler, error.status_code, error.code)
        else:
            handler._send(error.status_code, {'error': error.code})
    except (ValueError, OSError) as error:
        if not post:
            raise
        _reject(handler, getattr(error, 'status_code', 400), getattr(error, 'code', str(error)))

def get_manifest(handler, _query, selector):
    handler._send(200, build_pwa_manifest(handler._page_title(selector)), 'application/manifest+json; charset=utf-8')

def get_worker(handler, _query, _selector):
    handler._send(200, build_pwa_service_worker_js().encode('utf-8'), 'application/javascript; charset=utf-8')

def get_inbox(handler, _query, selector):
    if not authorize_read(handler):
        return
    root, _entry, _cfg, _opts = handler._resolve_target(selector)
    handler._send(200, get_action_inbox(root, active_task_count=_task_count(root)))

def get_devices(handler, _query, _selector):
    resolve_actor(handler, 'owner')
    handler._send(200, {'devices': list_paired_devices(_ledger(handler))})

def _endpoint(handler, body):
    return resolve_pairing_endpoint(handler.headers.get('Host'), handler.server.server_port, body.get('endpoint_url'))

def post_challenge(handler):
    resolve_actor(handler, 'owner')
    body = handler._body()
    role = body.get('role') if isinstance(body.get('role'), str) else 'owner'
    ttl = body.get('ttl_sec', 60)
    if isinstance(ttl, bool) or not isinstance(ttl, int):
        ttl = 60
    endpoint = _endpoint(handler, body)
    challenge = create_pairing_challenge(
        _ledger(handler), role=role, endpoint_url=endpoint, ttl_sec=ttl)
    scan_url = build_android_scan_url(endpoint, challenge['challenge_id'], challenge['one_time_code'])
    challenge['scan_url'] = scan_url
    challenge['qr_svg'] = render_qr_svg(scan_url)
    handler._send(200, challenge)

def post_complete(handler):
    body = handler._body()
    label = body.get('device_label') if isinstance(body.get('device_label'), str) else 'peer-device'
    pubkey = body.get('device_pubkey') if isinstance(body.get('device_pubkey'), str) else None
    result = complete_device_pairing(
        _ledger(handler), challenge_id=str(body.get('challenge_id') or ''),
        one_time_code=str(body.get('one_time_code') or ''), device_label=label, device_pubkey=pubkey)
    https_hop = (handler.headers.get('X-Forwarded-Proto') or '').split(',')[0].strip().lower() == 'https'
    secure = bool(handler.server.coop_state.get('secure_transport')) or https_hop
    cookie = 'synodx_device_token=%s; HttpOnly; Path=/; SameSite=Lax%s; Max-Age=2592000' % (result['device_token'], '; Secure' if secure else '')
    handler._send(200, result, extra=(('Set-Cookie', cookie),))

def post_revoke(handler):
    resolve_actor(handler, 'owner')
    body = handler._body()
    device_id = body.get('device_id')
    if not isinstance(device_id, str) or not device_id.strip():
        raise DevicePairingError('device_not_found', status_code=404)
    revoked = revoke_paired_device(_ledger(handler), device_id.strip())
    publish_cursor(handler, 'device_revoked', {'device_id': revoked['device_id']})
    handler._send(200, revoked)

def post_help(handler):
    resolve_actor(handler, 'operator')
    body = handler._body()
    root, _entry, _cfg, _opts = handler._resolve_target(_selector(handler, body))
    options = body.get('options') if isinstance(body.get('options'), (list, tuple)) else ()
    refs = body.get('context_refs') if isinstance(body.get('context_refs'), (list, tuple)) else ()
    item = submit_owner_help_request(
        root, work_ref=body.get('work_ref', ''), role_id=body.get('role_id', ''),
        title=body.get('title', ''), question=body.get('question', ''), options=options,
        context_refs=refs, severity=str(body.get('severity') or 'awaiting_owner'))
    publish_cursor(handler, 'help_request_opened', {
        'help_id': item['help_id'], 'inbox_revision': item['inbox_revision'],
        'project_id': root.name, 'title': item.get('title', '')})
    handler._send(200, item)

def post_intent(handler):
    body = handler._body()
    intent_type = body.get('intent_type')
    if intent_type not in _INTENT_ROLES:
        raise OwnerIntentError('unknown_intent_type', status_code=400)
    actor = resolve_actor(handler, _INTENT_ROLES[intent_type])
    root, _entry, _cfg, _opts = handler._resolve_target(_selector(handler, body))
    payload = body.get('payload') if isinstance(body.get('payload'), dict) else {}
    result = apply_owner_intent(
        root, intent_type=str(intent_type), idempotency_key=str(body.get('idempotency_key') or ''),
        expected_revision=body.get('expected_revision'), actor_id=actor['actor_id'],
        payload=payload, active_task_count=_task_count(root))
    publish_cursor(handler, 'owner_intent_applied', {
        'intent_type': intent_type, 'inbox_revision': result.get('inbox_revision'),
        'applied': bool(result.get('applied', True))})
    if intent_type == 'set_dispatch_control' and payload.get('action') == 'resume':
        wake_project_bridge(handler, root)
    handler._send(200, result)

def _mint_mcp_session(handler, body):
    state = handler.server.coop_state
    supplied = handler.headers.get('Mcp-Session-Id')
    with state['write_lock']:
        if supplied and supplied not in state['mcp_sessions']:
            return False
        if body.get('method') == 'initialize':
            sid = secrets.token_urlsafe(18)
            state['mcp_sessions'].add(sid)
            return sid
    return supplied or ''

def post_mcp(handler):
    resolve_actor(handler, 'operator')
    body = handler._body()
    sid = _mint_mcp_session(handler, body)
    if sid is False:
        handler._send(404, {'error': 'unknown_mcp_session'})
        return
    root, _entry, cfg, _opts = handler._resolve_target(_selector(handler, body))
    reply = importlib.import_module('synodx.interfaces.remote.mcp_stdio_server').handle_mcp_request(
        body, project_root=root, global_config_path=cfg.get('global_config_path'),
        project_config_path=cfg.get('project_config_path'))
    extra = (('Mcp-Session-Id', sid),) if sid else ()
    handler._send(202 if reply is None else 200, b'' if reply is None else reply, extra=extra)

_GET_ROUTES = {
    '/manifest.webmanifest': get_manifest, '/sw.js': get_worker,
    '/api/v1/inbox': get_inbox, '/api/v1/devices': get_devices,
    '/api/v1/voice/capabilities': get_voice_capabilities, '/api/v1/voice/intakes': get_voice_intakes,
    '/api/v1/tunnel/status': get_tunnel_status}
_POST_ROUTES = {
    '/api/v1/pair/challenge': post_challenge, '/api/v1/pair/complete': post_complete,
    '/api/v1/devices/revoke': post_revoke, '/api/v1/devices/logout': post_device_logout,
    '/api/v1/help-requests': post_help, '/api/v1/voice/intake': post_voice_intake,
    '/api/v1/intents': post_intent, '/api/v1/mcp': post_mcp, '/api/v1/voice/transcribe': post_voice_transcribe,
    '/api/v1/tunnel/start': post_tunnel_start, '/api/v1/tunnel/stop': post_tunnel_stop,
    '/api/v1/tunnel/nginx-snippet': post_tunnel_nginx_snippet, '/api/v1/tunnel/prefs': post_tunnel_prefs}

def handle_mobile_get(handler, path, query, selector):
    if path == '/api/v1/turns':
        return handle_turn_get(handler, path, query, selector)
    route = _GET_ROUTES.get(path)
    if route is None:
        return False
    _guard(handler, route, (handler, query, selector), post=False)
    return True

def handle_mobile_post(handler, path):
    if path in ('/api/v1/turns', '/api/v1/turns/cancel'):
        return handle_turn_post(handler, path)
    route = _POST_ROUTES.get(path)
    if route is None:
        return False
    _guard(handler, route, (handler,), post=True)
    return True
