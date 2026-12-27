"""End-to-end checks for public tunnel routes and the sub-path fetch shim."""
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from synodx.dashboard_mobile_pwa import render_mobile_sync_pane_html
from synodx.dashboard_server import make_dashboard_server
from synodx.dashboard_ui_assets import render_dashboard_html
from synodx.device_pairing_policy import default_device_ledger_path

_ENV = ('SYNODX_NO_BROWSER', 'SYNODX_WATCHDOG_TELEMETRY_PATH', 'SYNODX_DASHBOARD_SERVICE_PATH')
_TUNNEL_IDS = (
    'mobile-tunnel-box', 'tunnel-provider', 'tunnel-custom-fields', 'tunnel-public-url',
    'tunnel-ssh-target', 'tunnel-remote-port', 'tunnel-remote-bind', 'tunnel-docker-nginx',
    'btn-tunnel-nginx', 'btn-tunnel-start', 'btn-tunnel-stop', 'btn-tunnel-save', 'tunnel-status-badge',
    'tunnel-nginx-output',
)
_SHIM_MARKERS = (
    'window.location.pathname', 'index\\.html', 'window.fetch', 'input.indexOf("/api/")',
    'input.indexOf("/archify/")', 'input.indexOf("/manifest.webmanifest")', 'input.indexOf("/sw.js")',
    'window.EventSource', 'url.indexOf("/api/")', 'url === "/sw.js"', 'pfx + "/sw.js"',
)


class _Proc:
    def __init__(self):
        self.pid = 4242
        self.running = True

    def poll(self):
        return None if self.running else 0

    def terminate(self):
        self.running = False

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.running = False


def _spawn(_provider, _argv, _port):
    return _Proc(), 'https://server.example.com/'


def _which(name):
    return name


def _header(headers, name):
    folded = name.lower()
    for key, value in headers.items():
        if key.lower() == folded:
            return value
    return ''


