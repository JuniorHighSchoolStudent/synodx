"""Multi-client mobile sync, RBAC, cursor replay, ETag, and HTTP MCP."""
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

_REQUIRE_PLAYWRIGHT = os.environ.get("COOP_REQUIRE_PLAYWRIGHT") == "1"
_PLAYWRIGHT_IMPORT_ERROR = None
try:
    from playwright.sync_api import sync_playwright
except (ImportError, ModuleNotFoundError) as exc:  # pragma: no cover
    sync_playwright = None
    _PLAYWRIGHT_IMPORT_ERROR = exc

from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.interfaces.dashboard.dashboard_snapshot_service import build_dashboard_snapshot
from synodx.policy.lifecycle.device_pairing_policy import DevicePairingError, default_device_ledger_path

_PATCH = {'pool_gates': {'pool-alpha': False}, 'pool_usage_weights': {'pool-alpha': 0.5}}
_HELP = {
    'work_ref': 'work-7', 'role_id': 'role-a', 'title': 'Choose', 'question': 'Which option?',
    'options': ['keep', 'drop'], 'context_refs': ['ctx-1'],
}


def _header(headers, name):
    folded = name.lower()
    for key, value in headers.items():
        if key.lower() == folded:
            return value
    return ''


def _bearer(token):
    return {'Authorization': 'Bearer ' + token}


