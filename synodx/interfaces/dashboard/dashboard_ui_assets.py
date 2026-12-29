"""Offline SPA static dashboard hosting and zero-build PWA manifest/worker helpers."""
from __future__ import annotations

import json
import re
from html import escape
from pathlib import Path
from urllib.parse import quote, unquote

_ICON_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'>"
    "<rect width='64' height='64' rx='12' fill='#0f172a'/>"
    "<path d='M18 42h28M32 16v26' stroke='#38bdf8' stroke-width='6' fill='none'/>"
    "</svg>"
)

_SERVICE_WORKER_JS = r"""
"use strict";
self.addEventListener("install", (event) => { event.waitUntil(self.skipWaiting()); });
self.addEventListener("activate", (event) => { event.waitUntil(self.clients.claim()); });
self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url), accept = event.request.headers.get("accept") || "";
  if (accept.indexOf("text/event-stream") !== -1) { event.respondWith(fetch(event.request)); return; }
  if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/archify/')) { event.respondWith(fetch(event.request)); return; }
  event.respondWith(fetch(event.request));
});
""".strip() + "\n"

_SUBPATH_PREFIX_JS_TEMPLATE = r"""{
const _route = __PAGE_ROUTE__;
const _rawPath = (window.location && window.location.pathname ? window.location.pathname : "/").replace(/\/index\.html$/, "");
const raw = _rawPath.replace(/\/+$/, "");
const pfx = (raw.indexOf("..") >= 0 || raw.indexOf("//") >= 0 || raw.indexOf(":") >= 0) ? "" : raw;
window.__SYNODX_BASE_PATH__ = pfx;
const hasPfx = url => !!(pfx && url.indexOf(pfx) === 0 && /^(?:[/?#]|$)/.test(url.slice(pfx.length)));
const prefixUrl = url => (pfx && !hasPfx(url)) ? pfx + url : url;
document.querySelectorAll('a[href^="/archify/"], a[href^="/api/"], link[rel="manifest"]').forEach(l => { const href = l.getAttribute("href"); if (href) l.setAttribute("href", prefixUrl(href)); });
document.querySelectorAll('iframe[data-src^="/archify/"]').forEach(f => { if (f.dataset.src) f.dataset.src = prefixUrl(f.dataset.src); });
const replace = history.replaceState.bind(history);
history.replaceState = (state, title, url) => replace(state, title, typeof url === "string" && /^\/(?!\/)/.test(url) ? prefixUrl(url) : url);
const _fetch = window.fetch;
window.fetch = function (input, init) { return _fetch.call(this, typeof input === "string" && (input.indexOf("/api/") === 0 || input.indexOf("/archify/") === 0 || input.indexOf("/manifest.webmanifest") === 0 || input.indexOf("/sw.js") === 0) ? prefixUrl(input) : input, init); };
if (window.EventSource) { const _ES = window.EventSource; window.EventSource = function (url, cfg) { return new _ES(typeof url === "string" && url.indexOf("/api/") === 0 ? prefixUrl(url) : url, cfg); }; }
if (navigator.serviceWorker?.register) { const _reg = navigator.serviceWorker.register.bind(navigator.serviceWorker); navigator.serviceWorker.register = (url, opts) => _reg(url === "/sw.js" ? pfx + "/sw.js" : url, opts); }
}""".strip("\n")

_STATIC_ASSET_MIMES = {
    '.js': 'application/javascript; charset=utf-8',
    '.css': 'text/css; charset=utf-8',
    '.svg': 'image/svg+xml',
    '.woff2': 'font/woff2',
    '.png': 'image/png',
    '.json': 'application/json; charset=utf-8',
}
_TOKEN_META_RE = re.compile(r'<meta\s+name="coop-session-token"[^>]*>', re.IGNORECASE)
_PROJECT_META_RE = re.compile(r'<meta\s+name="coop-project-name"[^>]*>', re.IGNORECASE)
_TITLE_RE = re.compile(r'<title>.*?</title>', re.IGNORECASE | re.DOTALL)
_HEAD_OPEN_RE = re.compile(r'(<head\b[^>]*>)', re.IGNORECASE)


