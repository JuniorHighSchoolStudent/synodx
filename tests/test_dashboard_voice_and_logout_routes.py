"""仪表盘语音路由、扫描链接与设备登出的 HTTP 合同测试。"""
from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.policy.lifecycle.device_pairing_policy import default_device_ledger_path
from synodx.interfaces.remote.qr_matrix_svg import render_qr_svg
from synodx.orchestration.scheduler.voice_input_intake import clean_oral_transcript


def _header(headers, name):
    folded = name.lower()
    for key, value in headers.items():
        if key.lower() == folded:
            return value
    return ''


def _bearer(token):
    return {'Authorization': 'Bearer ' + token}


def _event_types(server):
    events = server.coop_state['cursor_buffer'].wait_for_after(0, timeout=0.01)
    return [item['event_type'] for item in events]


class VoiceAndLogoutRouteTests(unittest.TestCase):
    def setUp(self):
        keys = ('SYNODX_NO_BROWSER', 'SYNODX_WATCHDOG_TELEMETRY_PATH')
        self._saved = {key: os.environ.get(key) for key in keys}
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        os.environ['SYNODX_NO_BROWSER'] = '1'
        os.environ['SYNODX_WATCHDOG_TELEMETRY_PATH'] = str(self.root / 'watchdog.json')
        self.ledger = default_device_ledger_path(self.root)
        self.server = None
        self.thread = None
        self.token = 'route-session'
        self.base = ''
        self._start()

    def tearDown(self):
        self._stop()
        self.temp.cleanup()
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _stop(self):
        server, self.server = self.server, None
        if server is None:
            return
        server.shutdown()
        server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)

    def _start(self):
        self.server, self.token = make_dashboard_server(
            self.root, port=0, session_token=self.token, device_ledger_path=self.ledger,
            enable_device_pairing=True, secure_transport=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = 'http://127.0.0.1:%s' % self.server.server_port

    def request(self, path, body=None, token=None, extra=None):
        headers, data = {}, None
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        if token is not None:
            headers['X-Synodx-Session-Token'] = token
        if extra:
            headers.update(extra)
        method = 'POST' if body is not None else 'GET'
        req = Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=20) as resp:
                return resp.status, resp.read().decode('utf-8'), dict(resp.headers)
        except HTTPError as error:
            return error.code, error.read().decode('utf-8'), dict(error.headers)

    def _pair(self, role):
        status, raw, _headers = self.request('/api/v1/pair/challenge', {'role': role, 'ttl_sec': 60}, self.token)
        self.assertEqual(status, 200)
        challenge = json.loads(raw)
        body = {
            'challenge_id': challenge['challenge_id'], 'one_time_code': challenge['one_time_code'],
            'device_label': 'android-browser',
        }
        status, raw, headers = self.request('/api/v1/pair/complete', body)
        self.assertEqual(status, 200)
        paired = json.loads(raw)
        paired['set_cookie'] = _header(headers, 'Set-Cookie')
        paired['challenge'] = challenge
        return paired

    def test_challenge_scan_url_and_persistent_cookie(self):
        paired = self._pair('operator')
        challenge = paired['challenge']
        scan = challenge['scan_url']
        parsed = urlsplit(scan)
        query = parse_qs(parsed.query)
        self.assertEqual(parsed.scheme, 'http')
        self.assertEqual(parsed.fragment, 'view-mobile')
        self.assertEqual(query.get('pair_cid'), [challenge['challenge_id']])
        self.assertEqual(query.get('pair_code'), [challenge['one_time_code']])
        self.assertIn('qr_payload', challenge)
        self.assertIn('<svg', challenge['qr_svg'])
        self.assertEqual(challenge['qr_svg'], render_qr_svg(scan))
        cookie = paired['set_cookie']
        self.assertIn('Max-Age=2592000', cookie)
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=Lax', cookie)
        self.assertIn('; Secure', cookie)
        self.assertIn('synodx_device_token=' + paired['device_token'], cookie)

    def test_logout_clears_cookie_and_revokes_device(self):
        paired = self._pair('owner')
        token = paired['device_token']
        extra = _bearer(token)
        extra['Cookie'] = 'synodx_device_token=' + token
        status, raw, headers = self.request('/api/v1/devices/logout', {'revoke_current': True}, extra=extra)
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertEqual(body['ok'], True)
        self.assertEqual(body['logged_out'], True)
        self.assertEqual(body['revoked_device_id'], paired['device_id'])
        cookie = _header(headers, 'Set-Cookie')
        self.assertIn('synodx_device_token=', cookie)
        self.assertNotIn(token, cookie)
        self.assertIn('Max-Age=0', cookie)
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=Lax', cookie)
        self.assertIn('; Secure', cookie)
        self.assertIn('device_revoked', _event_types(self.server))
        again = self.request('/api/v1/voice/capabilities', extra=_bearer(token))
        self.assertIn(again[0], (401, 403))

    def test_voice_capabilities_enforce_authorize_read(self):
        denied = self.request('/api/v1/voice/capabilities')
        self.assertEqual(denied[0], 403)
        self.assertEqual(json.loads(denied[1])['error'], 'forbidden_csrf_token')
        allowed = self.request('/api/v1/voice/capabilities', token=self.token)
        self.assertEqual(allowed[0], 200)
        payload = json.loads(allowed[1])
        self.assertIn('available', payload)
        self.assertIsInstance(payload['backends'], list)
        self.assertEqual(payload['local_only'], True)
        self.assertEqual(payload['cloud_upload'], False)
        viewer = self._pair('viewer')
        via_device = self.request('/api/v1/voice/capabilities', extra=_bearer(viewer['device_token']))
        self.assertEqual(via_device[0], 200)

    def test_voice_intake_saves_raw_and_opens_help_request(self):
        operator = self._pair('operator')
        raw = '呃，那个，帮我检查构建'
        expected = clean_oral_transcript(raw, locale='zh-CN')
        body = {
            'raw_transcript': raw, 'source': 'keyboard_dictation', 'locale': 'zh-CN',
            'submit_as_help_request': True, 'work_ref': 'work-voice', 'title': 'Voice help',
            'options': ['keep', 'drop'], 'context_refs': ['ctx-voice'],
        }
        status, text, _headers = self.request('/api/v1/voice/intake', body, extra=_bearer(operator['device_token']))
        self.assertEqual(status, 200)
        saved = json.loads(text)
        self.assertEqual(saved['raw_transcript'], expected['raw_transcript'])
        self.assertEqual(saved['cleaned_text'], expected['cleaned_text'])
        self.assertNotEqual(saved['raw_transcript'], saved['cleaned_text'])
        self.assertEqual(saved['help_request']['status'], 'open')
        self.assertEqual(saved['help_request']['question'], saved['cleaned_text'])
        self.assertEqual(saved['help_request']['role_id'], operator['device_id'])
        listed = self.request('/api/v1/voice/intakes?limit=5', token=self.token)
        self.assertEqual(listed[0], 200)
        self.assertEqual(json.loads(listed[1])['intakes'][0]['raw_transcript'], raw)
        inbox = self.request('/api/v1/inbox', token=self.token)
        helps = json.loads(inbox[1])['help_requests']
        match = [item for item in helps if item.get('help_id') == saved['help_request']['help_id']]
        self.assertEqual(match[0]['status'], 'open')
        self.assertIn('voice_blurt_received', _event_types(self.server))

    def test_transcribe_fails_closed_without_local_stt(self):
        operator = self._pair('operator')
        audio = base64.b64encode(b'not-a-real-audio-clip').decode('ascii')
        missing = {'available': False, 'backends': [], 'local_only': True, 'cloud_upload': False, 'tiers': []}
        target = 'synodx.orchestration.scheduler.voice_input_intake.detect_local_stt_backends'
        with patch(target, return_value=missing):
            status, text, _headers = self.request(
                '/api/v1/voice/transcribe',
                {'audio_b64': audio, 'filename': 'clip.webm', 'locale': 'zh-CN'},
                extra=_bearer(operator['device_token']))
        self.assertEqual(status, 501)
        self.assertEqual(json.loads(text)['error'], 'capability_missing')
        bad = self.request('/api/v1/voice/transcribe', {'audio_b64': '@@@'}, extra=_bearer(operator['device_token']))
        self.assertEqual(bad[0], 400)
        self.assertEqual(json.loads(bad[1])['error'], 'invalid_audio_payload')
