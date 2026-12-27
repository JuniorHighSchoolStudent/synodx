"""脱敏告警去重、签名 Webhook 与 Web Push 加密的单元测试。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import struct
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import synodx.telemetry.watchdog.notification_dedup_router as router

_LEAK_KEYS = ('diff', 'patch', 'prompt', 'code', 'token', 'secret', 'stdout', 'stderr', 'api_key')
_PUSH_AUDIENCE = 'https://push.example.test'
_PUSH_SUBJECT = 'mailto:ops@example.test'

def _sample_alert(**overrides):
    fields = {
        'project_id': 'sample-repo', 'work_ref': 'work-17', 'event_kind': 'awaiting_owner',
        'state_revision': 'rev-1', 'summary_label': 'owner action needed', 'now_ts': 1700000000.0,
    }
    fields.update(overrides)
    return router.build_redacted_alert(**fields)

def _hmac_sha256(body: bytes, secret: str, timestamp: str) -> str:
    signed = f'{timestamp}.'.encode('utf-8') + body
    digest = hmac.new(secret.encode('utf-8'), signed, hashlib.sha256).hexdigest()
    return 'sha256=' + digest

def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')

def _jwt_json(segment: str) -> dict:
    padded = segment + ('=' * (-len(segment) % 4))
    return json.loads(base64.urlsafe_b64decode(padded))

class _WebhookCapture(BaseHTTPRequestHandler):
    packet: dict = {}
    response_status = 204
    protocol_version = 'HTTP/1.0'

    def do_POST(self):
        length = int(self.headers.get('Content-Length', '0'))
        _WebhookCapture.packet = {
            'body': self.rfile.read(length),
            'timestamp': self.headers.get('X-Synodx-Timestamp'),
            'signature': self.headers.get('X-Synodx-Signature-256'),
        }
        self.send_response(_WebhookCapture.response_status)
        self.send_header('Content-Length', '0')
        self.end_headers()
        self.close_connection = True

    def log_message(self, *args):
        return

class _LoopbackServer(ThreadingHTTPServer):
    allow_reuse_address = True

def _start_server():
    server = _LoopbackServer(('127.0.0.1', 0), _WebhookCapture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.05)
    host, port = server.server_address
    return server, f'http://{host}:{port}/hooks'

def _stop_server(server) -> None:
    server.shutdown()
    server.server_close()

def _generate_p256():
    from cryptography.hazmat.primitives.asymmetric import ec
    return ec.generate_private_key(ec.SECP256R1())

def _public_uncompressed(private) -> bytes:
    from cryptography.hazmat.primitives import serialization
    return private.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint,
    )

def _pem_private(private) -> str:
    from cryptography.hazmat.primitives import serialization
    raw = private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    )
    return raw.decode('ascii')

def _hkdf(ikm: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)

def _decrypt_aes128gcm(blob: bytes, ua_private, ua_public: bytes, auth: bytes) -> bytes:
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt, as_public, sealed = blob[:16], blob[21:86], blob[86:]
    as_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public)
    shared = ua_private.exchange(ec.ECDH(), as_key)
    info = b'WebPush: info\x00' + ua_public + as_public
    ikm = _hkdf(shared, auth, info, 32)
    cek = _hkdf(ikm, salt, b'Content-Encoding: aes128gcm\x00', 16)
    nonce = _hkdf(ikm, salt, b'Content-Encoding: nonce\x00', 12)
    return AESGCM(cek).decrypt(nonce, sealed, None)

def _es256_der(segment: str) -> bytes:
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    raw = base64.urlsafe_b64decode(segment + ('=' * (-len(segment) % 4)))
    return encode_dss_signature(int.from_bytes(raw[:32], 'big'), int.from_bytes(raw[32:], 'big'))

def _check_vapid(ticket: dict, private_key, issued: int) -> None:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    scheme, rest = ticket['authorization'].split(' ', 1)
    if scheme != 'vapid' or not rest.startswith('t='):
        raise AssertionError(ticket['authorization'])
    token, key = rest[2:].split(', k=', 1)
    header_b, payload_b, sig_b = token.split('.')
    header, claims = _jwt_json(header_b), _jwt_json(payload_b)
    if (header.get('alg'), header.get('typ')) != ('ES256', 'JWT'):
        raise AssertionError(header)
    expected = (_PUSH_AUDIENCE, _PUSH_SUBJECT, issued + 3600)
    if (claims.get('aud'), claims.get('sub'), claims.get('exp')) != expected:
        raise AssertionError(claims)
    raw_pub = _public_uncompressed(private_key)
    if ticket['crypto_key'] != _b64url(raw_pub) or key != ticket['crypto_key']:
        raise AssertionError(ticket['crypto_key'])
    message = f'{header_b}.{payload_b}'.encode('ascii')
    private_key.public_key().verify(_es256_der(sig_b), message, ec.ECDSA(hashes.SHA256()))

class RedactedAlertTests(unittest.TestCase):
    def test_heartbeat_and_idle_are_rejected(self):
        for kind in ('heartbeat', 'idle_tick', 'tick'):
            with self.assertRaises(ValueError) as caught:
                router.build_redacted_alert('sample-repo', 'work-17', kind, state_revision='rev-1')
            self.assertEqual(str(caught.exception), 'non_meaningful_alert_kind')

    def test_empty_identity_rejected(self):
        with self.assertRaises(ValueError) as project:
            router.build_redacted_alert(' ', 'work-17', 'budget_reached', state_revision='rev-1')
        self.assertEqual(str(project.exception), 'empty_project_id')
        with self.assertRaises(ValueError) as work:
            router.build_redacted_alert('sample-repo', ' ', 'budget_reached', state_revision='rev-1')
        self.assertEqual(str(work.exception), 'empty_work_ref')
        with self.assertRaises(ValueError) as revision:
            router.build_redacted_alert('sample-repo', 'work-17', 'budget_reached', state_revision=' ')
        self.assertEqual(str(revision.exception), 'empty_state_revision')

    def test_raw_context_secrets_are_stripped(self):
        raw = {key: f'LEAK_{key}_MARKER' for key in _LEAK_KEYS}
        raw['note'] = 'benign-note'
        raw['nested'] = {'diff': 'LEAK_nested_MARKER'}
        alert = router.build_redacted_alert(
            'sample-repo', 'work-17', 'opinion_blocking', state_revision='rev-4',
            summary_label='blocking opinion waits LEAK_diff_MARKER', raw_context=raw, now_ts=12.5,
        )
        encoded = json.dumps(alert)
        for key in _LEAK_KEYS:
            self.assertNotIn(key, alert)
            self.assertNotIn(f'LEAK_{key}_MARKER', encoded)
        self.assertNotIn('LEAK_nested_MARKER', encoded)
        self.assertNotIn('benign-note', encoded)
        self.assertEqual(alert['schema'], router.REDACTED_ALERT_SCHEMA)
        self.assertEqual(alert['timestamp'], 12.5)
        self.assertNotIn('LEAK_diff_MARKER', alert['summary_label'])

    def test_summary_clips_and_defaults(self):
        alert = router.build_redacted_alert(
            'sample-repo', 'work-17', 'blocked_overdue', state_revision='rev-8',
            summary_label=('A' * 70) + '\n' + ('B' * 30), now_ts=3,
        )
        self.assertEqual(len(alert['summary_label']), 80)
        self.assertNotIn('\n', alert['summary_label'])
        self.assertEqual(alert['deep_link'], '/#view-mobile')
        blank = router.build_redacted_alert(
            'sample-repo', 'work-17', 'quorum_ready_for_accept', state_revision='rev-8',
            summary_label='  ', now_ts=3,
        )
        self.assertEqual(blank['summary_label'], 'quorum_ready_for_accept on work-17')
        self.assertEqual(len(router.MEANINGFUL_ALERT_KINDS), 5)

class AlertDedupTests(unittest.TestCase):
    def test_same_revision_and_cooldown_are_suppressed(self):
        gate = router.AlertDedupRouter(cooldown_sec=30)
        first = _sample_alert(state_revision='rev-1')
        self.assertTrue(gate.should_emit(first, now_ts=100))
        self.assertFalse(gate.should_emit(first, now_ts=1000))
        advanced = _sample_alert(state_revision='rev-2')
        self.assertFalse(gate.should_emit(advanced, now_ts=129.9))
        self.assertTrue(gate.should_emit(advanced, now_ts=130))
        self.assertFalse(gate.should_emit(advanced, now_ts=159))
        self.assertTrue(gate.should_emit(_sample_alert(state_revision='rev-3'), now_ts=160))
        self.assertTrue(gate.should_emit(_sample_alert(work_ref='work-18'), now_ts=160))

class SignedWebhookTests(unittest.TestCase):
    def setUp(self):
        _WebhookCapture.packet = {}
        _WebhookCapture.response_status = 204
        self.server, self.url = _start_server()

    def tearDown(self):
        _stop_server(self.server)

    def test_generic_loopback_signature(self):
        with self.assertRaises(ValueError) as caught:
            router.format_webhook_payload(_sample_alert(), card_format='email')
        self.assertEqual(str(caught.exception), 'unsupported_webhook_card_format')
        alert = _sample_alert()
        secret = 'pool-alpha-hook'
        copied = router.format_webhook_payload(alert, card_format='generic')
        self.assertEqual(copied, alert)
        self.assertIsNot(copied, alert)
        result = router.send_signed_webhook(self.url, alert, secret=secret, timeout_sec=5)
        packet = _WebhookCapture.packet
        expected = _hmac_sha256(packet['body'], secret, packet['timestamp'])
        self.assertEqual(packet['signature'], expected)
        self.assertEqual(result['signature'], expected)
        self.assertTrue(result['delivered'])
        self.assertEqual(result['status_code'], 204)
        payload = json.loads(packet['body'])
        self.assertEqual(payload['schema'], router.REDACTED_ALERT_SCHEMA)
        self.assertEqual(payload['work_ref'], 'work-17')
        self.assertNotIn('msg_type', payload)

    def test_im_card_loopback_signature(self):
        alert = _sample_alert(deep_link='/#view-mobile')
        result = router.send_signed_webhook(
            self.url, alert, secret='pool-alpha-hook', card_format='im_card',
            base_url='https://peer-device.example/', timeout_sec=5,
        )
        packet = _WebhookCapture.packet
        expected = _hmac_sha256(packet['body'], 'pool-alpha-hook', packet['timestamp'])
        self.assertEqual(packet['signature'], expected)
        self.assertTrue(result['delivered'])
        body = json.loads(packet['body'])
        card = body['card']
        self.assertEqual(body['msg_type'], 'interactive_card')
        self.assertEqual(card['title'], '[sample-repo] awaiting_owner')
        self.assertEqual(card['action_url'], 'https://peer-device.example/#view-mobile')
        self.assertEqual(card['summary'], alert['summary_label'])
        self.assertEqual(card['state_revision'], 'rev-1')
        self.assertTrue(card['redacted'])

class WebPushCryptoTests(unittest.TestCase):
    def tearDown(self):
        router._FORCE_DISABLE_CRYPTO = False

    def test_rfc8291_decrypts_with_subscriber_key(self):
        router._FORCE_DISABLE_CRYPTO = False
        if not router.has_webpush_crypto():
            self.skipTest("optional [mobile-crypto] dependency 'cryptography' not installed")
        self.assertTrue(router.has_webpush_crypto())
        ua_private = _generate_p256()
        ua_public = _public_uncompressed(ua_private)
        auth, plaintext = bytes(range(16)), b'redacted-mobile-alert'
        blob = router.encrypt_rfc8291_aes128gcm(
            plaintext, subscriber_p256dh_b64=_b64url(ua_public),
            subscriber_auth_b64=_b64url(auth), record_size=4096,
        )
        self.assertEqual(blob[20], 65)
        self.assertEqual(struct.unpack('>I', blob[16:20])[0], 4096)
        self.assertEqual(len(blob), 86 + len(plaintext) + 1 + 16)
        self.assertNotIn(plaintext, blob)
        padded = _decrypt_aes128gcm(blob, ua_private, ua_public, auth)
        self.assertEqual(padded, plaintext + b'\x02')

    def test_vapid_es256_jwt_verifies(self):
        router._FORCE_DISABLE_CRYPTO = False
        if not router.has_webpush_crypto():
            self.skipTest("optional [mobile-crypto] dependency 'cryptography' not installed")
        private = _generate_p256()
        issued = 1700000000
        ticket = router.build_vapid_jwt(
            _PUSH_AUDIENCE, subject=_PUSH_SUBJECT, vapid_private_key_pem=_pem_private(private),
            ttl_sec=3600, now_ts=issued,
        )
        _check_vapid(ticket, private, issued)
        self.assertIn('vapid t=', ticket['authorization'])

    def test_force_disable_fails_closed(self):
        router._FORCE_DISABLE_CRYPTO = True
        self.assertFalse(router.has_webpush_crypto())
        err = router.NotificationCapabilityError()
        self.assertEqual(err.code, 'capability_missing')
        with self.assertRaises(router.NotificationCapabilityError) as first:
            router.encrypt_rfc8291_aes128gcm(b'body', subscriber_p256dh_b64='AAAA', subscriber_auth_b64='BBBB')
        self.assertEqual(first.exception.code, 'capability_missing')
        with self.assertRaises(router.NotificationCapabilityError) as second:
            router.build_vapid_jwt(_PUSH_AUDIENCE, subject=_PUSH_SUBJECT, vapid_private_key_pem='not-a-key')
        self.assertEqual(second.exception.code, 'capability_missing')
        with self.assertRaises(router.NotificationCapabilityError) as third:
            router._require_crypto()
        self.assertEqual(third.exception.code, 'capability_missing')