class DashboardTunnelE2ETests(unittest.TestCase):
    def setUp(self):
        self._saved = {key: os.environ.get(key) for key in _ENV}
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        os.environ['SYNODX_NO_BROWSER'] = '1'
        os.environ['SYNODX_WATCHDOG_TELEMETRY_PATH'] = str(self.root / 'watchdog.json')
        os.environ['SYNODX_DASHBOARD_SERVICE_PATH'] = str(self.root / 'service.json')
        (self.root / 'global.json').write_text('{"pool_gates":{"pool-alpha":true}}', encoding='utf-8')
        (self.root / 'project.json').write_text('{}', encoding='utf-8')
        self.server = None
        self.thread = None
        self.token = 'test-session'
        self.base = ''
        self._boot()

    def tearDown(self):
        server, self.server = self.server, None
        if server is not None:
            server.shutdown()
            server.server_close()
            if self.thread is not None:
                self.thread.join(timeout=5)
        self.temp.cleanup()
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _boot(self):
        ledger = default_device_ledger_path(self.root)
        self.server, self.token = make_dashboard_server(
            self.root, port=0, session_token=self.token, device_ledger_path=ledger,
            global_config_path=self.root / 'global.json', project_config_path=self.root / 'project.json',
            enable_device_pairing=True, secure_transport=True)
        state = self.server.coop_state
        state['tunnel_spawner'] = _spawn
        state['tunnel_which'] = _which
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = 'http://127.0.0.1:%s' % self.server.server_port

    def _call(self, path, body=None, token=None, extra=None):
        headers, data = {}, None
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        if token is not None:
            headers['X-Synodx-Session-Token'] = token
        if extra:
            headers.update(extra)
        request = Request(self.base + path, data=data, headers=headers)
        try:
            with urlopen(request, timeout=20) as resp:
                return resp.status, resp.read().decode('utf-8'), dict(resp.headers)
        except HTTPError as error:
            return error.code, error.read().decode('utf-8'), dict(error.headers)

    def _start_body(self):
        return {
            'provider': 'custom_ssh', 'public_base_url': 'https://server.example.com/coop',
            'ssh_target': 'root@server.example.com', 'ssh_port': 22, 'remote_port': 18765,
            'remote_bind_host': '127.0.0.1', 'role': 'owner',
        }

    def test_status_and_nginx_subpath(self):
        status, raw, _headers = self._call('/api/v1/tunnel/status', token=self.token)
        self.assertEqual(status, 200, raw)
        body = json.loads(raw)
        self.assertFalse(body['active'])
        self.assertIsInstance(body['providers'], list)
        denied = self._call('/api/v1/tunnel/status')
        self.assertEqual(json.loads(denied[1])['error'], 'forbidden_csrf_token')
        payload = {
            'public_base_url': 'https://server.example.com/coop', 'docker_nginx': True,
            'remote_bind_host': '172.17.0.1', 'ssh_target': 'root@server.example.com',
        }
        status, raw, _headers = self._call('/api/v1/tunnel/nginx-snippet', payload, self.token)
        self.assertEqual(status, 200, raw)
        snippet = json.loads(raw)
        self.assertIn('host.docker.internal', snippet['nginx_conf'])
        self.assertIn('location /coop/', snippet['nginx_conf'])
        self.assertTrue(snippet['docker_nginx'])

    def test_start_returns_subpath_scan_url_and_svg(self):
        status, raw, _headers = self._call('/api/v1/tunnel/start', self._start_body(), self.token)
        self.assertEqual(status, 200, raw)
        body = json.loads(raw)
        self.assertTrue(body['active'])
        self.assertEqual(body['public_url'], 'https://server.example.com/coop/')
        quick = body['quick_connect']
        parts = urlsplit(quick['scan_url'])
        self.assertEqual((parts.scheme, parts.netloc, parts.path, parts.fragment),
                         ('https', 'server.example.com', '/coop/', 'view-mobile'))
        self.assertTrue(quick['scan_url'].startswith('https://server.example.com/coop/?pair_cid='))
        self.assertEqual(parse_qs(parts.query)['pair_cid'], [quick['challenge_id']])
        self.assertIn('<svg', quick['qr_svg'])
        self.assertIn('</svg>', quick['qr_svg'])
        self.assertNotIn('<script', quick['qr_svg'].lower())

    def test_remote_host_hides_token_and_cookie_reads_inbox(self):
        status, raw, _headers = self._call('/api/v1/tunnel/start', self._start_body(), self.token)
        self.assertEqual(status, 200, raw)
        quick = json.loads(raw)['quick_connect']
        complete = {
            'challenge_id': quick['challenge_id'], 'one_time_code': quick['one_time_code'],
            'device_label': 'remote-phone',
        }
        status, raw, headers = self._call('/api/v1/pair/complete', complete)
        self.assertEqual(status, 200, raw)
        device = json.loads(raw)['device_token']
        self.assertIn('synodx_device_token=%s' % device, _header(headers, 'Set-Cookie'))
        remote = {'Host': 'server.example.com', 'X-Forwarded-Proto': 'https'}
        status, page, _headers = self._call('/', extra=remote)
        self.assertEqual(status, 200)
        self.assertNotIn(self.token, page)
        self.assertIn('content=""', page)
        cookie = dict(remote, Cookie='synodx_device_token=' + device)
        status, inbox, _headers = self._call('/api/v1/inbox', extra=cookie)
        self.assertEqual(status, 200, inbox)
        self.assertIn('help_requests', inbox)

    def test_active_tunnel_blocks_spoofed_loopback_until_stop(self):
        started = self._call('/api/v1/tunnel/start', self._start_body(), self.token)
        self.assertEqual(started[0], 200, started[1])
        quick = json.loads(started[1])['quick_connect']
        complete = {
            'challenge_id': quick['challenge_id'], 'one_time_code': quick['one_time_code'],
            'device_label': 'spoofed-loopback',
        }
        paired = self._call('/api/v1/pair/complete', complete)
        self.assertEqual(paired[0], 200, paired[1])
        device = json.loads(paired[1])['device_token']
        local = {'Host': '127.0.0.1'}
        status, page, _headers = self._call('/', extra=local)
        self.assertEqual(status, 200)
        self.assertIn('<meta name="coop-session-token" content="">', page)
        self.assertNotIn(self.token, page)
        bare = self._call('/api/v1/inbox', extra=local)
        self.assertEqual(bare[0], 403, bare[1])
        owned = self._call('/api/v1/inbox', token=self.token, extra=local)
        self.assertEqual(owned[0], 200, owned[1])
        cookie = {'Host': '127.0.0.1', 'Cookie': 'synodx_device_token=' + device}
        paired_read = self._call('/api/v1/inbox', extra=cookie)
        self.assertEqual(paired_read[0], 200, paired_read[1])
        stopped = self._call('/api/v1/tunnel/stop', {}, self.token)
        self.assertEqual(stopped[0], 200, stopped[1])
        status, page, _headers = self._call('/')
        self.assertEqual(status, 200)
        self.assertIn('<meta name="coop-session-token" content="%s">' % self.token, page)

    def test_stop_clears_the_tunnel(self):
        self.assertEqual(self._call('/api/v1/tunnel/start', self._start_body(), self.token)[0], 200)
        status, raw, _headers = self._call('/api/v1/tunnel/stop', {}, self.token)
        body = json.loads(raw)
        self.assertEqual((status, body['active'], body['provider'], body['public_url']), (200, False, None, None), raw)

    def _check_js(self, source):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not on PATH')
        path = self.root / 'tunnel-check.js'
        path.write_text(source, encoding='utf-8')
        result = subprocess.run([node, '--check', str(path)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_subpath_shim_and_tunnel_controls(self):
        html = render_dashboard_html(self.token, 'sample-repo')
        pane = render_mobile_sync_pane_html()
        box = pane[pane.index('id="mobile-pairing-box"'):pane.index('id="mobile-stage-list"')]
        for marker in _TUNNEL_IDS:
            self.assertIn('id="%s"' % marker, box)
        for bit in ('免 Tailscale 外网一键直连 (HTTPS)', 'id="btn-tunnel-start" class="btn-primary"', '一键打通外网并生成二维码', '断开隧道', '172.17.0.1 Docker 网桥', '127.0.0.1 宿主机直装 Nginx', 'id="tunnel-docker-nginx" type="checkbox" checked'):
            self.assertIn(bit, box)
        self.assertNotIn('0.0.0.0', box); self.assertIn(pane, html)
        script = html.split('<script>', 1)[1].split('</script>', 1)[0]
        for marker in _SHIM_MARKERS:
            self.assertIn(marker, script)
        self.assertIn('/api/v1/tunnel/start', script); self.assertIn('/api/v1/tunnel/prefs', script)
        fetched = self._call('/legacy')[1]; page = html + fetched
        self.assertIn('id="voice-submit-feedback"', fetched); self.assertNotIn('value="https://server.example.com/coop"', page); self.assertNotIn('value="root@server.example.com"', page)
        self.assertIn('pair-qr-host', script); self.assertIn('qr_svg', script); self._check_js(script); self._check_js(fetched.split('<script>', 1)[1].split('</script>', 1)[0])

    def test_prefs_persist_hide_and_reject(self):
        prefs = {'provider': 'custom_ssh', 'public_base_url': 'https://edge.example/coop', 'ssh_target': 'tunnel@edge.example', 'ssh_port': 22, 'remote_port': 18765, 'remote_bind_host': '127.0.0.1', 'docker_nginx': False, 'identity_file': 'id_ed25519'}
        self.assertEqual(self._call('/api/v1/tunnel/prefs', prefs, self.token)[0], 200)
        path = default_device_ledger_path(self.root).with_name('public-tunnel-prefs.json')
        disk = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual((disk.get('ssh_target'), disk.get('docker_nginx'), 'identity_file' in disk), ('tunnel@edge.example', False, False))
        self.assertEqual(json.loads(self._call('/api/v1/tunnel/status', token=self.token)[1])['saved_prefs'].get('ssh_target'), 'tunnel@edge.example')
        remote, extra = {'Host': 'phone.example', 'X-Forwarded-Proto': 'https'}, {}
        frozen = path.read_bytes()
        for role in ('viewer', 'operator'):
            challenge = json.loads(self._call('/api/v1/pair/challenge', {'role': role}, self.token)[1])
            done = json.loads(self._call('/api/v1/pair/complete', {'challenge_id': challenge['challenge_id'], 'one_time_code': challenge['one_time_code'], 'device_label': role})[1])
            extra = dict(remote, Authorization='Bearer ' + done['device_token'])
            hidden = json.loads(self._call('/api/v1/tunnel/status', extra=extra)[1])
            denied = self._call('/api/v1/tunnel/prefs', prefs, extra=extra)
            self.assertEqual((hidden['saved_prefs'], denied[0], path.read_bytes()), ({}, 403, frozen))
        snippet = self._call('/api/v1/tunnel/nginx-snippet', {}, extra=extra)
        self.assertEqual((snippet[0], 'server.example.com' in snippet[1]), (200, True), snippet[1])
        self.assertTrue('tunnel@edge.example' not in snippet[1] and 'https://edge.example/coop' not in snippet[1])
        self.assertIn('synodx_loopback_session=%s; HttpOnly' % self.token, _header(self._call('/')[2], 'Set-Cookie'))
        self.assertEqual(self._call('/api/v1/snapshot', extra={'Cookie': 'synodx_loopback_session=' + self.token})[0], 200)
        self.assertNotIn('synodx_loopback_session', _header(self._call('/', extra={'X-Forwarded-For': '198.51.100.8'})[2], 'Set-Cookie'))
        code, raw, _headers = self._call('/api/v1/tunnel/start', {}, self.token)
        started = json.loads(raw)
        self.assertEqual((code, started.get('public_url'), started.get('saved_prefs', {}).get('provider')), (200, 'https://edge.example/coop/', 'custom_ssh'))
        self.assertEqual(json.loads(self._call('/api/v1/tunnel/status', token=self.token)[1])['saved_prefs'].get('ssh_target'), 'tunnel@edge.example')
        frozen = path.read_bytes()
        for bad in ({'ssh_target': '-oProxyCommand=evil'}, {'remote_bind_host': '0.0.0.0'}, {'remote_port': 80}):
            self.assertEqual(self._call('/api/v1/tunnel/prefs', bad, self.token)[0], 400)
        self.assertEqual(path.read_bytes(), frozen)
        self.assertTrue(b'-oProxyCommand' not in frozen and b'0.0.0.0' not in frozen)

    def test_lax_secure_cookie_and_voice_task_feedback(self):
        self.server.coop_state['secure_transport'] = False
        challenge = json.loads(self._call('/api/v1/pair/challenge', {'role': 'operator', 'ttl_sec': 60}, self.token)[1])
        done = self._call('/api/v1/pair/complete', {'challenge_id': challenge['challenge_id'], 'one_time_code': challenge['one_time_code'], 'device_label': 'phone'}, extra={'X-Forwarded-Proto': 'https'})
        self.assertEqual(done[0], 200, done[1])
        cookie = _header(done[2], 'Set-Cookie')
        self.assertIn('SameSite=Lax', cookie); self.assertNotIn('SameSite=Strict', cookie); self.assertIn('; Secure', cookie); self.assertIn('HttpOnly', cookie)
        token = json.loads(done[1])['device_token']
        auth = {'Authorization': 'Bearer ' + token}
        saved_raw = self._call('/api/v1/voice/intake', {'raw_transcript': '呃，帮我检查构建', 'submit_as_help_request': True, 'title': '手机任务', 'work_ref': 'mobile-task'}, extra=auth)
        self.assertEqual(saved_raw[0], 200, saved_raw[1])
        saved = json.loads(saved_raw[1])
        listed = json.loads(self._call('/api/v1/voice/intakes?limit=8', extra=auth)[1])
        self.assertTrue(any(row.get('intake_id') == saved['intake_id'] for row in listed['intakes']))
        inbox = json.loads(self._call('/api/v1/inbox', extra=auth)[1])
        self.assertTrue(any(item.get('help_id') == saved['help_request']['help_id'] and item.get('status') == 'open' for item in inbox['help_requests']))
