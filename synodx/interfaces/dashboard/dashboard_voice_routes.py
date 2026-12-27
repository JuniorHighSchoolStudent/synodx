"""仪表盘语音口述接入与设备登出路由。"""
from __future__ import annotations

import base64
import binascii

from synodx.policy.lifecycle.device_pairing_policy import DevicePairingError, revoke_paired_device, verify_device_access
from synodx.orchestration.scheduler.owner_intent_gateway import submit_owner_help_request
from synodx.orchestration.scheduler.voice_input_intake import VoiceCapabilityError, detect_local_stt_backends, list_voice_blurt_intakes, save_voice_blurt_intake, transcribe_local_audio_bytes


def _mobile():
    from synodx.interfaces.dashboard import dashboard_mobile_routes as routes
    return routes


def _intake_limit(query) -> int:
    values = query.get('limit') if isinstance(query, dict) else None
    if isinstance(values, (list, tuple)):
        raw = values[0] if values else None
    else:
        raw = values
    if raw is None or isinstance(raw, bool):
        return 20
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 20


def _context_refs(body):
    if 'context_refs' not in body or body.get('context_refs') is None:
        return ()
    return body.get('context_refs')


def _target_help_id(body):
    if 'target_help_id' not in body:
        return None
    return body.get('target_help_id')


def _help_text(body, key, fallback):
    value = body.get(key)
    if isinstance(value, str) and value.strip():
        return value
    return fallback


def _help_options(body):
    if 'options' not in body or body.get('options') is None:
        return ()
    return body.get('options')


def _project_root(handler, body):
    selector = _mobile()._selector(handler, body)
    root, _entry, _cfg, _opts = handler._resolve_target(selector)
    return root


def _attach_help_request(root, actor, body, record):
    item = submit_owner_help_request(
        root, work_ref=_help_text(body, 'work_ref', 'voice-blurt'), role_id=actor['actor_id'],
        title=_help_text(body, 'title', 'Voice blurt'), question=record['cleaned_text'],
        options=_help_options(body), context_refs=record['context_refs'])
    saved = dict(record)
    saved['help_request'] = item
    return saved


def _blurt_event(record):
    payload = {'intake_id': record['intake_id'], 'source': record['source']}
    help_item = record.get('help_request')
    if isinstance(help_item, dict) and help_item.get('help_id'):
        payload['help_id'] = help_item['help_id']
    turn = record.get('turn') if isinstance(record.get('turn'), dict) else {}
    turn_id = record.get('turn_id') or turn.get('turn_id')
    if turn_id:
        payload['turn_id'] = turn_id
    return payload


def _maybe_dispatch_turn(handler, root, actor, body, record):
    if not body.get('submit_as_help_request'):
        return record
    saved = _attach_help_request(root, actor, body, record)
    if body.get('dispatch_turn', True) is False:
        return saved
    from synodx.interfaces.dashboard.dashboard_turn_routes import enqueue_and_wake_turn
    help_id = (saved.get('help_request') or {}).get('help_id')
    turn = enqueue_and_wake_turn(
        handler, root, prompt=saved['cleaned_text'], mode=str(body.get('mode') or 'ask'),
        actor_id=actor['actor_id'], help_id=help_id, preferred_pool=body.get('preferred_pool'))
    saved['turn'] = turn
    return saved


def get_voice_capabilities(handler, _query, _selector):
    if not _mobile().authorize_read(handler):
        return
    handler._send(200, detect_local_stt_backends())


def get_voice_intakes(handler, query, selector):
    if not _mobile().authorize_read(handler):
        return
    root, _entry, _cfg, _opts = handler._resolve_target(selector)
    intakes = list_voice_blurt_intakes(root, limit=_intake_limit(query))
    handler._send(200, {'intakes': intakes})


def post_voice_intake(handler):
    mobile = _mobile()
    actor = mobile.resolve_actor(handler, 'operator')
    body = handler._body()
    root = _project_root(handler, body)
    record = save_voice_blurt_intake(
        root, raw_transcript=str(body.get('raw_transcript') or ''),
        source=str(body.get('source') or 'keyboard_dictation'),
        locale=str(body.get('locale') or 'zh-CN'), actor_id=actor['actor_id'],
        context_refs=_context_refs(body), target_help_id=_target_help_id(body))
    record = _maybe_dispatch_turn(handler, root, actor, body, record)
    mobile.publish_cursor(handler, 'voice_blurt_received', _blurt_event(record))
    handler._send(200, record)


def _decode_audio(payload):
    if not isinstance(payload, str):
        raise VoiceCapabilityError('invalid_audio_payload', status_code=400)
    try:
        return base64.b64decode(payload, validate=True)
    except (ValueError, binascii.Error):
        raise VoiceCapabilityError('invalid_audio_payload', status_code=400) from None


def post_voice_transcribe(handler):
    _mobile().resolve_actor(handler, 'operator')
    body = handler._body()
    raw_bytes = _decode_audio(body.get('audio_b64'))
    result = transcribe_local_audio_bytes(
        raw_bytes, filename=str(body.get('filename') or 'clip.webm'),
        locale=str(body.get('locale') or 'zh-CN'))
    handler._send(200, result)


def _logout_body(handler):
    try:
        length = int(handler.headers.get('Content-Length', '0'))
    except (TypeError, ValueError):
        length = 0
    if length <= 0:
        handler._post_body_read = True
        return {}
    return handler._body()


def _cleared_device_cookie(handler) -> str:
    https_hop = (handler.headers.get('X-Forwarded-Proto') or '').split(',')[0].strip().lower() == 'https'
    secure = bool(handler.server.coop_state.get('secure_transport')) or https_hop
    cookie = 'synodx_device_token=; HttpOnly; Path=/; SameSite=Lax; Max-Age=0'
    if secure:
        cookie += '; Secure'
    return cookie


def _revoke_current_device(handler, body):
    if not body.get('revoke_current', True):
        return None
    mobile = _mobile()
    token = mobile._device_token(handler)
    if not token:
        return None
    try:
        record = verify_device_access(mobile._ledger(handler), token, required_role='viewer')
    except DevicePairingError:
        return None
    revoked = revoke_paired_device(mobile._ledger(handler), record['device_id'])
    mobile.publish_cursor(handler, 'device_revoked', {'device_id': revoked['device_id']})
    return revoked['device_id']


def post_device_logout(handler):
    body = _logout_body(handler)
    revoked_id = _revoke_current_device(handler, body)
    handler._send(200, {'ok': True, 'logged_out': True, 'revoked_device_id': revoked_id},
                  extra=(('Set-Cookie', _cleared_device_cookie(handler)),))
