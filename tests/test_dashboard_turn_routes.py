"""仪表盘任务回合路由的鉴权、入队与桥接恢复合同测试。"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.policy.lifecycle.device_pairing_policy import default_device_ledger_path
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn, update_task_turn
from synodx.orchestration.projects.onboarded_project_registry import register_onboarded_project


def _bearer(token):
    return {'Authorization': 'Bearer ' + token}


def _executor(_spec, _prompt, _root, cancel_event=None):
    return {
        'ok': True, 'cancelled': False, 'reply_text': 'bridge-reply', 'exit_code': 0,
        'error_code': None, 'stderr_excerpt': '', 'duration_ms': 1,
    }


def _wait(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return False


class TurnRouteTests(unittest.TestCase):
    def setUp(self):
        keys = ('SYNODX_NO_BROWSER', 'SYNODX_WATCHDOG_TELEMETRY_PATH')
        self._saved = {key: os.environ.get(key) for key in keys}
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        os.environ['SYNODX_NO_BROWSER'] = '1'
        os.environ['SYNODX_WATCHDOG_TELEMETRY_PATH'] = str(self.root / 'watchdog.json')
        self.ledger = default_device_ledger_path(self.root)
        self._write_runtime_files()
        self.server = None
        self.thread = None
        self.token = 'turn-session'
        self.base = ''
        self._start()

    def _write_runtime_files(self):
        cfg = self.root / 'coordination' / 'project-config.json'
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps({
            'schema': 'project-coop-config/1', 'enforce_pool_gates': False, 'default_pool_enabled': True,
        }), encoding='utf-8')
        exe = self.root / '.synodx' / 'turn-executors.json'
        exe.parent.mkdir(parents=True, exist_ok=True)
        row = {'pool': 'local', 'modes': ['ask', 'work'], 'argv_template': ['python', '-c', 'pass'],
               'skip_which_check': True, 'declared_readonly': True}
        exe.write_text(json.dumps([row]), encoding='utf-8')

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
        bridge = server.coop_state.get('task_bridge')
        if bridge is not None:
            bridge.stop(timeout_sec=3)
        server.shutdown()
        server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)

    def _start(self, **kwargs):
        self._stop()
        fields = {
            'session_token': self.token, 'device_ledger_path': self.ledger,
            'enable_device_pairing': True, 'secure_transport': True,
            'global_config_path': self.root / 'global' / 'config.json',
        }
        fields.update(kwargs)
        self.server, self.token = make_dashboard_server(self.root, port=0, **fields)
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
        body = {'challenge_id': challenge['challenge_id'], 'one_time_code': challenge['one_time_code'], 'device_label': role}
        status, raw, _headers = self.request('/api/v1/pair/complete', body)
        self.assertEqual(status, 200)
        paired = json.loads(raw)
        return paired

    def _turn(self, turn_id):
        _status, raw, _headers = self.request('/api/v1/turns', token=self.token)
        rows = json.loads(raw).get('turns') or []
        found = [item for item in rows if item.get('turn_id') == turn_id]
        return found[0] if found else {}

    def _events(self):
        events = self.server.coop_state['cursor_buffer'].wait_for_after(0, timeout=0.05)
        return events

    def test_viewer_can_get_but_not_post_or_cancel(self):
        denied = self.request('/api/v1/turns')
        self.assertEqual(denied[0], 403)
        viewer, operator = self._pair('viewer'), self._pair('operator')
        got = self.request('/api/v1/turns?limit=5', extra=_bearer(viewer['device_token']))
        self.assertEqual(got[0], 200)
        payload = json.loads(got[1])
        self.assertEqual(payload['turns'], [])
        self.assertIn('running', payload['bridge'])
        blocked = self.request('/api/v1/turns', {'prompt': 'viewer-ask'}, extra=_bearer(viewer['device_token']))
        self.assertEqual((blocked[0], json.loads(blocked[1])['error']), (403, 'insufficient_device_role'))
        created = self.request('/api/v1/turns', {'prompt': 'operator-ask', 'mode': 'ask'}, extra=_bearer(operator['device_token']))
        self.assertEqual(created[0], 200)
        turn = json.loads(created[1])['turn']
        self.assertEqual((turn['status'], turn['actor_id']), ('queued', operator['device_id']))
        veto = self.request('/api/v1/turns/cancel', {'turn_id': turn['turn_id']}, extra=_bearer(viewer['device_token']))
        self.assertEqual(veto[0], 403)
        cancelled = self.request('/api/v1/turns/cancel', {'turn_id': turn['turn_id'], 'reason': 'stop-it'}, extra=_bearer(operator['device_token']))
        self.assertEqual(cancelled[0], 200)
        saved = json.loads(cancelled[1])['turn']
        self.assertEqual((saved['status'], saved['error_code']), ('cancelled', 'stop-it'))

    def test_loopback_can_post_and_cancel(self):
        created = self.request('/api/v1/turns', {'prompt': 'loop-ask'}, token=self.token)
        self.assertEqual(created[0], 200)
        turn_id = json.loads(created[1])['turn']['turn_id']
        self.assertIn('turn_queued', [item['event_type'] for item in self._events()])
        cancelled = self.request('/api/v1/turns/cancel', {'turn_id': turn_id}, token=self.token)
        self.assertEqual(cancelled[0], 200)
        self.assertEqual(json.loads(cancelled[1])['turn']['status'], 'cancelled')
        self.assertIn('turn_cancelled', [item['event_type'] for item in self._events()])
        missing = self.request('/api/v1/turns/cancel', {'turn_id': 'missing-turn'}, token=self.token)
        self.assertEqual(missing[0], 404)

    def test_voice_intake_links_turn_and_completes(self):
        self._start(auto_start_task_bridge=True, turn_executor_fn=_executor)
        operator = self._pair('operator')
        body = {
            'raw_transcript': '请回答桥接测试', 'submit_as_help_request': True,
            'work_ref': 'work-turn', 'title': 'Turn help', 'mode': 'ask',
        }
        status, text, _headers = self.request('/api/v1/voice/intake', body, extra=_bearer(operator['device_token']))
        self.assertEqual(status, 200)
        saved = json.loads(text)
        turn = saved['turn']
        self.assertEqual(turn['help_id'], saved['help_request']['help_id'])
        self.assertEqual(turn['prompt'], saved['cleaned_text'])
        self.assertTrue(_wait(lambda: self._turn(turn['turn_id']).get('status') == 'completed'), self._turn(turn['turn_id']))
        self.assertEqual(self._turn(turn['turn_id'])['reply_text'], 'bridge-reply')
        blurt = [item['payload'] for item in self._events() if item['event_type'] == 'voice_blurt_received']
        self.assertEqual(blurt[-1].get('turn_id'), turn['turn_id'])

    def test_dispatch_turn_false_skips_creation(self):
        operator = self._pair('operator')
        body = {
            'raw_transcript': '只记求助不派发', 'submit_as_help_request': True, 'dispatch_turn': False, 'title': 'No turn',
        }
        status, text, _headers = self.request('/api/v1/voice/intake', body, extra=_bearer(operator['device_token']))
        self.assertEqual(status, 200)
        saved = json.loads(text)
        self.assertNotIn('turn', saved)
        self.assertTrue(saved['help_request']['help_id'])
        listed = json.loads(self.request('/api/v1/turns', token=self.token)[1])
        self.assertEqual(listed['turns'], [])
        blurt = [item['payload'] for item in self._events() if item['event_type'] == 'voice_blurt_received']
        self.assertIsNone(blurt[-1].get('turn_id'))

    def test_pause_defers_until_resume_wakes_bridge(self):
        self._start(auto_start_task_bridge=True, turn_executor_fn=_executor)
        pause = {
            'intent_type': 'set_dispatch_control', 'idempotency_key': 'pause-turn', 'expected_revision': 1,
            'payload': {'action': 'pause', 'reason': 'hold'},
        }
        self.assertEqual(self.request('/api/v1/intents', pause, token=self.token)[0], 200)
        created = self.request('/api/v1/turns', {'prompt': 'hold-please'}, token=self.token)
        self.assertEqual(created[0], 200)
        turn_id = json.loads(created[1])['turn']['turn_id']
        deferred = lambda: self._turn(turn_id).get('paused_deferred') is True and self._turn(turn_id).get('status') == 'queued'
        self.assertTrue(_wait(deferred), self._turn(turn_id))
        resume = {
            'intent_type': 'set_dispatch_control', 'idempotency_key': 'resume-turn', 'expected_revision': 2,
            'payload': {'action': 'resume', 'reason': 'go'},
        }
        self.assertEqual(self.request('/api/v1/intents', resume, token=self.token)[0], 200)
        done = lambda: self._turn(turn_id).get('status') == 'completed' and self._turn(turn_id).get('reply_text') == 'bridge-reply'
        self.assertTrue(_wait(done), self._turn(turn_id))

    def test_observe_mode_requires_declared_readonly_executor(self):
        registry = self.root / 'registry.json'
        cfg = self.root / 'coordination' / 'project-config.json'
        register_onboarded_project('turn-proj', self.root, cfg, 'observe', 0, registry_path=registry)
        exe = self.root / '.synodx' / 'turn-executors.json'
        exe.write_text(json.dumps([{'pool': 'local', 'modes': ['ask', 'work'],
                                    'argv_template': ['python', '-c', 'pass'], 'skip_which_check': True}]),
                       encoding='utf-8')
        self._start(auto_start_task_bridge=True, turn_executor_fn=_executor, registry_path=registry)
        created = self.request('/api/v1/turns', {'prompt': 'readonly probe'}, token=self.token)
        self.assertEqual(created[0], 200)
        turn_id = json.loads(created[1])['turn']['turn_id']
        failed = lambda: self._turn(turn_id).get('error_code') == 'executor_readonly_not_declared'
        self.assertTrue(_wait(failed), self._turn(turn_id))
        self.assertEqual(self._turn(turn_id)['status'], 'failed')

    def test_pending_approvals_survive_more_than_100_newer_completed_turns(self):
        self._start(auto_start_task_bridge=False)
        older = create_task_turn(self.root, prompt='older approval', initial_status='awaiting_approval', now_ts=1.0)
        for idx in range(105):
            done = create_task_turn(self.root, prompt=f'done-{idx}', now_ts=10.0 + idx)
            update_task_turn(self.root, done['turn_id'], {'status': 'completed'}, now_ts=10.5 + idx)
        status, raw, _headers = self.request('/api/v1/turns?limit=12', token=self.token)
        self.assertEqual(status, 200)
        payload = json.loads(raw)
        self.assertEqual(len(payload['turns']), 12)
        self.assertNotIn(older['turn_id'], {row['turn_id'] for row in payload['turns']})
        self.assertEqual([row['turn_id'] for row in payload['pending_approvals']], [older['turn_id']])
