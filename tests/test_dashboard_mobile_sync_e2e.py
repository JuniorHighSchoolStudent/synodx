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

from synodx.dashboard_server import make_dashboard_server
from synodx.dashboard_snapshot_service import build_dashboard_snapshot
from synodx.device_pairing_policy import DevicePairingError, default_device_ledger_path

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
        status, html, _headers = self.request('/legacy')
        self.assertEqual(status, 200)
        self.assertIn('content="test-session"', html)
        remote = 'http://127.0.0.2:%s' % self.server.server_port
        status, page, _headers = self.request('/legacy', base=remote)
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
        self.assertIn('CoopSync', raw)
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
            for path in ('/legacy', '/manifest.webmanifest'):
                status, body, _headers = self.request(path, base=base)
                self.assertEqual((path, status), (path, 200))
                leaked = base is None and path == '/legacy'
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

    def test_approval_card_viewer_redacted_contract_in_rendered_pwa(self):
        from synodx.dashboard_mobile_pwa import get_mobile_pwa_client_js, get_mobile_pwa_css
        script = get_mobile_pwa_client_js()
        css = get_mobile_pwa_css()
        self.assertIn('approveTurn({project_id: pid, turn_id: tid, action, approval_digest: dig})', script)
        self.assertIn('page?.viewer || body?.viewer', script)
        self.assertIn('page?.redacted || body?.redacted', script)
        self.assertIn('.mob-approval-card .mob-approval-actions', css)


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


def _approval_turn(**overrides):
    row = {
        "project_id": "alpha", "turn_id": "turn-1", "approval_digest": "digest-1",
        "status": "awaiting_approval", "mode": "ask", "prompt": "请审批这个操作",
        "approved_pool": "pool-alpha", "approved_model": "model-alpha",
        "session_id": "sess-1", "permission": "ask",
        "approval_expires_at": int(time.time()) + 3600,
    }
    row.update(overrides)
    return row


def _mobile_approval_html():
    from synodx.dashboard_mobile_pwa import (
        get_mobile_pwa_client_js, get_mobile_pwa_css, render_mobile_sync_pane_html,
    )
    from synodx.dashboard_swimlane_styles import get_dashboard_css
    css = get_mobile_pwa_css() + "\n" + get_dashboard_css()
    pane = render_mobile_sync_pane_html()
    script = get_mobile_pwa_client_js()
    return (
        '<!doctype html><html data-theme="light"><head><meta charset="utf-8">'
        '<meta name="coop-session-token" content="test-session">'
        '<style>' + css + '</style></head><body>'
        '<select id="project-switcher"><option value="alpha" selected>alpha</option></select>'
        + pane
        + '<script>' + _APPROVAL_HOOK_JS + '</script>'
        + '<script>' + script + '</script>'
        + '<script>document.getElementById("view-mobile")?.classList.remove("hidden");</script>'
        + '</body></html>'
    )


