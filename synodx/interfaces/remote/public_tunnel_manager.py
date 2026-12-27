"""Manage public tunnels and generate reverse proxy configuration."""

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from urllib.parse import urlsplit, urlunsplit

TUNNEL_PROVIDERS = ('custom_ssh', 'localhost_run', 'tailscale_serve', 'tailscale_funnel', 'cloudflared')
ALLOWED_REMOTE_BIND_HOSTS = ('127.0.0.1', '172.17.0.1')
_TARGET = re.compile(r'^[A-Za-z0-9._-]+(@[A-Za-z0-9._-]+)?$')
_PATH = re.compile(r'^[A-Za-z0-9._~/-]*$')


class PublicTunnelError(RuntimeError):
    def __init__(self, code, message=None, status_code=None):
        super().__init__(message or code)
        self.code = code
        self.status_code = status_code if status_code is not None else {
            'provider_binary_missing': 501, 'tunnel_start_failed': 502,
        }.get(code, 400)


def detect_tunnel_providers(*, which_fn=None):
    which = which_fn or shutil.which
    ssh = which('ssh')
    tailscale = which('tailscale')
    windows_path = r'C:\Program Files\Tailscale\tailscale.exe'
    if not tailscale and which_fn is None and os.path.isfile(windows_path):
        tailscale = windows_path
    specs = (
        ('custom_ssh', ssh, False, 'public_internet'),
        ('localhost_run', ssh, False, 'public_internet'),
        ('tailscale_serve', tailscale, True, 'private_tailnet'),
        ('tailscale_funnel', tailscale, False, 'public_internet'),
        ('cloudflared', which('cloudflared'), False, 'public_internet'),
    )
    return [dict(id=name, available=bool(binary), binary=binary,
                 phone_app_required=phone_app, https_ready=True, exposure=exposure)
            for name, binary, phone_app, exposure in specs]


def _port(value, name, minimum=1):
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= 65535:
        raise PublicTunnelError('invalid_argument', f'Invalid {name}')


def _target(value):
    if not isinstance(value, str) or value.startswith('-') or not _TARGET.fullmatch(value):
        raise PublicTunnelError('invalid_argument', 'Invalid SSH target')


def _bind(value):
    if value not in ALLOWED_REMOTE_BIND_HOSTS:
        raise PublicTunnelError('invalid_argument', 'Invalid remote bind host')


def _identity(value):
    if value is None:
        return
    if not isinstance(value, str) or not value:
        raise PublicTunnelError('invalid_argument', 'Invalid identity file')
    if value.startswith('-') or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise PublicTunnelError('invalid_identity_file', status_code=400)


def _url(value):
    try:
        parts = urlsplit(value)
        valid = (parts.scheme in ('http', 'https') and parts.hostname and
                 not parts.username and not parts.password and not parts.query and
                 not parts.fragment and _PATH.fullmatch(parts.path) and
                 parts.port != 0)
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise PublicTunnelError('invalid_argument', 'Invalid public base URL')
    path = parts.path.strip('/')
    return urlunsplit((parts.scheme, parts.netloc, '/' + path + '/' if path else '', '', ''))


def _nginx_headers(subpath):
    headers = ['    proxy_http_version 1.1;', '    proxy_set_header Host $host;',
               '    proxy_set_header X-Real-IP $remote_addr;',
               '    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;',
               '    proxy_set_header X-Forwarded-Proto $scheme;']
    if subpath:
        headers.append(f'    proxy_set_header X-Forwarded-Prefix /{subpath};')
    headers.extend(['    proxy_buffering off;', '    proxy_cache off;',
                    '    proxy_read_timeout 3600s;',
                    '    # Configure HSTS and security headers for your deployment.'])
    return headers


