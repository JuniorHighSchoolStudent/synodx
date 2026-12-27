"""Tests for mobile connection discovery and pairing links."""

import json
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server, probe_coop_dashboard_api
from synodx.interfaces.dashboard.dashboard_service_manager import get_dashboard_service_status, start_dashboard_service, stop_dashboard_service
from synodx.policy.lifecycle.device_pairing_policy import DevicePairingError, enforce_network_bind_guard
from synodx.interfaces.remote.mobile_quick_connect import build_android_scan_url, build_quick_connect_bundle, classify_ipv4_host, detect_local_connect_urls, resolve_pairing_endpoint
from synodx.interfaces.remote.qr_matrix_svg import render_qr_ansi, render_qr_svg


class _RouteSocket:
    def __init__(self, routes):
        self._routes = routes
        self._bound = '0.0.0.0'

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def connect(self, address):
        self._bound = self._routes[address[0]]

    def getsockname(self):
        return (self._bound, 80)


class HostClassificationTests(unittest.TestCase):
    def test_host_classes(self):
        examples = {
            '100.88.1.2': 'tailscale',
            '192.168.1.50': 'lan',
            '127.0.0.1': 'loopback',
            '::1': 'loopback',
            'localhost': 'loopback',
            'example.com': 'hostname',
            '8.8.8.8': 'public',
            '172.32.0.1': 'public',
        }
        for host, expected in examples.items():
            with self.subTest(host=host):
                self.assertEqual(classify_ipv4_host(host), expected)

    def test_discovery_priority_and_deduplication(self):
        result = detect_local_connect_urls(
            8765, candidate_hosts=['192.168.1.50', '100.88.1.2', '100.88.1.2'],
        )
        self.assertEqual(result['recommended_url'], 'http://100.88.1.2:8765')
        self.assertEqual(result['source'], 'tailscale')
        self.assertEqual(len(result['candidates']), 2)
        self.assertTrue(result['browser_mic_requires_https'])
        lan = detect_local_connect_urls(80, candidate_hosts=['192.168.1.50'])
        self.assertEqual(lan['recommended_url'], 'http://192.168.1.50:80')
        fallback = detect_local_connect_urls(80, candidate_hosts=['8.8.8.8'])
        self.assertEqual(fallback['recommended_url'], 'http://127.0.0.1:80')
        self.assertFalse(fallback['browser_mic_requires_https'])

    def test_explicit_and_validation(self):
        result = detect_local_connect_urls(
            443, explicit_url=' https://demo.trycloudflare.com ', candidate_hosts=[],
        )
        self.assertEqual(result['recommended_url'], 'https://demo.trycloudflare.com')
        self.assertEqual(result['source'], 'explicit')
        self.assertFalse(result['browser_mic_requires_https'])
        local = detect_local_connect_urls(80, explicit_url='http://localhost:80', candidate_hosts=[])
        self.assertFalse(local['browser_mic_requires_https'])
        for kwargs in ({'port': 0}, {'port': 65536}, {'port': 80, 'scheme': 'ftp'},
                       {'port': 80, 'explicit_url': 'ftp://example.com'}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                detect_local_connect_urls(**kwargs)


class ScanUrlTests(unittest.TestCase):
    def test_scan_url_encodes_values_and_preserves_path(self):
        url = build_android_scan_url('https://example.com/base?old=1#old', 'a b', 'x&y')
        parts = urlsplit(url)
        self.assertEqual((parts.scheme, parts.netloc, parts.path),
                         ('https', 'example.com', '/base'))
        self.assertEqual(parse_qs(parts.query), {'pair_cid': ['a b'], 'pair_code': ['x&y']})
        self.assertEqual(parts.fragment, 'view-mobile')
        self.assertEqual(urlsplit(build_android_scan_url('http://example.com', 'a', 'b')).path, '/')

    def test_invalid_inputs(self):
        for endpoint, challenge, code in (
            ('ftp://example.com', 'a', 'b'), ('http:///missing', 'a', 'b'),
            ('http://example.com', '', 'b'), ('http://example.com', 'a', ' '),
        ):
            with self.subTest(endpoint=endpoint, challenge=challenge, code=code):
                with self.assertRaises(ValueError):
                    build_android_scan_url(endpoint, challenge, code)


class BundleTests(unittest.TestCase):
    def test_real_challenge_and_qr_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / 'pairing.json'
            result = build_quick_connect_bundle(
                ledger, endpoint_url='http://127.0.0.1:8765', candidate_hosts=[],
            )
            self.assertTrue(ledger.exists())
            self.assertTrue(result['challenge_id'])
            self.assertTrue(result['one_time_code'])
            self.assertIn('qr_payload', result)
            parsed = urlsplit(result['scan_url'])
            self.assertEqual(parse_qs(parsed.query), {
                'pair_cid': [result['challenge_id']],
                'pair_code': [result['one_time_code']],
            })
            self.assertEqual(result['qr_svg'], render_qr_svg(result['scan_url']))
            self.assertEqual(result['qr_ansi'], render_qr_ansi(result['scan_url']))
            self.assertFalse(result['install_required'])
            self.assertEqual(result['session_persistence'], 'http_only_cookie_30d')

    def test_original_payload_is_retained_and_qr_is_optional(self):
        challenge = {'challenge_id': 'cid', 'one_time_code': 'code', 'qr_payload': 'original'}
        with patch('synodx.interfaces.remote.mobile_quick_connect.create_pairing_challenge', return_value=challenge):
            result = build_quick_connect_bundle(
                Path('unused'), candidate_hosts=[], include_svg=False, include_ansi=False,
            )
        self.assertEqual(result['qr_payload'], 'original')
        self.assertNotIn('qr_svg', result)
        self.assertNotIn('qr_ansi', result)
        self.assertNotIn('scan_url', challenge)


class PairingEndpointTests(unittest.TestCase):
    def test_resolve_pairing_endpoint_uses_detected_url_for_loopback(self):
        with patch('synodx.interfaces.remote.mobile_quick_connect._local_ipv4_hosts', return_value=['192.168.208.1', '100.88.1.2']):
            detected = 'http://100.88.1.2:8765'
            self.assertEqual(resolve_pairing_endpoint('127.0.0.1:8765', 8765), detected)
            self.assertEqual(resolve_pairing_endpoint('[::1]:8765', 8765), detected)
            self.assertEqual(resolve_pairing_endpoint('localhost:8765', 8765), detected)
            self.assertEqual(resolve_pairing_endpoint(None, 8765), detected)
            self.assertEqual(resolve_pairing_endpoint('  ', 8765), detected)
        with patch('synodx.interfaces.remote.mobile_quick_connect._local_ipv4_hosts', return_value=['192.168.1.91']):
            self.assertEqual(resolve_pairing_endpoint('127.0.0.1:80', 80), 'http://192.168.1.91:80')
        self.assertEqual(resolve_pairing_endpoint('192.168.1.50:8765', 8765), 'http://192.168.1.50:8765')
        explicit = resolve_pairing_endpoint('127.0.0.1:8765', 8765, explicit_url=' http://203.0.113.8:9 ')
        self.assertEqual(explicit, 'http://203.0.113.8:9')

    def test_auto_discovery_filters_virtual_tun_and_ranks_route(self):
        routes = {'8.8.8.8': '192.168.1.91', '100.100.100.100': '100.64.1.8'}
        names = ('198.18.0.1', '169.254.1.9', '0.0.0.0', '224.0.0.1', '192.168.208.1')
        records = [(socket.AF_INET, socket.SOCK_STREAM, 0, '', (host, 0)) for host in names]
        with patch('synodx.interfaces.remote.mobile_quick_connect.socket.getaddrinfo', return_value=records), \
                patch('synodx.interfaces.remote.mobile_quick_connect.socket.socket', side_effect=lambda *_a, **_k: _RouteSocket(routes)):
            found = detect_local_connect_urls(8765)
        hosts = [item['host'] for item in found['candidates']]
        self.assertEqual(hosts, ['192.168.1.91', '100.64.1.8', '192.168.208.1'])
        self.assertNotIn('198.18.0.1', hosts)
        self.assertEqual(found['recommended_url'], 'http://100.64.1.8:8765')
        self.assertLess(hosts.index('192.168.1.91'), hosts.index('192.168.208.1'))
        kept = detect_local_connect_urls(80, candidate_hosts=['198.18.0.1', '8.8.8.8'])
        self.assertEqual([item['host'] for item in kept['candidates']], ['198.18.0.1', '8.8.8.8'])
        self.assertEqual(kept['recommended_url'], 'http://127.0.0.1:80')

    def test_lan_pairing_allows_wildcard_bind_without_https(self):
        allowed = enforce_network_bind_guard('0.0.0.0', pairing_enabled=True, allow_lan_pairing=True)
        self.assertEqual(allowed, {'allowed': True, 'mode': 'paired_remote', 'bind_host': '0.0.0.0'})

    def test_auto_discovery_filters_loopback_and_rejects_unpaired_wildcard(self):
        names = ('127.0.0.1', '127.0.1.1', '192.168.1.20')
        records = [(socket.AF_INET, socket.SOCK_STREAM, 0, '', (host, 0)) for host in names]
        routes = {'8.8.8.8': '127.0.0.1', '100.100.100.100': '192.168.1.20'}
        sock = patch('synodx.interfaces.remote.mobile_quick_connect.socket.socket', side_effect=lambda *_a, **_k: _RouteSocket(routes))
        info = patch('synodx.interfaces.remote.mobile_quick_connect.socket.getaddrinfo', return_value=records)
        with sock, info:
            found = detect_local_connect_urls(8765)
        hosts = [item['host'] for item in found['candidates']]
        self.assertNotIn('127.0.0.1', hosts)
        self.assertNotIn('127.0.1.1', hosts)
        self.assertIn('192.168.1.20', hosts)
        with self.assertRaisesRegex(DevicePairingError, 'unsafe_non_loopback_bind_rejected'):
            enforce_network_bind_guard('0.0.0.0', pairing_enabled=False, allow_lan_pairing=True)


def _http_status(port, path):
    url = f'http://127.0.0.1:{int(port)}{path}'
    try:
        with urllib.request.urlopen(url, timeout=1) as resp:
            return resp.status
    except urllib.error.HTTPError as error:
        return error.code


class _ForeignProjectsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"projects":[]}'
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