class MobileApprovalCardPlaywrightTests(unittest.TestCase):
    """Real Chromium interaction tests for WP-M-CARD isolated approval cards."""

    @classmethod
    def setUpClass(cls):
        if sync_playwright is None:
            message = f"playwright is not installed: {_PLAYWRIGHT_IMPORT_ERROR}"
            if _REQUIRE_PLAYWRIGHT:
                raise AssertionError(message)
            raise unittest.SkipTest(message)
        cls._playwright = sync_playwright().start()
        executable = Path(cls._playwright.chromium.executable_path)
        if not executable.is_file():
            cls._playwright.stop()
            cls._playwright = None
            message = f"chromium browser binary missing: {executable}"
            if _REQUIRE_PLAYWRIGHT:
                raise AssertionError(message)
            raise unittest.SkipTest(message)
        cls.browser = cls._playwright.chromium.launch(headless=True)
        cls._html = _mobile_approval_html()

    @classmethod
    def tearDownClass(cls):
        browser = getattr(cls, "browser", None)
        if browser is not None:
            browser.close()
        playwright = getattr(cls, "_playwright", None)
        if playwright is not None:
            playwright.stop()

    def _route(self, route, state):
        request = route.request
        path = urlsplit(request.url).path
        if request.resource_type == "document":
            return route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self._html)
        if path == "/api/v1/inbox":
            payload = {"inbox_revision": 1, "help_requests": [], "git_diff": {"files": []}, "dispatch_state": "active"}
            payload.update(state["inbox"])
            return route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))
        if path == "/api/v1/turns":
            project = parse_qs(urlsplit(request.url).query).get("project", ["alpha"])[0]
            turns = state.get("project_turns", {}).get(project, state["turns"])
            payload = {"turns": list(turns)}
            payload.update(state["turns_extra"])
            return route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))
        if path == "/api/v1/devices":
            return route.fulfill(status=200, content_type="application/json", body='{"devices": []}')
        if path == "/api/v1/events":
            return route.fulfill(status=200, content_type="text/event-stream", body="")
        if path == "/sw.js":
            return route.fulfill(status=200, content_type="application/javascript", body="")
        return route.fulfill(status=200, content_type="application/json", body="{}")

    def _page(self, *, turns=None, turns_extra=None, inbox=None, viewport=None):
        context = self.browser.new_context(viewport=viewport or {"width": 390, "height": 844})
        self.addCleanup(context.close)
        state = {
            "turns": list(turns) if turns is not None else [_approval_turn()],
            "turns_extra": dict(turns_extra or {}), "inbox": dict(inbox or {}),
        }
        context.route("**/*", lambda route: self._route(route, state))
        page = context.new_page()
        page.goto("http://mobile.test/legacy?project=alpha", wait_until="domcontentloaded")
        page.wait_for_selector(".mob-approval-card", timeout=15000)
        return page, state

    def _card(self, page, turn_id="turn-1"):
        return page.locator(f'.mob-approval-card:has([data-turn="{turn_id}"])')

    def _status(self, page, turn_id="turn-1"):
        return self._card(page, turn_id).locator('[role="status"]').text_content()

    def _calls(self, page):
        return page.evaluate("() => window.__approvalCalls")

    def _disabled_flags(self, page, turn_id="turn-1"):
        return self._card(page, turn_id).locator("[data-approve-action]").evaluate_all(
            "els => els.map(e => e.disabled)")

    def _set_mode(self, page, mode):
        page.evaluate("(mode) => { window.__hookMode = mode; }", mode)

    def _set_hook(self, page, patch):
        page.evaluate("(patch) => Object.assign(window.__hookConfig, patch)", patch)

    def _wait_calls(self, page, count):
        page.wait_for_function("(n) => window.__approvalCalls.length === n", arg=count)

    def _wait_status(self, page, message, turn_id="turn-1"):
        expression = (
            "([tid, msg]) => { const card = Array.from(document.querySelectorAll('.mob-approval-card'))"
            ".find(c => c.querySelector('[data-turn=\"' + tid + '\"]'));"
            " return !!(card && card.querySelector('[role=\"status\"]').textContent === msg); }"
        )
        page.wait_for_function(expression, arg=[turn_id, message])

    def _wait_locked(self, page, turn_id="turn-1"):
        self._card(page, turn_id).wait_for(state="visible")
        page.wait_for_function(
            "([tid]) => { const card = Array.from(document.querySelectorAll('.mob-approval-card'))"
            ".find(c => c.querySelector('[data-turn=\"' + tid + '\"]'));"
            " return !!(card && card.dataset.approvalLocked === '1'); }", arg=[turn_id])

    def _choose_action(self, page, action="allow_once", turn_id="turn-1"):
        card = self._card(page, turn_id)
        card.locator(f'[data-approve-action="{action}"]').click()
        card.locator(".mob-approval-confirm").wait_for(state="visible")

    def _submit(self, page, action="allow_once", turn_id="turn-1"):
        self._choose_action(page, action, turn_id)
        self._card(page, turn_id).locator("[data-approval-confirm]").click()
        self._wait_calls(page, 1)

    def _refresh(self, page):
        with page.expect_response(lambda response: "/api/v1/turns" in response.url, timeout=10000):
            page.evaluate("document.getElementById('btn-refresh-inbox')?.click()")
        page.wait_for_timeout(120)


    def _wait_flags(self, page, flags, turn_id="turn-1"):
        expression = (
            "([tid, expected]) => { const card = Array.from(document.querySelectorAll('.mob-approval-card'))"
            ".find(c => c.querySelector('[data-turn=\"' + tid + '\"]'));"
            " if (!card) return false; const btns = Array.from(card.querySelectorAll('[data-approve-action]'));"
            " return btns.length === expected.length && btns.every((b, i) => b.disabled === expected[i]); }"
        )
        page.wait_for_function(expression, arg=[turn_id, flags])

    def test_playwright_three_actions_confirm_cancel_and_last_action(self):
        page, _state = self._page()
        self._set_mode(page, "true")
        card = self._card(page)
        panel = card.locator(".mob-approval-confirm")
        expected_text = {"allow_once": "允许一次", "allow_session": "本会话允许", "deny": "拒绝"}
        for action in ("allow_once", "allow_session", "deny"):
            self._choose_action(page, action)
            self.assertTrue(panel.is_visible())
            self.assertIn(expected_text[action], panel.locator(".mob-approval-confirm-text").text_content())
            self.assertEqual(self._calls(page), [])
        self._refresh(page)
        self.assertFalse(card.locator("[data-approval-cancel]").is_disabled())
        card.locator("[data-approval-cancel]").click()
        self.assertFalse(panel.is_visible())
        card.locator("[data-approval-confirm]").dispatch_event("click")
        self.assertEqual(self._calls(page), [])
        for action in ("allow_once", "allow_session", "deny"):
            self._choose_action(page, action)
        card.locator("[data-approval-confirm]").click()
        self._wait_calls(page, 1)
        calls = self._calls(page)
        self.assertEqual(len(calls), 1)
        self.assertEqual(sorted(calls[0].keys()), ["action", "approval_digest", "project_id", "turn_id"])
        self.assertEqual(calls[0], {"project_id": "alpha", "turn_id": "turn-1", "action": "deny", "approval_digest": "digest-1"})

    def test_playwright_pending_dedupe_true_lock_and_new_digest(self):
        page, state = self._page()
        self._set_mode(page, "pending")
        self._submit(page)
        card = self._card(page)
        self.assertEqual(self._disabled_flags(page), [True, True, True])
        self.assertTrue(card.locator("[data-approval-confirm]").is_disabled())
        card.locator('[data-approve-action="allow_once"]').dispatch_event("click")
        card.locator("[data-approval-confirm]").dispatch_event("click")
        page.wait_for_timeout(80)
        self.assertEqual(len(self._calls(page)), 1)
        state["turns"] = [_approval_turn(prompt="刷新后的内容")]
        self._refresh(page)
        self.assertTrue(self._card(page).locator("[data-approval-confirm]").is_disabled())
        page.evaluate("window.__approvalResolve(true)")
        self._wait_locked(page)
        self.assertEqual(self._disabled_flags(page), [True, True, True])
        self._refresh(page)
        card = self._card(page)
        self.assertEqual(card.get_attribute("data-approval-locked"), "1")
        self._wait_flags(page, [True, True, True])
        state["turns"] = [_approval_turn(approval_digest="digest-2")]
        self._refresh(page)
        page.wait_for_function("() => document.querySelector('.mob-approval-card [data-turn=\"turn-1\"]').dataset.digest === 'digest-2'")
        card = self._card(page)
        self.assertIsNone(card.get_attribute("data-approval-locked"))
        self._wait_flags(page, [False, False, False])
        self.assertEqual(len(self._calls(page)), 1)

    def test_playwright_project_specific_freeze_keeps_confirm_disabled(self):
        page, state = self._page()
        state["project_turns"] = {
            "alpha": [_approval_turn()],
            "beta": [_approval_turn(project_id="beta", turn_id="turn-2")],
        }
        page.evaluate("""() => {
          document.getElementById('project-switcher').add(new Option('beta', 'beta'));
          window.__coopMobileRoutingHook.isStreamFrozen = pid => pid === 'beta';
        }""")
        page.select_option("#mobile-inbox-scope", "all")
        beta = self._card(page, "turn-2")
        beta.wait_for(state="visible")
        self.assertEqual(beta.get_attribute("data-project"), "beta")
        self.assertEqual(beta.locator("[data-approval-confirm]").get_attribute("data-project"), "beta")
        self.assertTrue(beta.locator("[data-approval-confirm]").is_disabled())
        self.assertTrue(self._card(page).locator("[data-approval-confirm]").is_enabled())

    def test_playwright_pending_rerender_reports_unknown_on_live_card(self):
        page, state = self._page()
        self._set_mode(page, "pending")
        self._submit(page)
        state["turns"] = [_approval_turn(prompt="刷新后的内容")]
        self._refresh(page)
        self.assertTrue(self._card(page).locator("[data-approval-confirm]").is_disabled())
        page.evaluate("window.__approvalResolve(false)")
        self._wait_status(page, _APPROVAL_NEUTRAL)
        self._wait_flags(page, [False, False, False])

    def test_playwright_false_preserves_hook_status_or_neutral(self):
        page, _ = self._page()
        self._set_mode(page, "false_keep_status")
        self._submit(page)
        self._wait_status(page, "钩子保留状态")
        self._wait_flags(page, [False, False, False])
        self.assertEqual(self._status(page), "钩子保留状态")
        self.assertIsNone(self._card(page).get_attribute("data-approval-locked"))
        page2, _ = self._page()
        self._set_mode(page2, "false_neutral")
        self._submit(page2)
        self._wait_status(page2, _APPROVAL_NEUTRAL)
        self._wait_flags(page2, [False, False, False])
        text = self._status(page2)
        self.assertEqual(text, _APPROVAL_NEUTRAL)
        self.assertNotIn("已拒绝", text)
        self.assertNotIn("完全未执行", text)
        self.assertIsNone(self._card(page2).get_attribute("data-approval-locked"))
        page3, _ = self._page()
        self._set_mode(page3, "reject_keep_status")
        self._submit(page3)
        self._wait_status(page3, "钩子异常前状态")
        self._wait_flags(page3, [False, False, False])
        self.assertEqual(self._status(page3), "钩子异常前状态")
        self.assertIsNone(self._card(page3).get_attribute("data-approval-locked"))

    def test_playwright_rejection_neutral_no_lock_and_retry(self):
        page, _ = self._page()
        self._set_mode(page, "reject")
        self._submit(page)
        self._wait_status(page, _APPROVAL_NEUTRAL)
        self._wait_flags(page, [False, False, False])
        text = self._status(page)
        self.assertEqual(text, _APPROVAL_NEUTRAL)
        self.assertNotIn("已拒绝", text)
        self.assertNotIn("完全未执行", text)
        self.assertIsNone(self._card(page).get_attribute("data-approval-locked"))
        self.assertTrue(self._card(page).locator("[data-approval-confirm]").is_enabled())
        self._set_mode(page, "true")
        self._card(page).locator("[data-approval-confirm]").click()
        self._wait_calls(page, 2)
        self._wait_locked(page)
        self.assertEqual(len(self._calls(page)), 2)

    def test_playwright_409_locks_while_403_and_transient_do_not(self):
        page, _ = self._page()
        self._set_mode(page, "false_409_attr")
        self._submit(page)
        self._wait_locked(page)
        self.assertEqual(self._status(page), _APPROVAL_NEUTRAL)
        self.assertFalse(page.locator(".mob-approval-confirm").is_visible())
        self._wait_flags(page, [True, True, True])
        self._refresh(page)
        self.assertEqual(self._card(page).get_attribute("data-approval-locked"), "1")
        self._wait_flags(page, [True, True, True])
        page2, _ = self._page()
        self._set_mode(page2, "false_409_text")
        self._submit(page2)
        self._wait_locked(page2)
        self.assertFalse(page2.locator(".mob-approval-confirm").is_visible())
        self._wait_flags(page2, [True, True, True])
        for mode, expected in (("false_403", "403 禁止"), ("false_network_unknown", "网络结果未知")):
            current, _ = self._page()
            self._set_mode(current, mode)
            self._submit(current)
            self._wait_status(current, expected)
            self._wait_flags(current, [False, False, False])
            self.assertEqual(self._status(current), expected)
            self.assertIsNone(self._card(current).get_attribute("data-approval-locked"))
            self._set_mode(current, "true")
            self._card(current).locator("[data-approval-confirm]").click()
            self._wait_calls(current, 2)
            self._wait_locked(current)
            self.assertEqual(len(self._calls(current)), 2)

    def test_playwright_render_and_confirm_expiry_zero_calls(self):
        page, _ = self._page(turns=[_approval_turn(approval_expires_at=1)])
        card = self._card(page)
        self.assertEqual(card.get_attribute("data-expired"), "1")
        self._wait_status(page, _APPROVAL_EXPIRED)
        self._wait_flags(page, [True, True, True])
        card.locator('[data-approve-action="allow_once"]').dispatch_event("click")
        card.locator("[data-approval-confirm]").dispatch_event("click")
        page.wait_for_timeout(80)
        self.assertEqual(self._calls(page), [])
        self.assertEqual(self._status(page), _APPROVAL_EXPIRED)
        page2, state2 = self._page()
        self._choose_action(page2, "allow_session")
        self.assertTrue(self._card(page2).locator(".mob-approval-confirm").is_visible())
        page2.locator(".mob-approval-card").evaluate("el => { el.dataset.expiresAt = '1'; }")
        self._card(page2).locator("[data-approval-confirm]").click()
        self._wait_status(page2, _APPROVAL_EXPIRED)
        self.assertEqual(self._calls(page2), [])
        card2 = self._card(page2)
        self.assertEqual(card2.get_attribute("data-expired"), "1")
        self.assertFalse(card2.locator(".mob-approval-confirm").is_visible())
        self._wait_flags(page2, [True, True, True])
        state2["turns"] = [_approval_turn(approval_expires_at=int(time.time()) + 7200)]
        self._refresh(page2)
        self._wait_flags(page2, [False, False, False])
        self._submit(page2, "allow_session")
        self._wait_locked(page2)

    def test_playwright_unverified_or_missing_digest_zero_calls(self):
        missing_pid = _approval_turn()
        missing_pid.pop("project_id")
        page, _ = self._page(turns=[missing_pid])
        card = self._card(page)
        self.assertEqual(card.get_attribute("data-unverified"), "1")
        self._wait_status(page, _APPROVAL_UNVERIFIED)
        self._wait_flags(page, [True, True, True])
        card.locator('[data-approve-action="allow_once"]').dispatch_event("click")
        card.locator("[data-approval-confirm]").dispatch_event("click")
        page.wait_for_timeout(80)
        self.assertEqual(self._calls(page), [])
        missing_digest = _approval_turn()
        missing_digest.pop("approval_digest")
        page2, _ = self._page(turns=[missing_digest])
        card2 = self._card(page2)
        self.assertEqual(card2.get_attribute("data-unverified"), "1")
        self._wait_status(page2, _APPROVAL_UNVERIFIED)
        self._wait_flags(page2, [True, True, True])
        card2.locator('[data-approve-action="allow_once"]').dispatch_event("click")
        card2.locator("[data-approval-confirm]").dispatch_event("click")
        page2.wait_for_timeout(80)
        self.assertEqual(self._calls(page2), [])

    def test_playwright_viewer_readonly_vs_redacted_owner_403(self):
        viewer_turn = {
            "project_id": "alpha", "turn_id": "turn-1", "status": "awaiting_approval",
            "mode": "ask", "session_id": "sess-1", "redacted": True,
        }
        page, _ = self._page(turns=[viewer_turn], turns_extra={"viewer": True, "redacted": True})
        card = self._card(page)
        self.assertEqual(card.get_attribute("data-readonly"), "1")
        self._wait_status(page, _APPROVAL_READONLY)
        self.assertEqual(self._status(page), _APPROVAL_READONLY)
        self.assertIn("（只读脱敏）", card.text_content())
        self._wait_flags(page, [True, True, True])
        card.locator('[data-approve-action="allow_once"]').dispatch_event("click")
        card.locator("[data-approval-confirm]").dispatch_event("click")
        page.wait_for_timeout(80)
        self.assertEqual(self._calls(page), [])
        redacted = _approval_turn()
        redacted["prompt"] = ""
        page2, _ = self._page(turns=[redacted], turns_extra={"viewer": False, "redacted": True})
        card2 = self._card(page2)
        self.assertIsNone(card2.get_attribute("data-readonly"))
        self.assertIsNone(card2.get_attribute("data-unverified"))
        self.assertIn("（只读脱敏）", card2.text_content())
        self._wait_flags(page2, [False, False, False])
        self._set_mode(page2, "false_403")
        self._choose_action(page2, "allow_once")
        self.assertTrue(card2.locator(".mob-approval-confirm").is_visible())
        card2.locator("[data-approval-confirm]").click()
        self._wait_calls(page2, 1)
        self._wait_status(page2, "403 禁止")
        self._wait_flags(page2, [False, False, False])
        calls = self._calls(page2)
        self.assertEqual(calls[0], {"project_id": "alpha", "turn_id": "turn-1", "action": "allow_once", "approval_digest": "digest-1"})
        self.assertEqual(self._status(page2), "403 禁止")
        self.assertIsNone(card2.get_attribute("data-approval-locked"))

    def test_playwright_stream_guard_frozen_block_and_recovery(self):
        page, _ = self._page()
        self._choose_action(page, "allow_once")
        page.evaluate("() => { window.__coopMobileRoutingHook.guardStreamWrite = () => false; }")
        self._card(page).locator("[data-approval-confirm]").click()
        self._wait_status(page, _APPROVAL_SYNC_BLOCK)
        self.assertEqual(self._calls(page), [])
        page2, _ = self._page()
        self._choose_action(page2, "allow_once")
        page2.evaluate("() => { window.__coopMobileRoutingHook.guardStreamWrite = () => {"
                       " const status = document.querySelector('.mob-approval-card [role=\"status\"]');"
                       " if (status) status.textContent = '守护已写状态'; return false; }; }")
        self._card(page2).locator("[data-approval-confirm]").click()
        self._wait_status(page2, "守护已写状态")
        self.assertEqual(self._calls(page2), [])
        normal = _approval_turn(turn_id="turn-normal")
        expired = _approval_turn(turn_id="turn-expired", approval_expires_at=1)
        unverified = _approval_turn(turn_id="turn-unverified")
        unverified.pop("approval_digest")
        page3, _ = self._page(turns=[normal, expired, unverified])
        page3.wait_for_function("() => document.querySelectorAll('.mob-approval-card').length === 3")
        self._choose_action(page3, "allow_once", "turn-normal")
        self._set_hook(page3, {"frozen": True})
        page3.evaluate("""() => { window.__guardCalls = 0;
          window.__coopMobileRoutingHook.guardStreamWrite = () => { window.__guardCalls++; return true; };
        }""")
        self._refresh(page3)
        self._wait_flags(page3, [True, True, True], "turn-normal")
        self._card(page3, "turn-normal").locator("[data-approval-confirm]").dispatch_event("click")
        self._wait_status(page3, _APPROVAL_SYNC_BLOCK, "turn-normal")
        self.assertEqual(page3.evaluate("window.__guardCalls"), 1)
        self.assertEqual(self._calls(page3), [])
        self._set_hook(page3, {"frozen": False})
        self._refresh(page3)
        self._wait_flags(page3, [False, False, False], "turn-normal")
        self._wait_flags(page3, [True, True, True], "turn-expired")
        self._wait_flags(page3, [True, True, True], "turn-unverified")
        self._set_mode(page3, "true")
        self._choose_action(page3, "allow_once", "turn-normal")
        self._card(page3, "turn-normal").locator("[data-approval-confirm]").click()
        self._wait_calls(page3, 1)
        self._wait_locked(page3, "turn-normal")
        self._set_hook(page3, {"frozen": True})
        self._refresh(page3)
        self._set_hook(page3, {"frozen": False})
        self._refresh(page3)
        self._wait_flags(page3, [True, True, True], "turn-normal")
        self._wait_flags(page3, [True, True, True], "turn-expired")
        self._wait_flags(page3, [True, True, True], "turn-unverified")
        viewer_turn = {
            "project_id": "alpha", "turn_id": "turn-1", "status": "awaiting_approval",
            "mode": "ask", "session_id": "sess-1", "redacted": True,
        }
        page4, _ = self._page(turns=[viewer_turn], turns_extra={"viewer": True, "redacted": True})
        self._set_hook(page4, {"frozen": True})
        self._refresh(page4)
        self._set_hook(page4, {"frozen": False})
        self._refresh(page4)
        self._wait_flags(page4, [True, True, True])
        self.assertEqual(self._card(page4).get_attribute("data-readonly"), "1")

    def test_playwright_390_light_dark_no_overflow_and_touch_targets(self):
        script = (
            "() => { const card = document.querySelector('.mob-approval-card');"
            " const actionBox = card.querySelector('.mob-approval-actions');"
            " const buttons = Array.from(card.querySelectorAll('[data-approve-action], [data-approval-confirm], [data-approval-cancel]'));"
            " const heights = buttons.map(b => Math.round(b.getBoundingClientRect().height * 100) / 100);"
            " const columns = getComputedStyle(actionBox).gridTemplateColumns.trim().split(/\\s+/).length;"
            " return {doc: document.documentElement.scrollWidth, body: document.body.scrollWidth, heights, columns, count: buttons.length}; }"
        )
        for theme in ("light", "dark"):
            page, _ = self._page(viewport={"width": 390, "height": 844})
            page.evaluate(
                "(theme) => { document.documentElement.dataset.theme = theme;"
                " document.body.classList.toggle('dark', theme === 'dark'); }", theme)
            self._choose_action(page, "allow_once")
            metrics = page.evaluate(script)
            self.assertLessEqual(metrics["doc"], 390, theme)
            self.assertLessEqual(metrics["body"], 390, theme)
            self.assertEqual(metrics["count"], 5, theme)
            self.assertTrue(all(height >= 44 for height in metrics["heights"]), (theme, metrics))
            self.assertEqual(metrics["columns"], 1, theme)