def generate_nginx_reverse_proxy_snippet(public_base_url: str, *, remote_port: int = 18765,
        ssh_target: str = 'user@server.example.com', local_port: int = 8765,
        ssh_port: int = 22, docker_nginx: bool = True,
        remote_bind_host: str = '172.17.0.1') -> dict:
    clean_url = _url(public_base_url)
    _port(remote_port, 'remote_port', 1024)
    _port(local_port, 'local_port')
    _port(ssh_port, 'ssh_port')
    _target(ssh_target)
    _bind(remote_bind_host)
    subpath = urlsplit(clean_url).path.strip('/')
    upstream = f'http://{"host.docker.internal" if docker_nginx else "127.0.0.1"}:{remote_port}'
    lines = []
    if subpath:
        lines.append(f'location = /{subpath} {{ return 301 /{subpath}/; }}')
    location = f'/{subpath}/' if subpath else '/'
    lines.extend([f'location {location} {{', f'    proxy_pass {upstream}{"/" if subpath else ""};'])
    lines.extend(_nginx_headers(subpath))
    lines.append('}')
    note = ''
    if docker_nginx:
        note = 'Add extra_hosts: ["host.docker.internal:host-gateway"] to the nginx service.'
        if remote_bind_host != '127.0.0.1':
            note += ' Set GatewayPorts clientspecified in /etc/ssh/sshd_config.'
    preview = f'ssh -N -R {remote_bind_host}:{remote_port}:127.0.0.1:{local_port} -p {ssh_port} {ssh_target}'
    return dict(public_base_url=clean_url, remote_port=remote_port, docker_nginx=bool(docker_nginx),
                remote_bind_host=remote_bind_host, nginx_conf='\n'.join(lines),
                ssh_command_preview=preview, docker_compose_note=note)


def _validate_start_args(provider, local_port, public_base_url, ssh_target, ssh_port,
                         remote_port, remote_bind_host, identity_file, timeout):
    if provider not in TUNNEL_PROVIDERS:
        raise PublicTunnelError('invalid_argument', 'Invalid provider')
    _port(local_port, 'local_port')
    _port(ssh_port, 'ssh_port')
    _port(remote_port, 'remote_port', 1024)
    _bind(remote_bind_host)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout < float('inf'):
        raise PublicTunnelError('invalid_argument', 'Invalid startup timeout')
    _identity(identity_file)
    if provider == 'custom_ssh':
        _target(ssh_target)
        return _url(public_base_url)
    return None


def _build_tunnel_command(provider, binary, local_port, ssh_target, ssh_port,
                          remote_port, remote_bind_host, identity_file):
    if provider == 'custom_ssh':
        argv = [binary, '-N', '-o', 'ExitOnForwardFailure=yes', '-o', 'BatchMode=yes',
                '-o', 'ServerAliveInterval=30', '-o', 'ServerAliveCountMax=3', '-o', 'TCPKeepAlive=yes',
                '-R', f'{remote_bind_host}:{remote_port}:127.0.0.1:{local_port}', '-p', str(ssh_port)]
        if identity_file is not None:
            argv.extend(['-i', identity_file])
        return argv + [ssh_target]
    if provider == 'localhost_run':
        return [binary, '-o', 'StrictHostKeyChecking=accept-new', '-R',
                f'80:127.0.0.1:{local_port}', 'nokey@localhost.run']
    if provider == 'tailscale_serve':
        return [binary, 'serve', str(local_port)]
    if provider == 'tailscale_funnel':
        return [binary, 'funnel', str(local_port)]
    return [binary, 'tunnel', '--url', f'http://127.0.0.1:{local_port}']


def _read_output(stream, output):
    try:
        for line in iter(stream.readline, ''):
            output.put(line)
    finally:
        output.put(None)


def _tailscale_url(binary, timeout):
    try:
        result = subprocess.run([binary, 'status', '--json'], capture_output=True,
                                text=True, timeout=timeout, check=True)
        name = json.loads(result.stdout)['Self']['DNSName'].rstrip('.')
        if re.fullmatch(r'[A-Za-z0-9.-]+', name):
            return 'https://' + name
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        pass
    return None


