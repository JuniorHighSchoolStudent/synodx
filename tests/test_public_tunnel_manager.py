import subprocess
import unittest

from synodx.interfaces.remote.public_tunnel_manager import PublicTunnelError, PublicTunnelManager, TUNNEL_PROVIDERS, detect_tunnel_providers, generate_nginx_reverse_proxy_snippet


class FakeProcess:
    def __init__(self):
        self.pid = 123
        self.running = True
        self.killed = False

    def poll(self):
        return None if self.running else 0

    def terminate(self):
        self.running = False

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.killed = True
        self.running = False


class TunnelTests(unittest.TestCase):
    def test_subpath_proxy(self):
        result = generate_nginx_reverse_proxy_snippet('https://server.example.com/coop')
        self.assertIn('location = /coop { return 301 /coop/; }', result['nginx_conf'])
        self.assertIn('location /coop/ {', result['nginx_conf'])
        self.assertIn('proxy_pass http://host.docker.internal:18765/;', result['nginx_conf'])
        self.assertIn('X-Forwarded-Prefix /coop;', result['nginx_conf'])
        self.assertIn('host-gateway', result['docker_compose_note'])
        self.assertIn('GatewayPorts clientspecified', result['docker_compose_note'])
        self.assertEqual(result['public_base_url'], 'https://server.example.com/coop/')

    def test_root_proxy(self):
        result = generate_nginx_reverse_proxy_snippet('https://server.example.com', docker_nginx=False)
        self.assertIn('location / {', result['nginx_conf'])
        self.assertIn('proxy_pass http://127.0.0.1:18765;', result['nginx_conf'])
        self.assertIn('proxy_buffering off;', result['nginx_conf'])
        self.assertEqual(result['docker_compose_note'], '')

    def test_rejects_injection_and_invalid_bind(self):
        bad_nginx = ({'ssh_target': '-oProxyCommand=bad'}, {'remote_bind_host': '192.0.2.1'}, {'remote_bind_host': '0.0.0.0'})
        for kwargs in bad_nginx:
            with self.subTest(kwargs=kwargs), self.assertRaises(PublicTunnelError):
                generate_nginx_reverse_proxy_snippet('https://server.example.com/coop', **kwargs)
        manager = PublicTunnelManager(which_fn=lambda name: name)
        bad_start = bad_nginx + (
            {'ssh_target': 'user@server.example.com', 'remote_bind_host': '192.0.2.1'},
            {'ssh_target': 'user@server.example.com', 'remote_bind_host': '0.0.0.0'})
        for kwargs in bad_start:
            with self.subTest(kwargs=kwargs), self.assertRaises(PublicTunnelError):
                manager.start('custom_ssh', local_port=8765, public_base_url='https://server.example.com/coop', **kwargs)
        for identity in ('-oProxyCommand=...', 'id_rsa\n-oProxyCommand=x'):
            with self.subTest(identity=identity), self.assertRaises(PublicTunnelError) as caught:
                manager.start('custom_ssh', local_port=8765, public_base_url='https://server.example.com/coop',
                              ssh_target='user@server.example.com', identity_file=identity)
            self.assertEqual((caught.exception.code, caught.exception.status_code), ('invalid_identity_file', 400))

    def test_lifecycle_all_providers(self):
        calls = []
        def spawn(provider, argv, port):
            process = FakeProcess()
            calls.append((provider, argv, port, process))
            return process, 'https://server.example.com/'
        manager = PublicTunnelManager(spawner=spawn, which_fn=lambda name: name)
        for provider in TUNNEL_PROVIDERS:
            with self.subTest(provider=provider):
                status = manager.start(provider, local_port=8765,
                    public_base_url='https://server.example.com/coop', ssh_target='user@server.example.com')
                self.assertTrue(status['active'])
                self.assertEqual(status['provider'], provider)
                self.assertEqual(status['pid'], 123)
                self.assertEqual(status['local_port'], 8765)
                self.assertEqual(manager.status()['provider'], provider)
                if provider == 'custom_ssh':
                    self.assertEqual(status['public_url'], 'https://server.example.com/coop/')
                    argv = calls[-1][1]
                    self.assertIn('127.0.0.1:18765:127.0.0.1:8765', argv)
                    self.assertEqual(argv[argv.index('BatchMode=yes') - 1], '-o')
                    for flag in ('ServerAliveInterval=30', 'ServerAliveCountMax=3', 'TCPKeepAlive=yes'):
                        self.assertIn(flag, argv)
                        self.assertEqual(argv[argv.index(flag) - 1], '-o')
                self.assertEqual(manager.stop(), {'ok': True, 'stopped': True})
                self.assertFalse(manager.status()['active'])
                self.assertFalse(calls[-1][3].running)

    def test_missing_binary(self):
        manager = PublicTunnelManager(which_fn=lambda name: None)
        with self.assertRaises(PublicTunnelError) as caught:
            manager.start('cloudflared', local_port=8765)
        self.assertEqual(caught.exception.code, 'provider_binary_missing')
        self.assertEqual(caught.exception.status_code, 501)
        self.assertTrue(all(not p['available'] for p in detect_tunnel_providers(which_fn=lambda name: None)))

    def test_start_replaces_existing_process(self):
        processes = []
        def spawn(provider, argv, port):
            process = FakeProcess()
            processes.append(process)
            return process, 'https://server.example.com/'
        manager = PublicTunnelManager(spawner=spawn, which_fn=lambda name: name)
        manager.start('cloudflared', local_port=8765)
        manager.start('localhost_run', local_port=8766)
        self.assertFalse(processes[0].running)
        self.assertTrue(processes[1].running)
        manager.stop()

    def test_stop_kills_unresponsive_process(self):
        class SlowProcess(FakeProcess):
            def terminate(self):
                pass
            def wait(self, timeout=None):
                if self.running:
                    raise subprocess.TimeoutExpired('tunnel', timeout)
                return 0
        process = SlowProcess()
        manager = PublicTunnelManager(spawner=lambda *args: (process, 'https://server.example.com/'),
                                      which_fn=lambda name: name)
        manager.start('cloudflared', local_port=8765)
        manager.stop()
        self.assertTrue(process.killed)


if __name__ == '__main__':
    unittest.main()
