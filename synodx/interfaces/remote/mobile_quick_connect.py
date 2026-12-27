"""Helpers for connecting an Android browser to a pairing endpoint."""

import ipaddress
import socket
from pathlib import Path
from urllib.parse import urlencode, urlsplit, urlunsplit

from synodx.policy.lifecycle.device_pairing_policy import create_pairing_challenge, is_loopback_host
from synodx.interfaces.remote.qr_matrix_svg import render_qr_ansi, render_qr_svg


_TAILSCALE = ipaddress.ip_network('100.64.0.0/10')
_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(value)
    for value in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')
)
_BENCHMARK_V4 = ipaddress.ip_network('198.18.0.0/15')


def classify_ipv4_host(host: str) -> str:
    """Classify an IP literal or hostname for local connection selection."""
    if host.lower() == 'localhost':
        return 'loopback'
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return 'hostname'
    if address.is_loopback:
        return 'loopback'
    if isinstance(address, ipaddress.IPv4Address):
        if address in _TAILSCALE:
            return 'tailscale'
        if any(address in network for network in _PRIVATE_NETWORKS):
            return 'lan'
    return 'public'


def _usable_discovered_ipv4(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if not isinstance(address, ipaddress.IPv4Address):
        return False
    if address.is_loopback or address.is_multicast or address.is_unspecified or address.is_link_local:
        return False
    return address not in _BENCHMARK_V4


def _probe_route_ipv4() -> list[str]:
    hosts = []
    for destination in ('8.8.8.8', '100.100.100.100'):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect((destination, 80))
                hosts.append(probe.getsockname()[0])
        except OSError:
            continue
    return hosts


def _hostname_ipv4() -> list[str]:
    try:
        records = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        return []
    return [record[4][0] for record in records]


def _local_ipv4_hosts() -> list[str]:
    # UDP route probes rank the primary NIC ahead of later virtual adapters.
    ordered = _probe_route_ipv4() + _hostname_ipv4()
    return [host for host in ordered if _usable_discovered_ipv4(host)]


def _candidate_entries(hosts, scheme: str, port: int) -> list[dict]:
    entries = []
    seen = set()
    for host in hosts:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            continue
        if not isinstance(address, ipaddress.IPv4Address):
            continue
        normalized = str(address)
        if normalized in seen:
            continue
        seen.add(normalized)
        entries.append({'url': f'{scheme}://{normalized}:{port}',
                        'kind': classify_ipv4_host(normalized),
                        'host': normalized})
    return entries


def detect_local_connect_urls(
    port: int, *, scheme: str = 'http', explicit_url: str | None = None,
    candidate_hosts: list[str] | tuple[str, ...] | None = None,
) -> dict:
    """Discover and rank addresses usable by a mobile browser."""
    if scheme not in ('http', 'https'):
        raise ValueError('scheme must be http or https')
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError('port must be between 1 and 65535')
    explicit = explicit_url.strip() if explicit_url is not None else ''
    if explicit and not explicit.startswith(('http://', 'https://')):
        raise ValueError('explicit_url must start with http:// or https://')
    hosts = _local_ipv4_hosts() if candidate_hosts is None else candidate_hosts
    candidates = _candidate_entries(hosts, scheme, port)
    recommended = f'{scheme}://127.0.0.1:{port}'
    source = 'loopback'
    for kind in ('tailscale', 'lan'):
        match = next ( (item for item in candidates if item['kind'] == kind), None )
        if match is not None:
            recommended, source = match['url'], kind
            break
    if explicit:
        recommended, source = explicit, 'explicit'
    parsed = urlsplit(recommended)
    loopback = classify_ipv4_host(parsed.hostname or '') == 'loopback'
    requires_https = not recommended.startswith('https://') and not loopback
    return {
        'recommended_url': recommended,
        'source': source,
        'candidates': candidates,
        'browser_mic_requires_https': requires_https,
        'android_notes': [
            'Open the scan link in a browser on the Android device.',
            'Browser microphone access requires HTTPS unless the host is loopback.',
        ],
    }


def _host_from_header(host_header: str | None) -> str:
    raw = host_header.strip() if isinstance(host_header, str) else ''
    if raw.startswith('['):
        end = raw.find(']')
        return raw[:end + 1] if end > 0 else raw
    if raw.count(':') == 1:
        return raw.split(':', 1)[0]
    return raw


def resolve_pairing_endpoint(
    host_header: str | None, port: int, explicit_url: str | None = None,
) -> str:
    """Return the pairing URL a phone should open."""
    if isinstance(explicit_url, str) and explicit_url.strip():
        return explicit_url.strip()
    host_part = _host_from_header(host_header)
    if not host_part or is_loopback_host(host_part):
        return detect_local_connect_urls(port)['recommended_url']
    return 'http://' + host_header.strip()


def build_android_scan_url(
    endpoint_url: str, challenge_id: str, one_time_code: str, *,
    fragment: str = 'view-mobile',
) -> str:
    """Build the browser entry URL carrying a one-time pairing challenge."""
    try:
        parts = urlsplit(endpoint_url)
    except (TypeError, ValueError) as exc:
        raise ValueError('endpoint_url must be an HTTP or HTTPS URL') from exc
    if parts.scheme not in ('http', 'https') or not parts.netloc:
        raise ValueError('endpoint_url must be an HTTP or HTTPS URL')
    if not isinstance(challenge_id, str) or not challenge_id.strip():
        raise ValueError('challenge_id must be a non-empty string')
    if not isinstance(one_time_code, str) or not one_time_code.strip():
        raise ValueError('one_time_code must be a non-empty string')
    query = urlencode({'pair_cid': challenge_id, 'pair_code': one_time_code})
    return urlunsplit((parts.scheme, parts.netloc, parts.path or '/', query, fragment))


def build_quick_connect_bundle(
    ledger_path: Path, *, endpoint_url: str | None = None, port: int = 8765,
    scheme: str = 'http', role: str = 'owner', ttl_sec: int = 60,
    include_ansi: bool = True, include_svg: bool = True, candidate_hosts=None,
) -> dict:
    """Create a pairing challenge and browser-friendly QR representations."""
    discovery = detect_local_connect_urls(
        port, scheme=scheme, explicit_url=endpoint_url, candidate_hosts=candidate_hosts,
    )
    resolved_url = discovery['recommended_url']
    challenge = create_pairing_challenge(
        ledger_path, role=role, endpoint_url=resolved_url, ttl_sec=ttl_sec,
    )
    scan_url = build_android_scan_url(
        resolved_url, challenge['challenge_id'], challenge['one_time_code'],
    )
    bundle = dict(challenge)
    bundle.update({
        'scan_url': scan_url,
        'network_discovery': discovery,
        'install_required': False,
        'session_persistence': 'http_only_cookie_30d',
    })
    if include_svg:
        bundle['qr_svg'] = render_qr_svg(scan_url)
    if include_ansi:
        bundle['qr_ansi'] = render_qr_ansi(scan_url)
    return bundle