def _await_tunnel_url(provider, process, binary, configured_url, timeout):
    deadline = time.monotonic() + timeout
    if provider == 'custom_ssh':
        time.sleep(min(0.35, timeout))
        if timeout < 0.35 or process.poll() is not None:
            raise PublicTunnelError('tunnel_start_failed', 'SSH tunnel did not start')
        return configured_url
    if provider in ('tailscale_serve', 'tailscale_funnel'):
        url = _tailscale_url(binary, max(0.01, deadline - time.monotonic()))
        if url and process.poll() is None:
            return url
        raise PublicTunnelError('tunnel_start_failed', 'Tailscale tunnel did not start')
    output = queue.Queue()
    threading.Thread(target=_read_output, args=(process.stdout, output), daemon=True).start()
    domain = 'lhr.life' if provider == 'localhost_run' else 'trycloudflare.com'
    pattern = re.compile(r'https://[A-Za-z0-9-]+\.' + re.escape(domain) + r'(?=[/\s\x1b]|$)')
    while time.monotonic() < deadline:
        try:
            line = output.get(timeout=min(0.1, max(0.001, deadline - time.monotonic())))
        except queue.Empty:
            if process.poll() is not None:
                break
            continue
        if line is None:
            break
        match = pattern.search(line)
        if match and process.poll() is None:
            return match.group(0)
    raise PublicTunnelError('tunnel_start_failed', 'Tunnel URL was not found')


def _terminate(process):
    if process is None or process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=2)


class PublicTunnelManager:
    def __init__(self, *, spawner=None, which_fn=None):
        self._lock = threading.RLock()
        self._spawner = spawner
        self._which = which_fn
        self._process = None
        self._provider = None
        self._public_url = None
        self._local_port = None

    def status(self) -> dict:
        with self._lock:
            active = self._process is not None and self._process.poll() is None
            return dict(active=active, provider=self._provider if active else None,
                        public_url=self._public_url if active else None,
                        pid=getattr(self._process, 'pid', None) if active else None,
                        local_port=self._local_port if active else None,
                        providers=detect_tunnel_providers(which_fn=self._which))

    def stop(self) -> dict:
        with self._lock:
            try:
                _terminate(self._process)
            finally:
                self._process = self._provider = self._public_url = self._local_port = None
            return {'ok': True, 'stopped': True}

    def start(self, provider: str, *, local_port: int, public_base_url: str | None = None,
              ssh_target: str | None = None, ssh_port: int = 22, remote_port: int = 18765,
              remote_bind_host: str = '127.0.0.1', identity_file: str | None = None,
              startup_timeout_sec: float = 8.0) -> dict:
        url = _validate_start_args(provider, local_port, public_base_url, ssh_target,
                                   ssh_port, remote_port, remote_bind_host, identity_file, startup_timeout_sec)
        with self._lock:
            self.stop()
            info = next(p for p in detect_tunnel_providers(which_fn=self._which) if p['id'] == provider)
            if not info['available']:
                raise PublicTunnelError('provider_binary_missing')
            argv = _build_tunnel_command(provider, info['binary'], local_port, ssh_target,
                                         ssh_port, remote_port, remote_bind_host, identity_file)
            process = None
            try:
                if self._spawner:
                    process, injected_url = self._spawner(provider, argv, local_port)
                    url = url or injected_url
                else:
                    process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                               text=True, bufsize=1, stdin=subprocess.DEVNULL)
                    url = _await_tunnel_url(provider, process, info['binary'], url, startup_timeout_sec)
                if process.poll() is not None or not url:
                    raise PublicTunnelError('tunnel_start_failed')
                self._process, self._provider = process, provider
                self._public_url, self._local_port = url, local_port
            except Exception as exc:
                _terminate(process)
                if isinstance(exc, PublicTunnelError):
                    raise
                raise PublicTunnelError('tunnel_start_failed', str(exc)) from exc
            return self.status()