class RemoteManifestProbeTests(unittest.TestCase):
    def test_paired_manifest_probe_and_detached_remote_lifecycle(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'project'
            project.mkdir()
            server, _token = make_dashboard_server(
                project, 0, bind_host='0.0.0.0', enable_device_pairing=True, allow_lan_pairing=True)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                self._assert_paired_probe(server.server_port)
                state_path = root / 'service-state.json'
                self._assert_detached_remote(project, state_path, root / 'registry.json')
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)

    def _assert_paired_probe(self, port):
        self.assertTrue(probe_coop_dashboard_api(port))
        self.assertEqual(_http_status(port, '/api/v1/projects'), 403)
        self._assert_foreign_rejected()

    def _assert_foreign_rejected(self):
        server = HTTPServer(('127.0.0.1', 0), _ForeignProjectsHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            self.assertFalse(probe_coop_dashboard_api(server.server_port))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)

    def _assert_detached_remote(self, project, state_path, registry_path):
        live = None
        try:
            started = start_dashboard_service(
                project, port=0, remote=True, open_browser=False,
                registry_path=registry_path, service_state_path=state_path)
            live = int(started['port'])
            status = get_dashboard_service_status(project, port=live, service_state_path=state_path)
            stored = json.loads(state_path.read_text(encoding='utf-8'))
            self.assertIs(started['online'], True)
            self.assertIs(status['online'], True)
            self.assertIs(stored['remote'], True)
            self.assertTrue(probe_coop_dashboard_api(live))
        finally:
            stop_port = 0 if live is None else live
            stopped = stop_dashboard_service(port=stop_port, service_state_path=state_path)
        self.assertIs(stopped['online'], False)
        self.assertEqual(stopped['service_action'], 'stopped')


if __name__ == '__main__':
    unittest.main()