class MobileSyncE2ETests(unittest.TestCase):
    def setUp(self):
        keys = ('SYNODX_NO_BROWSER', 'SYNODX_WATCHDOG_TELEMETRY_PATH', 'SYNODX_DASHBOARD_SERVICE_PATH')
        self._saved = {key: os.environ.get(key) for key in keys}
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        os.environ['SYNODX_NO_BROWSER'] = '1'
        os.environ['SYNODX_WATCHDOG_TELEMETRY_PATH'] = str(self.root / 'watchdog.json')
        os.environ['SYNODX_DASHBOARD_SERVICE_PATH'] = str(self.root / 'service.json')
        self.global_path = self.root / 'global.json'
        self.project_path = self.root / 'project.json'
        self.ledger = default_device_ledger_path(self.root)
        self.global_path.write_text(json.dumps({
            'pool_usage_weights': {'pool-alpha': 1.0}, 'pool_gates': {'pool-alpha': True},
        }), encoding='utf-8')
        self.server = None
        self.thread = None
        self.token = 'test-session'
        self.base = ''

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
        self.thread.join(timeout=5)

    def _start(self, **kwargs):
        self._stop()
        fields = {
            'global_config_path': self.global_path, 'project_config_path': self.project_path,
            'session_token': self.token, 'device_ledger_path': self.ledger,
            'enable_device_pairing': True, 'secure_transport': True,
        }
        fields.update(kwargs)
        self.server, self.token = make_dashboard_server(self.root, port=0, **fields)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = 'http://127.0.0.1:%s' % self.server.server_port

    def request(self, path, body=None, token=None, extra=None, base=None):
        headers, data = {}, None
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        if token is not None:
            headers['X-Synodx-Session-Token'] = token
        if extra:
            headers.update(extra)
        req = Request((base or self.base) + path, data=data, headers=headers)
        try:
            with urlopen(req, timeout=20) as resp:
                return resp.status, resp.read().decode('utf-8'), dict(resp.headers)
        except HTTPError as error:
            return error.code, error.read().decode('utf-8'), dict(error.headers)

    def _pair(self, role):
        status, raw, _headers = self.request('/api/v1/pair/challenge', {'role': role, 'ttl_sec': 60}, self.token)
        self.assertEqual(status, 200)
        challenge = json.loads(raw)
        self.assertIn('<svg', challenge['qr_svg'])
        body = {
            'challenge_id': challenge['challenge_id'], 'one_time_code': challenge['one_time_code'],
            'device_label': 'peer-device', 'device_pubkey': 'pk-' + role,
        }
        status, raw, headers = self.request('/api/v1/pair/complete', body)
        self.assertEqual(status, 200)
        paired = json.loads(raw)
        cookie = _header(headers, 'Set-Cookie')
        self.assertIn('synodx_device_token=%s' % paired['device_token'], cookie)
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=Lax', cookie)
        if self.server.coop_state.get('secure_transport'):
            self.assertIn('; Secure', cookie)
        return paired

    def _cursor(self, last_id=None):
        extra = {'Last-Event-ID': last_id} if last_id else None
        path = '/api/v1/events?once=1' if last_id else '/api/v1/events?once=1&cursor=1'
        status, raw, headers = self.request(path, token=self.token, extra=extra)
        self.assertEqual(status, 200)
        cursor = _header(headers, 'X-Synodx-Event-Cursor')
        for line in raw.splitlines():
            if line.startswith('id: '):
                cursor = line[4:].strip()
        return cursor, raw

    def test_bind_guard_hides_token_from_non_loopback(self):
        with self.assertRaises(DevicePairingError) as caught:
            make_dashboard_server(self.root, port=0, bind_host='10.9.8.7')
        self.assertEqual(caught.exception.code, 'unsafe_non_loopback_bind_rejected')
        self._start(bind_host='0.0.0.0')
        state = self.server.coop_state
        self.assertEqual(state['bind_host'], '0.0.0.0')
        self.assertEqual(state['device_ledger_path'], self.ledger)
        self.assertEqual(state['mcp_sessions'], set())
        self.assertTrue(state['cursor_buffer'].latest_cursor())
        status, html, _headers = self.request('/')
        self.assertEqual(status, 200)
        self.assertIn('content="test-session"', html)
        remote = 'http://127.0.0.2:%s' % self.server.server_port
        status, page, _headers = self.request('/', base=remote)
        self.assertEqual(status, 200)
        self.assertNotIn('test-session', page)
        denied = self.request('/api/v1/config/preview', {'patch': _PATCH, 'target_scope': 'project'}, self.token, base=remote)
        self.assertEqual((denied[0], json.loads(denied[1])['error']), (403, 'forbidden_csrf_token'))

    def test_snapshot_is_deterministic_and_pwa_assets_load(self):
        left = build_dashboard_snapshot(self.root, global_config_path=self.global_path, project_config_path=self.project_path)
        right = build_dashboard_snapshot(self.root, global_config_path=self.global_path, project_config_path=self.project_path)
        self.assertEqual(left, right)
        self.assertEqual(left['mobile_sync']['paired_devices_total'], 0)
        self.assertEqual(left['mobile_sync']['active_paired_devices'], 0)
        self.assertEqual(left['mobile_sync']['dispatch_state'], 'active')
        self._start()
        status, raw, headers = self.request('/manifest.webmanifest')
        self.assertEqual(status, 200)
        self.assertIn('manifest', _header(headers, 'Content-Type'))
        self.assertIn('SynodX', raw)
        self.assertIn('synodx-dashboard', raw)
        status, script, headers = self.request('/sw.js')
        self.assertEqual(status, 200)
        self.assertIn('javascript', _header(headers, 'Content-Type'))
        self.assertIn('fetch', script)
        legacy = self.request('/api/v1/events?once=1', token=self.token)
        self.assertTrue(legacy[1].startswith('event: snapshot\ndata: '))

    def test_pairing_cookie_bearer_and_role_matrix(self):
        self._start()
        viewer, operator, owner = self._pair('viewer'), self._pair('operator'), self._pair('owner')
        missing = self.request('/api/v1/config/preview', {'patch': _PATCH, 'target_scope': 'project'})
        self.assertEqual(json.loads(missing[1])['error'], 'forbidden_csrf_token')
        low = self.request('/api/v1/config/preview', {'patch': _PATCH, 'target_scope': 'project'}, extra=_bearer(viewer['device_token']))
        self.assertEqual((low[0], json.loads(low[1])['error']), (403, 'insufficient_device_role'))
        preview = self.request('/api/v1/config/preview', {'patch': _PATCH, 'target_scope': 'project'}, extra=_bearer(operator['device_token']))
        self.assertEqual(preview[0], 200)
        pause = {
            'intent_type': 'set_dispatch_control', 'idempotency_key': 'pause-1', 'expected_revision': 1,
            'payload': {'action': 'pause', 'reason': 'mobile-sync'},
        }
        paused = self.request('/api/v1/intents', pause, extra=_bearer(operator['device_token']))
        self.assertEqual(paused[0], 200)
        blocked = self.request('/api/v1/intents', dict(pause, intent_type='resolve_help_request', idempotency_key='nope'), extra=_bearer(operator['device_token']))
        self.assertEqual(blocked[0], 403)
        hidden = self.request('/api/v1/devices', extra=_bearer(viewer['device_token']))
        listed = self.request('/api/v1/devices', extra={'Cookie': 'synodx_device_token=' + owner['device_token']})
        self.assertEqual(hidden[0], 403)
        self.assertEqual(listed[0], 200)
        self.assertGreaterEqual(len(json.loads(listed[1])['devices']), 3)
        snap = json.loads(self.request('/api/v1/snapshot', token=self.token)[1])['mobile_sync']
        self.assertEqual(snap['paired_devices_total'], 3)
        self.assertEqual(snap['active_paired_devices'], 3)

    def test_help_disconnect_replay_resolve_and_cas(self):
        self._start()
        owner = self._pair('owner')
        auth = _bearer(owner['device_token'])
        cursor, first = self._cursor()
        self.assertIn('event: snapshot', first)
        opened = self.request('/api/v1/help-requests', _HELP, extra=auth)
        self.assertEqual(opened[0], 200)
        item = json.loads(opened[1])
        _again, replay = self._cursor(cursor)
        self.assertIn('event: delta', replay)
        self.assertIn('help_request_opened', replay)
        payload = {
            'help_id': item['help_id'], 'selected_option': 'keep', 'note': 'ship it',
            'crystallize_draft_lesson': True, 'lesson_summary': 'Prefer keep',
        }
        intent = {
            'intent_type': 'resolve_help_request', 'idempotency_key': 'resolve-1',
            'expected_revision': item['inbox_revision'], 'payload': payload,
        }
        done = self.request('/api/v1/intents', intent, extra=auth)
        self.assertEqual(done[0], 200)
        self.assertTrue(json.loads(done[1])['draft_lesson_id'])
        conflict = self.request('/api/v1/intents', dict(intent, idempotency_key='resolve-2'), extra=auth)
        self.assertEqual((conflict[0], json.loads(conflict[1])['error']), (409, 'inbox_revision_conflict'))
        inbox = json.loads(self.request('/api/v1/inbox', extra=auth)[1])
        self.assertEqual(inbox['help_requests'][0]['status'], 'resolved')
        self.assertEqual(inbox['draft_lesson_count'], 1)
        self.assertFalse(inbox['draft_lessons'][0]['verified'])

    def test_etag_config_cursor_mcp_and_revocation(self):
        self._start()
        status, raw, headers = self.request('/api/v1/snapshot', token=self.token)
        etag = _header(headers, 'ETag')
        self.assertEqual(etag, '"' + json.loads(raw)['snapshot_revision_digest'] + '"')
        cached = self.request('/api/v1/snapshot', token=self.token, extra={'If-None-Match': etag})
        self.assertEqual((cached[0], cached[1]), (304, ''))
        cursor, _raw = self._cursor()
        body = {'patch': _PATCH, 'target_scope': 'project'}
        preview = json.loads(self.request('/api/v1/config/preview', body, self.token)[1])
        body['expected_sha256'] = preview['base_sha256']
        self.assertEqual(self.request('/api/v1/config/apply', body, self.token)[0], 200)
        self.assertEqual(self.request('/api/v1/snapshot', token=self.token, extra={'If-None-Match': etag})[0], 200)
        self.assertIn('config_updated', self._cursor(cursor)[1])
        owner = self._pair('owner')
        init = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': '2024-11-05', 'capabilities': {}, 'clientInfo': {'name': 'peer-device', 'version': '0'}}}
        bare = self.request('/api/v1/mcp', init)
        self.assertEqual(json.loads(bare[1])['error'], 'forbidden_csrf_token')
        opened = self.request('/api/v1/mcp', init, self.token)
        sid = _header(opened[2], 'Mcp-Session-Id')
        self.assertEqual(opened[0], 200)
        self.assertTrue(sid)
        call = {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'coop_status_snapshot', 'arguments': {}}}
        listed = self.request('/api/v1/mcp', call, self.token, {'Mcp-Session-Id': sid})
        self.assertEqual(listed[0], 200)
        self.assertIn('synodx-dashboard-snapshot/1', listed[1])
        self.assertFalse(json.loads(listed[1])['result']['isError'])
        bad = self.request('/api/v1/mcp', call, self.token, {'Mcp-Session-Id': 'missing-session'})
        self.assertEqual(bad[0], 404)
        self.assertEqual(self.request('/api/v1/devices/revoke', {'device_id': owner['device_id']}, self.token)[0], 200)
        blocked = self.request('/api/v1/inbox', extra=_bearer(owner['device_token']))
        self.assertEqual((blocked[0], json.loads(blocked[1])['error']), (403, 'device_revoked'))
        self.assertIn('device_revoked', self._cursor(cursor)[1])

    def test_read_auth_blocks_project_state_until_viewer_credential(self):
        self._start(bind_host='0.0.0.0')
        remote = 'http://127.0.0.2:%s' % self.server.server_port
        reads = ('/api/v1/snapshot', '/api/v1/events?once=1', '/api/v1/projects', '/api/v1/inbox')
        for base in (None, remote):
            for path in ('/', '/manifest.webmanifest'):
                status, body, _headers = self.request(path, base=base)
                self.assertEqual((path, status), (path, 200))
                leaked = base is None and path == '/'
                self.assertEqual(self.token in body, leaked)
            for path in reads:
                status, body, _headers = self.request(path, base=base)
                self.assertEqual((status, json.loads(body)['error']), (403, 'forbidden_csrf_token'))
                self.assertNotIn(self.token, body)
        viewer, owner = self._pair('viewer'), self._pair('owner')
        grants = (
            (None, self.token, None),
            (remote, None, _bearer(viewer['device_token'])),
            (None, None, {'Cookie': 'synodx_device_token=' + owner['device_token']}),
        )
        for path in reads:
            for base, token, extra in grants:
                self.assertEqual(self.request(path, token=token, extra=extra, base=base)[0], 200, path)
            denied = self.request(path, token=self.token, base=remote)
            self.assertEqual((denied[0], json.loads(denied[1])['error']), (403, 'forbidden_csrf_token'))



