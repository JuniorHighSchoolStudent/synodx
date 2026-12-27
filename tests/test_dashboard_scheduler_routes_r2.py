"""旧版 /turns 与 /voice/intake 在 observe 项目上统一拒绝 work 模式。"""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.orchestration.projects.onboarded_project_registry import register_onboarded_project

TOKEN = 'observe-session'


class ObserveWorkRejectedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'observe-proj'
        self.root.mkdir()
        self.config_path = self.root / 'coordination' / 'project-config.json'
        self.config_path.parent.mkdir(parents=True)
        self.config_path.write_text(json.dumps({
            'schema': 'project-coop-config/1', 'mode': 'observe',
            'enforce_pool_gates': False, 'default_pool_enabled': True}), encoding='utf-8')
        self.registry = Path(self.temp.name) / 'registry.json'
        register_onboarded_project('observe-proj', self.root, self.config_path, 'observe', 0,
                                   registry_path=self.registry)
        self.global_path = Path(self.temp.name) / 'global.json'
        executors = self.root / '.synodx' / 'turn-executors.json'
        executors.parent.mkdir(parents=True)
        row = {'pool': 'local', 'modes': ['ask', 'work'], 'argv_template': ['python', '-c', 'pass'],
               'skip_which_check': True, 'declared_readonly': True}
        executors.write_text(json.dumps([row]), encoding='utf-8')
        self.server, _ = make_dashboard_server(
            self.root, port=0, session_token=TOKEN, global_config_path=self.global_path,
            project_config_path=self.config_path, registry_path=self.registry)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = 'http://127.0.0.1:%s' % self.server.server_port

    def tearDown(self):
        self.server.coop_state['task_bridge'].stop(timeout_sec=3)
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temp.cleanup()

    def _request(self, path, body):
        data = json.dumps(body).encode('utf-8')
        headers = {'Content-Type': 'application/json', 'X-Synodx-Session-Token': TOKEN}
        req = Request(self.base + path, data=data, headers=headers, method='POST')
        try:
            with urlopen(req, timeout=20) as resp:
                return resp.status, resp.read().decode('utf-8')
        except HTTPError as error:
            return error.code, error.read().decode('utf-8')

    def test_turn_create_work_is_rejected_for_observe_project(self):
        status, raw = self._request('/api/v1/turns', {'prompt': 'apply write', 'mode': 'work'})
        self.assertEqual((status, json.loads(raw)['error']), (403, 'project_observe_only'))

    def test_voice_intake_work_is_rejected_for_observe_project(self):
        body = {'raw_transcript': '请写入项目', 'submit_as_help_request': True,
                'dispatch_turn': True, 'mode': 'work', 'title': 'Observe work'}
        status, raw = self._request('/api/v1/voice/intake', body)
        self.assertEqual((status, json.loads(raw)['error']), (403, 'project_observe_only'))


if __name__ == '__main__':
    unittest.main()
