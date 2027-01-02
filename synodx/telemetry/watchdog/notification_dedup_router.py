"""有意义状态告警去重、脱敏载荷、签名 Webhook 与可选 Web Push。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import struct
import time
import urllib.error
import urllib.request
from synodx.runtime.execution.replay_seam import require_replay_seam_or_none

REDACTED_ALERT_SCHEMA = 'redacted-mobile-alert/1'
MEANINGFUL_ALERT_KINDS = frozenset({
    'awaiting_owner',
    'opinion_blocking',
    'blocked_overdue',
    'budget_reached',
    'quorum_ready_for_accept',
})
_LEAK_CONTEXT_KEYS = frozenset({
    'diff', 'patch', 'prompt', 'code', 'token', 'secret', 'stdout', 'stderr', 'api_key',
})
_WEBPUSH_INFO_PREFIX = b'WebPush: info\x00'
_CEK_INFO = b'Content-Encoding: aes128gcm\x00'
_NONCE_INFO = b'Content-Encoding: nonce\x00'
_DELIVERED_STATUS = frozenset({200, 201, 202, 204})
_FORCE_DISABLE_CRYPTO = False


class NotificationCapabilityError(RuntimeError):
    def __init__(self, code: str = 'capability_missing', message: str = ''):
        self.code = code
        super().__init__(message or code)


class AlertDedupRouter:
    def __init__(self, *, cooldown_sec: float = 30.0):
        self.cooldown_sec = float(cooldown_sec)
        self._last: dict[tuple[str, str, str], tuple[object, float]] = {}

    def should_emit(self, alert: dict, *, now_ts: float | None = None) -> bool:
        now = time.time() if now_ts is None else float(now_ts)
        key = (alert['project_id'], alert['work_ref'], alert['event_kind'])
        previous = self._last.get(key)
        if previous is not None and _cooldown_hit(previous, alert['state_revision'], now, self.cooldown_sec):
            return False
        self._last[key] = (alert['state_revision'], now)
        return True


def _cooldown_hit(previous: tuple[object, float], revision: object, now: float, cooldown_sec: float) -> bool:
    prior_revision, prior_ts = previous
    if prior_revision == revision:
        return True
    return (now - prior_ts) < cooldown_sec


def _require_nonempty(value: object, code: str) -> None:
    if value is None or not str(value).strip():
        raise ValueError(code)


def _printable(text: str) -> str:
    chars = [' ' if not char.isprintable() else char for char in text]
    return ' '.join(''.join(chars).split())


def _strip_context_values(label: str, raw_context: dict | None) -> str:
    if not isinstance(raw_context, dict):
        return label
    cleaned = label
    for key, value in raw_context.items():
        if key not in _LEAK_CONTEXT_KEYS or not isinstance(value, str) or len(value) < 8:
            continue
        cleaned = cleaned.replace(value, ' ')
    return _printable(cleaned)


def _clean_summary(event_kind: str, work_ref: str, summary_label: str, raw_context: dict | None) -> str:
    label = _strip_context_values(_printable(str(summary_label or '')), raw_context)
    if not label:
        label = f'{event_kind} on {work_ref}'
    return label[:80]


def build_redacted_alert(project_id: str, work_ref: str, event_kind: str, *, state_revision: str,
                         summary_label: str = '', deep_link: str = '/#view-mobile',
                         raw_context: dict | None = None, now_ts: float | None = None) -> dict:
    if event_kind not in MEANINGFUL_ALERT_KINDS:
        raise ValueError('non_meaningful_alert_kind')
    _require_nonempty(project_id, 'empty_project_id')
    _require_nonempty(work_ref, 'empty_work_ref')
    _require_nonempty(state_revision, 'empty_state_revision')
    moment = time.time() if now_ts is None else now_ts
    return {
        'schema': REDACTED_ALERT_SCHEMA,
        'project_id': str(project_id),
        'work_ref': str(work_ref),
        'event_kind': event_kind,
        'state_revision': str(state_revision),
        'summary_label': _clean_summary(event_kind, str(work_ref), summary_label, raw_context),
        'deep_link': str(deep_link),
        'redacted': True,
        'timestamp': round(float(moment), 3),
    }


def sign_webhook_body(body_bytes: bytes, secret: str, *, timestamp: int) -> str:
    signed = f'{timestamp}.'.encode('utf-8') + body_bytes
    digest = hmac.new(secret.encode('utf-8'), signed, hashlib.sha256).hexdigest()
    return 'sha256=' + digest


def _im_card(alert: dict, base_url: str) -> dict:
    return {
        'msg_type': 'interactive_card',
        'card': {
            'title': f"[{alert['project_id']}] {alert['event_kind']}",
            'summary': alert['summary_label'],
            'work_ref': alert['work_ref'],
            'state_revision': alert['state_revision'],
            'action_url': base_url.rstrip('/') + str(alert['deep_link']),
            'redacted': True,
        },
    }


def format_webhook_payload(alert: dict, *, card_format: str = 'generic', base_url: str = '') -> dict:
    if card_format == 'generic':
        return dict(alert)
    if card_format == 'im_card':
        return _im_card(alert, base_url)
    raise ValueError('unsupported_webhook_card_format')


def _dump_json(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def _post_bytes(url: str, body: bytes, headers: dict[str, str], timeout_sec: float) -> int:
    seam = require_replay_seam_or_none("io.net.notification_webhook")
    if seam is not None:
        seam.deny_network_egress("io.net.notification_webhook", url)
    request = urllib.request.Request(url, data=body, method='POST')
    for name, value in headers.items():
        request.add_header(name, value)
    try:
        with urllib.request.urlopen(request, timeout=timeout_sec) as response:
            return int(response.getcode())
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def send_signed_webhook(webhook_url: str, alert: dict, *, secret: str, card_format: str = 'generic',
                        base_url: str = '', timeout_sec: float = 5.0) -> dict:
    body = _dump_json(format_webhook_payload(alert, card_format=card_format, base_url=base_url))
    stamp = int(time.time())
    signature = sign_webhook_body(body, secret, timestamp=stamp)
    headers = {
        'Content-Type': 'application/json; charset=utf-8',
        'X-Synodx-Timestamp': str(stamp),
        'X-Synodx-Signature-256': signature,
    }
    status = _post_bytes(webhook_url, body, headers, timeout_sec)
    return {'delivered': status in _DELIVERED_STATUS, 'status_code': status, 'signature': signature}


def _crypto_modules():
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return ec, HKDF, hashes, AESGCM, serialization


def has_webpush_crypto() -> bool:
    if _FORCE_DISABLE_CRYPTO:
        return False
    try:
        modules = _crypto_modules()
    except ImportError:
        return False
    return all(modules)


def _require_crypto() -> None:
    if not has_webpush_crypto():
        raise NotificationCapabilityError('capability_missing')


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _b64decode_any(value: str) -> bytes:
    text = str(value).strip()
    padded = text + ('=' * (-len(text) % 4))
    try:
        return base64.urlsafe_b64decode(padded)
    except ValueError:
        return base64.b64decode(padded)


def _hkdf(hkdf_cls, hashes, ikm: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    return hkdf_cls(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def _subscriber_keys(ec, p256dh_b64: str, auth_b64: str):
    ua_pub = _b64decode_any(p256dh_b64)
    auth = _b64decode_any(auth_b64)
    if len(ua_pub) != 65 or ua_pub[:1] != b'\x04' or len(auth) != 16:
        raise ValueError('invalid_subscriber_key')
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub)
    return ua_pub, ua_key, auth


def _ephemeral_p256(ec, serialization):
    private = ec.generate_private_key(ec.SECP256R1())
    public = private.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return private, public


def _assemble_frame(salt: bytes, record_size: int, as_pub: bytes, sealed: bytes) -> bytes:
    if len(salt) != 16 or len(as_pub) != 65 or int(record_size) < len(sealed):
        raise ValueError('invalid_webpush_record')
    header = salt + struct.pack('>I', int(record_size)) + bytes([len(as_pub)]) + as_pub
    return header + sealed


def encrypt_rfc8291_aes128gcm(plaintext: bytes, *, subscriber_p256dh_b64: str,
                              subscriber_auth_b64: str, record_size: int = 4096) -> bytes:
    _require_crypto()
    ec, hkdf_cls, hashes, aesgcm_cls, serialization = _crypto_modules()
    ua_pub, ua_key, auth = _subscriber_keys(ec, subscriber_p256dh_b64, subscriber_auth_b64)
    as_priv, as_pub = _ephemeral_p256(ec, serialization)
    salt = secrets.token_bytes(16)
    shared = as_priv.exchange(ec.ECDH(), ua_key)
    ikm = _hkdf(hkdf_cls, hashes, shared, auth, _WEBPUSH_INFO_PREFIX + ua_pub + as_pub, 32)
    cek = _hkdf(hkdf_cls, hashes, ikm, salt, _CEK_INFO, 16)
    nonce = _hkdf(hkdf_cls, hashes, ikm, salt, _NONCE_INFO, 12)
    sealed = aesgcm_cls(cek).encrypt(nonce, bytes(plaintext) + b'\x02', None)
    return _assemble_frame(salt, record_size, as_pub, sealed)


def _json_b64url(payload: dict) -> str:
    return _b64url(json.dumps(payload, separators=(',', ':')).encode('utf-8'))


def _uncompressed_b64(private_key, serialization) -> str:
    raw = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return _b64url(raw)


def _es256_b64(private_key, message: bytes) -> str:
    try:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    except ImportError as exc:
        raise NotificationCapabilityError('capability_missing') from exc
    der = private_key.sign(message, ec.ECDSA(hashes.SHA256()))
    r_val, s_val = decode_dss_signature(der)
    return _b64url(r_val.to_bytes(32, 'big') + s_val.to_bytes(32, 'big'))


def build_vapid_jwt(audience: str, *, subject: str, vapid_private_key_pem: str,
                    ttl_sec: int = 3600, now_ts: int | None = None) -> dict:
    _require_crypto()
    serialization = _crypto_modules()[4]
    private_key = serialization.load_pem_private_key(vapid_private_key_pem.encode('utf-8'), password=None)
    public_b64 = _uncompressed_b64(private_key, serialization)
    issued = int(time.time()) if now_ts is None else int(now_ts)
    header = _json_b64url({'typ': 'JWT', 'alg': 'ES256'})
    claims = _json_b64url({'aud': audience, 'exp': issued + int(ttl_sec), 'sub': subject})
    token = f'{header}.{claims}.{_es256_b64(private_key, f"{header}.{claims}".encode("ascii"))}'
    return {'authorization': f'vapid t={token}, k={public_b64}', 'crypto_key': public_b64}
