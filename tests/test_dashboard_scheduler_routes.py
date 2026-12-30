"""调度路由 HTTP 合同：公开实时版本、确定性幂等、审批零执行、隔离解除与 viewer 脱敏。"""
from __future__ import annotations

import json, os, subprocess, tempfile, threading, time, unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from synodx.interfaces.dashboard import dashboard_scheduler_routes as routes
from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.policy.lifecycle.device_pairing_policy import default_device_ledger_path
from synodx.orchestration.mobile.mobile_task_turn_isolation import record_worktree_isolation
from synodx.orchestration.mobile.mobile_task_turn_store import get_task_turn, resolve_turn_store_dir
from synodx.orchestration.projects.onboarded_project_registry import register_onboarded_project

SESSION = 'sched-session'
EXECUTOR = {'pool': 'pool-a', 'modes': ['ask', 'work'], 'argv_template': ['python', '-c', 'pass'], 'skip_which_check': True, 'model_id': 'model-a', 'declared_readonly': True}

def _bearer(token):
    return {'Authorization': 'Bearer ' + token}

def _wait(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return False

def _executor_ok(_spec, _prompt, _root, cancel_event=None, frozen_prompt=None):
    return {'ok': True, 'cancelled': False, 'reply_text': 'done', 'exit_code': 0, 'error_code': None, 'stderr_excerpt': '', 'duration_ms': 1}

class SchedulerRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'proj'
        self.root.mkdir()
        self._git('init', '-q')
        (self.root / 'README.md').write_text('# proj\n', encoding='utf-8')
        self._key_ctx = None
        self.config = self.root / '.git' / 'synodx' / 'project-config.json'
        self.config.parent.mkdir(parents=True, exist_ok=True)
        from tests._owner_auth_helper import isolated_owner_key, test_mode_auth
        self._key_ctx = isolated_owner_key(Path(self.temp.name))
        self.owner_key_path = self._key_ctx.__enter__()
        self.config.write_text(json.dumps({
            'schema': 'project-coop-config/1', 'project_id': 'sched-proj', 'mode': 'active',
            'mode_authorization': test_mode_auth(self.root, 'sched-proj', key_path=self.owner_key_path),
            'enforce_pool_gates': False, 'default_pool_enabled': True,
            'scheduler_routing': {'default_preferred_pool': 'pool-b'}}), encoding='utf-8')
        self._write_executors(self.root)
        self.registry = self.root / 'registry.json'
        register_onboarded_project('sched-proj', self.root, self.config, 'active', 0, registry_path=self.registry)
        self.outside = tempfile.TemporaryDirectory()
        self.nogit = Path(self.outside.name)
        self._write_executors(self.nogit)
        register_onboarded_project('sched-nogit', self.nogit, self.nogit / 'missing.json', 'observe', 0, registry_path=self.registry)
        self._git('add', '.')
        self._git('commit', '-qm', 'init')
        self.ledger = default_device_ledger_path(self.root)
        self.server, self.thread, self.base = None, None, ''

    def tearDown(self):
        if self.server is not None:
            self.server.coop_state['task_bridge'].stop(timeout_sec=3)
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)
        if self._key_ctx is not None:
            self._key_ctx.__exit__(None, None, None)
        self.temp.cleanup()
        self.outside.cleanup()

    def _git(self, *args):
        env = {**os.environ, 'GIT_AUTHOR_NAME': 'sched', 'GIT_AUTHOR_EMAIL': 's@e', 'GIT_COMMITTER_NAME': 'sched', 'GIT_COMMITTER_EMAIL': 's@e'}
        subprocess.run(['git', '-C', str(self.root), *args], check=True, capture_output=True, env=env)

    def _write_executors(self, root):
        base = (Path(root) / '.git' / 'synodx') if (Path(root) / '.git').is_dir() else (Path(root) / '.synodx')
        base.mkdir(parents=True, exist_ok=True)
        rows = [EXECUTOR, {**EXECUTOR, 'pool': 'pool-b', 'model_id': 'model-b'}]
        (base / 'turn-executors.json').write_text(json.dumps(rows), encoding='utf-8')

    def _start(self, **kwargs):
        kwargs.setdefault('global_config_path', Path(self.temp.name) / 'global.json')
        self.server, _token = make_dashboard_server(self.root, port=0, session_token=SESSION, device_ledger_path=self.ledger, enable_device_pairing=True, secure_transport=True, registry_path=self.registry, **kwargs)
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
        req = Request(self.base + path, data=data, headers=headers, method='POST' if data is not None else 'GET')
        try:
            with urlopen(req, timeout=20) as resp:
                return resp.status, resp.read().decode('utf-8')
        except HTTPError as error:
            return error.code, error.read().decode('utf-8')

    def _pair(self, role):
        status, raw = self.request('/api/v1/pair/challenge', {'role': role, 'ttl_sec': 60}, SESSION)
        self.assertEqual(status, 200)
        challenge = json.loads(raw)
        body = {'challenge_id': challenge['challenge_id'], 'one_time_code': challenge['one_time_code'], 'device_label': role}
        status, raw = self.request('/api/v1/pair/complete', body)
        self.assertEqual(status, 200)
        return json.loads(raw)

    def _live(self):
        status, raw = self.request('/api/v1/scheduler/routing', token=SESSION)
        self.assertEqual(status, 200)
        return json.loads(raw)['projects'][0]['live_revision']

    def _turn(self, turn_id):
        return get_task_turn(self.root, turn_id) or {}
    def test_live_revision_dispatch_idempotency_and_conflicts(self):
        self._start()
        live = self._live()
        self.assertEqual(len(live), 40)
        body = {'prompt': 'hello', 'route': 'direct_turn', 'mode': 'ask', 'idempotency_key': 'k1', 'expected_revision': live}
        status, raw = self.request('/api/v1/scheduler/dispatch', body, SESSION)
        self.assertEqual(status, 200)
        first = json.loads(raw)
        self.assertEqual((first['deduplicated'], first['turn']['status']), (False, 'queued'))
        replay = json.loads(self.request('/api/v1/scheduler/dispatch', body, SESSION)[1])
        self.assertEqual((replay['deduplicated'], replay['turn']['turn_id']), (True, first['turn']['turn_id']))
        status, raw = self.request('/api/v1/scheduler/dispatch', dict(body, prompt='changed'), SESSION)
        self.assertEqual((status, json.loads(raw)['error']), (409, 'idempotency_payload_conflict'))
        status, raw = self.request('/api/v1/scheduler/dispatch', dict(body, idempotency_key='k2', expected_revision='0' * 40), SESSION)
        self.assertEqual((status, json.loads(raw)['error']), (409, 'revision_conflict'))

    def test_follow_default_and_explicit_pool_digest_conflict(self):
        from tests._owner_auth_helper import test_mode_auth
        self.config.write_text(json.dumps({
            'schema': 'project-coop-config/1', 'project_id': 'sched-proj', 'mode': 'active',
            'mode_authorization': test_mode_auth(self.root, 'sched-proj', key_path=self.owner_key_path),
            'enforce_pool_gates': False, 'default_pool_enabled': True,
            'scheduler_routing': {'default_preferred_pool': 'pool-a'}}), encoding='utf-8')
        self._start()
        base = {'prompt': 'p', 'route': 'direct_turn', 'mode': 'ask', 'idempotency_key': 'k-pool', 'expected_revision': self._live()}
        self.assertEqual(self.request('/api/v1/scheduler/dispatch', {**base, 'requested_pool': '__follow_default__'}, SESSION)[0], 200)
        status, raw = self.request('/api/v1/scheduler/dispatch', {**base, 'requested_pool': 'pool-a'}, SESSION)
        self.assertEqual((status, json.loads(raw)['error']), (409, 'idempotency_payload_conflict'))
        alias = {**base, 'idempotency_key': 'k-alias'}
        self.assertEqual(self.request('/api/v1/scheduler/dispatch', {**alias, 'preferred_pool': 'pool-a'}, SESSION)[0], 200)
        status, raw = self.request('/api/v1/scheduler/dispatch', {**alias, 'requested_pool': 'pool-a'}, SESSION)
        self.assertEqual((status, json.loads(raw)['deduplicated']), (200, True))

    def test_approve_digest_route_validation_and_mismatch(self):
        self._start()
        body = {'prompt': 'ap-digest', 'route': 'approval_gated', 'mode': 'work', 'idempotency_key': 'ap-digest', 'expected_revision': self._live()}
        turn = json.loads(self.request('/api/v1/scheduler/dispatch', body, SESSION)[1])['turn']
        for digest, expected in ((7, (400, 'approval_digest_invalid')), ('bad', (409, 'approval_digest_mismatch'))):
            status, raw = self.request('/api/v1/scheduler/approve', {'turn_id': turn['turn_id'], 'action': 'allow_once', 'approval_digest': digest}, SESSION)
            self.assertEqual((status, json.loads(raw)['error']), expected)

    def test_non_git_project_revision_unknown_rejects_dispatch(self):
        self._start()
        status, raw = self.request('/api/v1/scheduler/routing?project=sched-nogit', token=SESSION)
        self.assertEqual(status, 200)
        row = {item['project_id']: item for item in json.loads(raw)['projects']}['sched-nogit']
        self.assertEqual((row['revision_status'], row['live_revision']), ('unknown', None))
        body = {'project_id': 'sched-nogit', 'prompt': 'x', 'idempotency_key': 'k9', 'expected_revision': 'a' * 40}
        status, raw = self.request('/api/v1/scheduler/dispatch', body, SESSION)
        self.assertEqual((status, json.loads(raw)['error']), (409, 'revision_unknown'))

    def test_approval_gated_zero_exec_owner_allow_and_deny(self):
        calls = []
        def spy(spec, prompt, root, cancel_event=None, frozen_prompt=None):
            calls.append(frozen_prompt or prompt)
            return _executor_ok(spec, prompt, root)
        self._start(auto_start_task_bridge=True, turn_executor_fn=spy)
        body = {'prompt': 'approve me', 'route': 'approval_gated', 'mode': 'work', 'idempotency_key': 'ap1', 'expected_revision': self._live()}
        turn = json.loads(self.request('/api/v1/scheduler/dispatch', body, SESSION)[1])['turn']
        self.assertEqual((turn['status'], turn['approved_pool']), ('awaiting_approval', 'pool-b'))
        time.sleep(0.3)
        self.assertEqual(calls, [])
        operator = self._pair('operator')
        approve = {'turn_id': turn['turn_id'], 'action': 'allow_once'}
        self.assertEqual(self.request('/api/v1/scheduler/approve', approve, extra=_bearer(operator['device_token']))[0], 403)
        status, raw = self.request('/api/v1/scheduler/approve', approve, SESSION)
        self.assertEqual((status, json.loads(raw)['turn']['status']), (200, 'queued'))
        self.assertTrue(_wait(lambda: self._turn(turn['turn_id']).get('status') == 'completed'))
        self.assertEqual(len(calls), 1)
        deny_turn = json.loads(self.request('/api/v1/scheduler/dispatch', dict(body, idempotency_key='ap2'), SESSION)[1])['turn']
        status, raw = self.request('/api/v1/scheduler/approve', {'turn_id': deny_turn['turn_id'], 'action': 'deny'}, SESSION)
        denied = json.loads(raw)['turn']
        self.assertEqual((status, denied['status'], denied['error_code']), (200, 'cancelled', 'approval_denied'))
        self.assertEqual(len(calls), 1)

    def test_isolation_clear_owner_only_and_cross_isolation(self):
        self._start()
        turns = resolve_turn_store_dir(self.root)
        first = record_worktree_isolation(turns, project_id='sched-proj', worktree_path=str(self.root / 'wt'), turn_id='trn-x', attempt_id='att-1', pool_id='pool-a', reason='test')
        fields = {'project_id': 'sched-proj', 'isolation_id': first['isolation_id'], 'attempt_id': 'att-1', 'expected_revision': first['isolation_revision'], 'idempotency_key': 'clear-1', 'reason': 'ok'}
        operator = self._pair('operator')
        self.assertEqual(self.request('/api/v1/scheduler/isolation/clear', fields, extra=_bearer(operator['device_token']))[0], 403)
        status, raw = self.request('/api/v1/scheduler/isolation/clear', dict(fields, isolation_id='iso-wrong'), SESSION)
        self.assertEqual((status, json.loads(raw)['error']), (409, 'isolation_revision_conflict'))
        status, raw = self.request('/api/v1/scheduler/isolation/clear', fields, SESSION)
        self.assertEqual((status, json.loads(raw)['ok']), (200, True))
        record_worktree_isolation(turns, project_id='sched-proj', worktree_path=str(self.root / 'wt'), turn_id='trn-y', attempt_id='att-2', pool_id='pool-a', reason='again')
        status, raw = self.request('/api/v1/scheduler/isolation/clear', fields, SESSION)
        self.assertTrue(json.loads(raw)['idempotent_replay'])
        status, raw = self.request('/api/v1/scheduler/isolation/clear', dict(fields, idempotency_key='clear-2'), SESSION)
        self.assertEqual((status, json.loads(raw)['error']), (409, 'isolation_revision_conflict'))

    def test_mode_promotion_requires_owner(self):
        self._start()
        operator = self._pair('operator')
        body = {'patch': {'mode': 'active'}, 'target_scope': 'project', 'project_id': 'sched-nogit'}
        status, raw = self.request('/api/v1/config/apply', body, extra=_bearer(operator['device_token']))
        self.assertEqual((status, json.loads(raw)['error']), (403, 'owner_required'))

    def test_viewer_routing_response_is_redacted(self):
        self._start()
        viewer = self._pair('viewer')
        status, raw = self.request('/api/v1/scheduler/routing', extra=_bearer(viewer['device_token']))
        body = json.loads(raw)
        self.assertEqual((status, body['viewer_redacted'], 'default_preferred_pool' in body['scheduler_routing']), (200, True, False))
        for secret in ('pool-a', 'pool-b', 'model-a', 'model-b', 'python'):
            self.assertNotIn(secret, raw)
        status, raw = self.request('/api/v1/scheduler/routing', token=SESSION)
        self.assertIn('default_preferred_pool', json.loads(raw)['scheduler_routing'])

    def test_non_selected_project_uses_registered_config_path_for_inspection(self):
        custom = Path(self.outside.name) / 'custom.json'
        custom.write_text(json.dumps({'schema': 'project-coop-config/1', 'mode': 'active', 'enforce_pool_gates': False, 'default_pool_enabled': True, 'pool_usage_weights': {'pool-a': 3}}), encoding='utf-8')
        register_onboarded_project('sched-nogit', self.nogit, custom, 'observe', 0, registry_path=self.registry)
        self._start()
        with patch.object(routes, 'inspect_project_executors', wraps=routes.inspect_project_executors) as spy:
            self.assertEqual(self.request('/api/v1/scheduler/routing', token=SESSION)[0], 200)
        calls = [(Path(call.args[0]).resolve(), call.args[1].get('pool_usage_weights')) for call in spy.call_args_list]
        self.assertIn((self.nogit.resolve(), {'pool-a': 3.0}), calls)

    def test_routing_fails_closed_on_selected_project_config_error(self):
        broken = Path(self.outside.name) / 'broken.json'
        broken.write_text('{corrupt', encoding='utf-8')
        register_onboarded_project('sched-nogit', self.nogit, broken, 'observe', 0, registry_path=self.registry)
        self._start()
        self.assertEqual(self.request('/api/v1/scheduler/routing?project=sched-proj', token=SESSION)[0], 200)
        status, raw = self.request('/api/v1/scheduler/routing?project=sched-nogit', token=SESSION)
        self.assertEqual((status, json.loads(raw).get('error')), (500, 'config_unavailable'))
        with patch.object(routes, 'load_effective_config', side_effect=OSError('disk_io')):
            status, raw = self.request('/api/v1/scheduler/routing?project=sched-proj', token=SESSION)
        self.assertEqual((status, json.loads(raw).get('error')), (500, 'config_unavailable'))

if __name__ == '__main__':
    unittest.main()