def _render_subpath_prefix_js(page_route: str = '/') -> str:
    """Return the sub-path prefix shim bound to an explicit server page route."""
    return _SUBPATH_PREFIX_JS_TEMPLATE.replace('__PAGE_ROUTE__', json.dumps(page_route or '/'))


_SUBPATH_PREFIX_JS = _render_subpath_prefix_js('/')


def build_pwa_manifest(project_id: str = 'synodx') -> dict:
    """Return a W3C Web App Manifest for the SynodX dashboard shell."""
    icon = 'data:image/svg+xml,' + quote(_ICON_SVG, safe='')
    return {
        'id': 'synodx-dashboard',
        'name': f'{project_id} · SynodX',
        'short_name': 'SynodX',
        'start_url': '/',
        'display': 'standalone',
        'background_color': '#0b1020',
        'theme_color': '#0f172a',
        'icons': [{'src': icon, 'sizes': 'any', 'type': 'image/svg+xml'}],
    }


def build_pwa_service_worker_js() -> str:
    """Return a network-only service worker that never caches API, archify, or SSE."""
    return _SERVICE_WORKER_JS


def dashboard_static_dir() -> Path:
    """Return the packaged offline static dashboard directory."""
    from synodx import PACKAGE_ROOT
    return PACKAGE_ROOT / 'dashboard_static'


def _inject_head(html: str, tag: str, meta_re: re.Pattern | None = None) -> str:
    """Insert or replace a head tag without interpreting replacement escapes."""
    if meta_re is not None and meta_re.search(html):
        return meta_re.sub(lambda _m: tag, html, count=1)
    return _HEAD_OPEN_RE.sub(lambda m: m.group(1) + tag, html, count=1)


def render_next_dashboard_html(
    session_token: str | None,
    project_name: str = 'synodx',
    *,
    include_session_token: bool = True,
    static_dir: Path | None = None,
    page_route: str = '/',
) -> str | None:
    """Return the built offline SPA document, or None when no static build exists."""
    try:
        html = ((static_dir or dashboard_static_dir()) / 'index.html').read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return None
    token = escape(session_token, quote=True) if include_session_token and session_token else ''
    title = escape(project_name or 'synodx', quote=True)
    html = _inject_head(html, f'<meta name="coop-session-token" content="{token}">', _TOKEN_META_RE)
    html = _inject_head(html, f'<meta name="coop-project-name" content="{title}">', _PROJECT_META_RE)
    title_tag = f'<title>{title} · SynodX</title>'
    html = _TITLE_RE.sub(lambda _m: title_tag, html, count=1) if _TITLE_RE.search(html) else _inject_head(html, title_tag)
    shim = '<script>' + _render_subpath_prefix_js(page_route=page_route) + '</script>'
    idx = html.find('<script type="module"')
    if idx < 0:
        head_close = re.search(r'</head>', html, re.IGNORECASE)
        idx = head_close.start() if head_close else -1
    return html[:idx] + shim + html[idx:] if idx >= 0 else html + shim


def read_dashboard_static_asset(rel_path: str, *, static_dir: Path | None = None) -> tuple[bytes, str] | None:
    """Read an allowlisted static asset, returning (bytes, mime) or None."""
    decoded = unquote(rel_path)
    if not decoded or '\x00' in decoded or '\\' in decoded or decoded.startswith('/'):
        return None
    segments = decoded.split('/')
    if any(seg in ('', '.', '..') for seg in segments):
        return None
    mime = _STATIC_ASSET_MIMES.get(Path(decoded).suffix.lower())
    if mime is None:
        return None
    try:
        assets_root = ((static_dir or dashboard_static_dir()) / 'assets').resolve(strict=True)
        resolved = (assets_root / decoded).resolve(strict=True)
        resolved.relative_to(assets_root)
        if not resolved.is_file():
            return None
        return resolved.read_bytes(), mime
    except (ValueError, OSError):
        return None