_APPROVAL_NEUTRAL = "审批结果尚未核实，请等待同步或刷新待办确认"
_APPROVAL_EXPIRED = "审批已过期，请重新发起审批"
_APPROVAL_UNVERIFIED = "缺少原始项目身份核验，审批已禁止"
_APPROVAL_READONLY = "只读身份，审批操作已禁用"
_APPROVAL_SYNC_BLOCK = "当前连接尚未同步，请等待恢复后再提交审批"
_APPROVAL_HOOK_JS = r"""
window.__approvalCalls = [];
window.__hookMode = "true";
window.__hookConfig = {frozen: false, guard: true};
window.__coopMobileRoutingHook = {
  pendingKeys: () => [],
  notifySyncStart() {}, notifySyncFailed() {}, notifySyncReset() {}, syncTurns() {},
  isStreamFrozen: () => !!window.__hookConfig.frozen,
  guardStreamWrite: () => window.__hookConfig.guard !== false,
  approveTurn: (args) => {
    window.__approvalCalls.push(args);
    const mode = window.__hookMode;
    const card = document.querySelector(".mob-approval-card");
    const status = card && card.querySelector('[role="status"]');
    const buttons = card ? Array.from(card.querySelectorAll("[data-approve-action]")) : [];
    const disableActions = () => buttons.forEach((b) => { b.disabled = true; });
    if (mode === "true") return Promise.resolve(true);
    if (mode === "pending") return new Promise((resolve) => { window.__approvalResolve = resolve; });
    if (mode === "false_neutral") return Promise.resolve(false);
    if (mode === "false_keep_status") { if (status) status.textContent = "钩子保留状态"; return Promise.resolve(false); }
    if (mode === "false_409_text") { disableActions(); if (status) status.textContent = "409 冲突，请刷新"; return Promise.resolve(false); }
    if (mode === "false_409_attr") { disableActions(); if (card) card.dataset.approvalHttpStatus = "409"; return Promise.resolve(false); }
    if (mode === "false_403") { disableActions(); if (card) card.dataset.approvalHttpStatus = "403"; if (status) status.textContent = "403 禁止"; return Promise.resolve(false); }
    if (mode === "false_network_unknown") { if (status) status.textContent = "网络结果未知"; return Promise.resolve(false); }
    if (mode === "reject") return Promise.reject(new Error("boom"));
    if (mode === "reject_keep_status") { if (status) status.textContent = "钩子异常前状态"; return Promise.reject(new Error("boom")); }
    return Promise.resolve(false);
  }
};
"""
