"""End-to-end HTTP, packaging, security, and Playwright tests for Slice F0 shell."""

from __future__ import annotations

import http.client
import json
import os
import re
import tempfile
import threading
import time
import tomllib
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from synodx.dashboard_server import make_dashboard_server
from synodx.dashboard_ui_assets import (
    dashboard_static_dir,
    read_dashboard_static_asset,
    render_next_dashboard_html,
)
from synodx.onboarded_project_registry import register_onboarded_project

_REQUIRE_PLAYWRIGHT = os.environ.get("COOP_REQUIRE_PLAYWRIGHT") == "1"
_PLAYWRIGHT_IMPORT_ERROR: Exception | None = None
try:
    from playwright.sync_api import sync_playwright
except (ImportError, ModuleNotFoundError) as exc:  # pragma: no cover - optional dependency
    sync_playwright = None
    _PLAYWRIGHT_IMPORT_ERROR = exc

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SESSION_TOKEN = "f0-shell-e2e-token"
_PROJECT_A, _PROJECT_B = "proj-alpha", "proj-beta"
_ASSET_REF_RE = re.compile(r'(?:src|href)="(\./assets/[^"]+)"')
_EXT_URL_RE = re.compile(r"https?://", re.IGNORECASE)
_ENV_KEYS = (
    "SYNODX_NO_BROWSER",
    "SYNODX_WATCHDOG_TELEMETRY_PATH",
    "SYNODX_DASHBOARD_SERVICE_PATH",
    "SYNODX_DASHBOARD_UI",
)


def _opener():
    return build_opener(ProxyHandler({}))


def _header(headers: dict, name: str) -> str:
    folded = name.lower()
    for key, value in headers.items():
        if key.lower() == folded:
            return value
    return ""


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _http_get_raw(port: int, raw_path: str, headers: dict | None = None) -> tuple[int, dict, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", raw_path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        hdrs = {k: v for k, v in resp.getheaders()}
        return resp.status, hdrs, body
    finally:
        conn.close()


def _discover_asset_paths() -> list[str]:
    index_html = (dashboard_static_dir() / "index.html").read_text(encoding="utf-8")
    return _ASSET_REF_RE.findall(index_html)


class _FakeTunnelProcess:
    def __init__(self, args, **_kwargs):
        self.args = list(args)
        self.returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = 0

    def wait(self, timeout=None):
        self.returncode = 0
        return 0


class _SandboxServerMixin:
    def _init_sandbox(self, *, register_two: bool = False) -> None:
        self._saved_env = {k: os.environ.get(k) for k in _ENV_KEYS}
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.sandbox = Path(self._tmp.name)
        os.environ["SYNODX_NO_BROWSER"] = "1"
        os.environ["SYNODX_WATCHDOG_TELEMETRY_PATH"] = str(self.sandbox / "watchdog.json")
        os.environ["SYNODX_DASHBOARD_SERVICE_PATH"] = str(self.sandbox / "service.json")
        os.environ.pop("SYNODX_DASHBOARD_UI", None)
        self.global_path = self.sandbox / "global.json"
        _write_json(self.global_path, {"schema": "user-global-config/1"})
        self.root_a = self.sandbox / _PROJECT_A
        self.cfg_a = self.root_a / "coordination" / "project-config.json"
        _write_json(self.cfg_a, {"schema": "project-coop-config/1", "project_id": _PROJECT_A, "mode": "active"})
        self.registry_path = self.sandbox / "registry.json"
        register_onboarded_project(_PROJECT_A, self.root_a, self.cfg_a, "active", 0, registry_path=self.registry_path)
        if register_two:
            self.root_b = self.sandbox / _PROJECT_B
            self.cfg_b = self.root_b / "coordination" / "project-config.json"
            _write_json(self.cfg_b, {"schema": "project-coop-config/1", "project_id": _PROJECT_B, "mode": "active"})
            register_onboarded_project(_PROJECT_B, self.root_b, self.cfg_b, "active", 0, registry_path=self.registry_path)
        self.server = None
        self.thread = None
        self.token = _SESSION_TOKEN

    def _start_server(self, **kwargs) -> str:
        self._stop_server()
        opts = {
            "global_config_path": self.global_path,
            "project_config_path": self.cfg_a,
            "registry_path": self.registry_path,
            "session_token": _SESSION_TOKEN,
            "device_ledger_path": self.sandbox / "devices.json",
        }
        opts.update(kwargs)
        self.server, self.token = make_dashboard_server(self.root_a, port=0, **opts)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return f"http://127.0.0.1:{self.server.server_port}"

    def _stop_server(self) -> None:
        server, self.server = self.server, None
        if server is None:
            return
        server.shutdown()
        server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)
            self.thread = None

    def _cleanup_sandbox(self) -> None:
        self._stop_server()
        self._tmp.cleanup()
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class FrontendF0HttpAndPackagingTests(unittest.TestCase, _SandboxServerMixin):
    def setUp(self) -> None:
        self._init_sandbox()

    def tearDown(self) -> None:
        self._cleanup_sandbox()

    def test_root_serves_new_spa_and_legacy_routes(self) -> None:
        self._start_server()
        port = self.server.server_port
        status, _hdrs, raw = _http_get_raw(port, "/")
        html = raw.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertIn(f'<meta name="coop-session-token" content="{self.token}">', html)
        self.assertIn('<meta name="coop-project-name"', html)
        self.assertIn("window.__SYNODX_BASE_PATH__", html)
        self.assertIn("./assets/", html)
        for legacy_path in ("/legacy", "/?ui=legacy"):
            l_status, _lh, l_raw = _http_get_raw(port, legacy_path)
            l_html = l_raw.decode("utf-8")
            self.assertEqual(l_status, 200)
            self.assertIn('id="view-swimlane"', l_html)
            self.assertIn('id="project-switcher"', l_html)
        self._start_server(ui_mode="legacy")
        m_status, _mh, m_raw = _http_get_raw(self.server.server_port, "/")
        self.assertEqual(m_status, 200)
        self.assertIn('id="view-swimlane"', m_raw.decode("utf-8"))
        with self.assertRaises(ValueError) as ctx:
            make_dashboard_server(self.root_a, port=0, global_config_path=self.global_path,
                                  project_config_path=self.cfg_a, ui_mode="bogus")
        self.assertEqual(str(ctx.exception), "invalid_ui_mode")

    def test_static_assets_mime_and_immutable_cache_only(self) -> None:
        self._start_server()
        refs = _discover_asset_paths()
        self.assertTrue(any(r.endswith(".js") for r in refs))
        self.assertTrue(any(r.endswith(".css") for r in refs))
        for ref in refs:
            route = "/" + ref.lstrip("./")
            status, hdrs, body = _http_get_raw(self.server.server_port, route)
            self.assertEqual(status, 200, route)
            self.assertGreater(len(body), 0)
            ctype = _header(hdrs, "Content-Type")
            expected = "application/javascript" if route.endswith(".js") else "text/css"
            self.assertIn(expected, ctype)
            self.assertEqual(_header(hdrs, "X-Content-Type-Options"), "nosniff")
            cc = _header(hdrs, "Cache-Control")
            self.assertEqual(cc, "public, max-age=31536000, immutable")
            self.assertNotIn("no-store", cc.lower())

    def test_static_assets_traversal_suffix_and_symlink_blocked(self) -> None:
        static_dir = self.sandbox / "custom-static"
        assets_dir = static_dir / "assets"
        assets_dir.mkdir(parents=True)
        (static_dir / "index.html").write_text("<html><head></head><body>ok</body></html>", encoding="utf-8")
        (assets_dir / "note.txt").write_text("blocked", encoding="utf-8")
        outside = self.sandbox / "secret.js"
        outside.write_text("console.log('secret')", encoding="utf-8")
        symlink_created = False
        try:
            os.symlink(outside, assets_dir / "escape.js")
            symlink_created = True
        except OSError:
            pass
        self._start_server(static_dir=static_dir)
        port = self.server.server_port
        blocked = [
            "/assets/../__init__.py",
            "/assets/%2e%2e/dashboard_server.py",
            "/assets/%00.js",
            "/assets/..%5csecret.js",
            "/assets/note.txt",
        ]
        if symlink_created:
            blocked.append("/assets/escape.js")
        for path in blocked:
            status, _hdrs, _body = _http_get_raw(port, path)
            self.assertEqual(status, 404, f"expected 404 for {path}, got {status}")

    def test_non_loopback_and_active_tunnel_hide_token_and_cookie(self) -> None:
        self._start_server()
        port = self.server.server_port
        remote = {"X-Forwarded-For": "203.0.113.10", "Host": "remote.example.com"}
        for path in ("/", "/legacy"):
            status, hdrs, raw = _http_get_raw(port, path, headers=remote)
            html = raw.decode("utf-8")
            self.assertEqual(status, 200, path)
            self.assertIn('<meta name="coop-session-token" content="">', html)
            self.assertNotIn(self.token, html)
            self.assertNotIn("synodx_loopback_session", _header(hdrs, "Set-Cookie"))
        self.server.coop_state["tunnel_spawner"] = lambda _provider, _argv, _port: (
            _FakeTunnelProcess([]), "https://coop.example.com/coop"
        )
        self.server.coop_state["tunnel_which"] = lambda name: f"/usr/bin/{name}"
        self.server.coop_state.pop("tunnel_manager", None)
        start_req = Request(
            f"http://127.0.0.1:{port}/api/v1/tunnel/start",
            data=json.dumps({
                "provider": "custom_ssh",
                "public_base_url": "https://coop.example.com/coop",
                "ssh_target": "user@coop.example.com",
                "remote_port": 9000,
                "remote_bind_host": "127.0.0.1",
            }).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Synodx-Session-Token": self.token},
            method="POST",
        )
        with _opener().open(start_req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
        for path in ("/", "/legacy"):
            status, hdrs, raw = _http_get_raw(port, path)
            html = raw.decode("utf-8")
            self.assertEqual(status, 200, path)
            self.assertIn('<meta name="coop-session-token" content="">', html)
            self.assertNotIn(self.token, html)
            self.assertNotIn("synodx_loopback_session", _header(hdrs, "Set-Cookie"))

    def test_missing_static_dir_falls_back_to_legacy(self) -> None:
        self._start_server(static_dir=self.sandbox / "does-not-exist")
        status, _hdrs, raw = _http_get_raw(self.server.server_port, "/")
        self.assertEqual(status, 200)
        self.assertIn('id="view-swimlane"', raw.decode("utf-8"))

    def test_packaging_and_offline_asset_completeness(self) -> None:
        static_dir = dashboard_static_dir()
        index_html = (static_dir / "index.html").read_text(encoding="utf-8")
        refs = _discover_asset_paths()
        self.assertGreaterEqual(len(refs), 2)
        for ref in refs:
            asset_file = static_dir / ref.lstrip("./")
            self.assertTrue(asset_file.is_file(), f"missing asset: {asset_file}")
        self.assertIsNone(_EXT_URL_RE.search(index_html), "external URL in index.html")
        for css_file in (static_dir / "assets").glob("*.css"):
            css = css_file.read_text(encoding="utf-8")
            self.assertIsNone(_EXT_URL_RE.search(css), f"external URL in {css_file.name}")
        pyproject = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["project"]["dependencies"], [])
        pkg_data = pyproject["tool"]["setuptools"]["package-data"]["synodx"]
        self.assertIn("dashboard_static/index.html", pkg_data)
        self.assertIn("dashboard_static/assets/*", pkg_data)


def _start_sse_stub_server() -> tuple[ThreadingHTTPServer, threading.Thread, dict]:
    state = {
        "snapshot_calls": 0,
        "event_conns": 0,
        "cursors": [],
        "conn1_ready_to_close": threading.Event(),
        "conn2_release": threading.Event(),
        "conn1_sent_telemetry": threading.Event(),
        "lock": threading.Lock(),
    }

    class _StubHandler(BaseHTTPRequestHandler):
        def _send_bytes(self, status: int, data: bytes, ctype: str, extra: tuple = ()) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in extra:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _send_sse(self, chunk: str) -> None:
            self.wfile.write(chunk.encode("utf-8"))
            self.wfile.flush()

        def _handle_events(self, query: dict) -> None:
            with state["lock"]:
                state["event_conns"] += 1
                conn_no = state["event_conns"]
                state["cursors"].append((conn_no, query.get("cursor", [""])[0]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                if conn_no == 1:
                    self._send_sse(": connected\n\n")
                    dup = (
                        "event: delta\nid: ep1:1\n"
                        'data: {"cursor_id":"ep1:1","event_type":"config_updated"}\n\n'
                    )
                    self._send_sse(dup)
                    self._send_sse(dup)
                    self._send_sse(
                        'event: delta\ndata: {"event_type":"telemetry_updated",'
                        '"project_id":"demo","revision":"rev-1"}\n\n'
                    )
                    self._send_sse(
                        'event: delta\ndata: {"event_type":"telemetry_updated",'
                        '"project_id":"demo","revision":"rev-2"}\n\n'
                    )
                    state["conn1_sent_telemetry"].set()
                    state["conn1_ready_to_close"].wait(timeout=5)
                elif conn_no == 2:
                    self._send_sse(
                        'event: resync_required\ndata: {"reason":"cursor_expired"}\n\n'
                    )
                    state["conn2_release"].wait(timeout=5)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def do_GET(self) -> None:
            parts = urlsplit(self.path)
            query = parse_qs(parts.query)
            if parts.path == "/":
                html = render_next_dashboard_html("stub-token", "demo", include_session_token=True, page_route="/")
                self._send_bytes(200, html.encode("utf-8"), "text/html; charset=utf-8")
            elif parts.path.startswith("/assets/"):
                asset = read_dashboard_static_asset(parts.path[len("/assets/"):])
                if asset is None:
                    self._send_bytes(404, b"not found", "text/plain")
                    return
                self._send_bytes(200, asset[0], asset[1])
            elif parts.path == "/api/v1/projects":
                data = json.dumps({"projects": [{"project_id": "demo"}]}).encode("utf-8")
                self._send_bytes(200, data, "application/json; charset=utf-8")
            elif parts.path == "/api/v1/snapshot":
                with state["lock"]:
                    state["snapshot_calls"] += 1
                    rev = state["snapshot_calls"]
                snap = {"project_id": "demo", "revision": f"s-{rev}", "config_view": {"effective": {"mode": "active"}}}
                self._send_bytes(200, json.dumps(snap).encode("utf-8"), "application/json; charset=utf-8")
            elif parts.path == "/api/v1/events":
                self._handle_events(query)
            else:
                self._send_bytes(404, b"{}", "application/json")

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, state


def _start_sse_caught_up_stub_server() -> tuple[ThreadingHTTPServer, threading.Thread, dict]:
    """Stub: conn 1 emits ep1:1 then drops; conn 2 (cursor=ep1:1) emits only caught_up."""
    state = {
        "snapshot_calls": 0,
        "event_conns": 0,
        "cursors": [],
        "conn1_close": threading.Event(),
        "conn2_sent_caught_up": threading.Event(),
        "conn2_release": threading.Event(),
        "lock": threading.Lock(),
    }

    class _CaughtUpHandler(BaseHTTPRequestHandler):
        def _send_bytes(self, status: int, data: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _handle_events(self, query: dict) -> None:
            with state["lock"]:
                state["event_conns"] += 1
                conn_no = state["event_conns"]
                state["cursors"].append((conn_no, query.get("cursor", [""])[0]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                if conn_no == 1:
                    self.wfile.write(
                        b"event: delta\nid: ep1:1\n"
                        b'data: {"cursor_id":"ep1:1","event_type":"config_updated"}\n\n'
                    )
                    self.wfile.flush()
                    state["conn1_close"].wait(timeout=5)
                elif conn_no == 2:
                    self.wfile.write(
                        b"event: caught_up\nid: ep1:1\n"
                        b'data: {"cursor_id":"ep1:1"}\n\n'
                    )
                    self.wfile.flush()
                    state["conn2_sent_caught_up"].set()
                    state["conn2_release"].wait(timeout=5)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def do_GET(self) -> None:
            parts = urlsplit(self.path)
            query = parse_qs(parts.query)
            if parts.path == "/":
                html = render_next_dashboard_html("stub-token", "demo", include_session_token=True, page_route="/")
                self._send_bytes(200, html.encode("utf-8"), "text/html; charset=utf-8")
            elif parts.path.startswith("/assets/"):
                asset = read_dashboard_static_asset(parts.path[len("/assets/"):])
                if asset is None:
                    self._send_bytes(404, b"not found", "text/plain")
                    return
                self._send_bytes(200, asset[0], asset[1])
            elif parts.path == "/api/v1/projects":
                data = json.dumps({"projects": [{"project_id": "demo"}]}).encode("utf-8")
                self._send_bytes(200, data, "application/json; charset=utf-8")
            elif parts.path == "/api/v1/snapshot":
                with state["lock"]:
                    state["snapshot_calls"] += 1
                    rev = state["snapshot_calls"]
                snap = {"project_id": "demo", "revision": f"s-{rev}", "config_view": {"effective": {"mode": "active"}}}
                self._send_bytes(200, json.dumps(snap).encode("utf-8"), "application/json; charset=utf-8")
            elif parts.path == "/api/v1/events":
                self._handle_events(query)
            else:
                self._send_bytes(404, b"{}", "application/json")

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _CaughtUpHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, state


class FrontendF0PlaywrightE2ETests(unittest.TestCase, _SandboxServerMixin):
    @classmethod
    def setUpClass(cls) -> None:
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

    @classmethod
    def tearDownClass(cls) -> None:
        browser = getattr(cls, "browser", None)
        if browser is not None:
            browser.close()
        playwright = getattr(cls, "_playwright", None)
        if playwright is not None:
            playwright.stop()

    def setUp(self) -> None:
        self._init_sandbox(register_two=True)
        self.base = self._start_server(enable_device_pairing=True, secure_transport=False)

    def tearDown(self) -> None:
        self._cleanup_sandbox()

    def _new_page(self, width: int = 1280, height: int = 900):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        self.addCleanup(ctx.close)
        return ctx, page

    def _assert_header_geometry(self, page) -> None:
        header = page.locator("header")
        h_box = header.bounding_box()
        self.assertIsNotNone(h_box)
        self.assertLessEqual(h_box["height"], 56)
        controls = header.locator("button, a")
        for idx in range(controls.count()):
            el = controls.nth(idx)
            if not el.is_visible():
                continue
            box = el.bounding_box()
            self.assertIsNotNone(box)
            self.assertLessEqual(box["height"], 42, f"control {idx} wrapped: {box}")
            self.assertGreaterEqual(box["x"], h_box["x"] - 1, f"control {idx} left overflow")
            self.assertLessEqual(box["x"] + box["width"], h_box["x"] + h_box["width"] + 1,
                                 f"control {idx} right overflow")

    def test_desktop_shell_header_nav_alerts_theme_cmdk_and_zero_cdn(self) -> None:
        _ctx, page = self._new_page(1280, 900)
        console_errors, page_errors, ext_requests = [], [], []
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: page_errors.append(str(e)))
        page.on("request", lambda r: ext_requests.append(r.url)
                if r.url.startswith(("http://", "https://")) and not r.url.startswith(self.base) else None)
        page.goto(self.base + "/", wait_until="domcontentloaded")
        page.wait_for_selector('[data-testid="f0-sidebar-desktop"]')
        page.wait_for_selector(f'#f0-project-switcher option[value="{_PROJECT_B}"]', state="attached")
        self.assertEqual(ext_requests, [], f"external requests detected: {ext_requests}")
        self.assertEqual(console_errors, [], f"console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"page errors: {page_errors}")
        self._assert_header_geometry(page)
        page.select_option("#f0-project-switcher", _PROJECT_B)
        page.wait_for_function(f"window.location.search.includes('project={_PROJECT_B}')")
        sidebar = page.locator('[data-testid="f0-sidebar-desktop"]')
        coords = []
        for nav_id in ("f0-nav-workbench", "f0-nav-flow", "f0-nav-tasks", "f0-nav-settings"):
            page.click(f'[data-testid="{nav_id}"]')
            self.assertTrue(sidebar.is_visible())
            box = sidebar.bounding_box()
            coords.append((round(box["x"], 1), round(box["y"], 1)))
        self.assertEqual(len(set(coords)), 1, f"sidebar shifted across views: {coords}")
        expanded_w = sidebar.bounding_box()["width"]
        page.click('[data-testid="f0-sidebar-collapse"]')
        page.wait_for_timeout(120)
        collapsed_w = sidebar.bounding_box()["width"]
        self.assertLess(collapsed_w, expanded_w)
        page.click('[data-testid="f0-sidebar-collapse"]')
        page.wait_for_timeout(120)
        self.assertGreater(sidebar.bounding_box()["width"], collapsed_w)
        page.click('[data-testid="f0-safety-popover-trigger"]')
        self.assertTrue(page.locator('[data-testid="f0-safety-popover-content"]').is_visible())
        page.keyboard.press("Escape")
        fixed_banner = page.evaluate("""() => {
            return Array.from(document.querySelectorAll('div,aside,section')).some(el => {
                const cs = getComputedStyle(el);
                if (cs.position !== 'fixed') return false;
                const r = el.getBoundingClientRect();
                return r.bottom > window.innerHeight - 10 && r.right > window.innerWidth - 10
                    && r.width > 120 && r.height > 40 && el.textContent.trim().length > 0;
            });
        }""")
        self.assertFalse(fixed_banner, "unexpected fixed bottom-right blocking banner")
        before_theme = page.evaluate("document.documentElement.dataset.theme || 'light'")
        page.click('[data-testid="f0-theme-toggle"]')
        after_theme = page.evaluate("document.documentElement.dataset.theme")
        self.assertNotEqual(before_theme, after_theme)
        page.keyboard.press("Control+k")
        palette = page.locator('[data-testid="f0-command-palette"]')
        palette.wait_for(state="visible")
        palette.locator("input").fill("工作台")
        palette.locator("input").press("Enter")
        self.assertEqual(page.get_attribute('[data-testid="f0-nav-workbench"]', "aria-current"), "page")
        legacy_href = page.get_attribute('[data-testid="f0-legacy-link"]', "href")
        self.assertIn(f"?project={_PROJECT_B}", legacy_href)
        page.click('[data-testid="f0-legacy-link"]')
        page.wait_for_selector("#view-swimlane")
        self.assertIn("/legacy", page.url)

    def test_mobile_drawer_390x844(self) -> None:
        _ctx, page = self._new_page(390, 844)
        page.goto(self.base + "/", wait_until="domcontentloaded")
        page.wait_for_selector('[data-testid="f0-mobile-nav-trigger"]')
        page.click('[data-testid="f0-mobile-nav-trigger"]')
        drawer = page.locator('[data-testid="f0-sidebar-mobile-drawer"]')
        drawer.wait_for(state="visible")
        drawer.locator('[data-testid="f0-nav-tasks"]').click()
        drawer.wait_for(state="hidden")
        self.assertEqual(page.get_attribute('[data-testid="f0-nav-tasks"]', "aria-current"), "page")

    def test_sse_eventsource_dedup_cursorless_telemetry_stale_and_resync(self) -> None:
        stub, thread, st = _start_sse_stub_server()
        self.addCleanup(lambda: (st["conn1_ready_to_close"].set(), st["conn2_release"].set(),
                                 stub.shutdown(), stub.server_close(), thread.join(timeout=5)))
        _ctx, page = self._new_page(1280, 900)
        page.goto(f"http://127.0.0.1:{stub.server_port}/", wait_until="domcontentloaded")
        self.assertTrue(st["conn1_sent_telemetry"].wait(timeout=5))
        page.wait_for_function(
            "window.__coopSseState && window.__coopSseState.telemetryCount === 2 "
            "&& window.__coopSseState.deltaCount === 1",
            timeout=5000,
        )
        sse_mid = page.evaluate("window.__coopSseState")
        self.assertEqual(sse_mid["deltaCount"], 1)
        self.assertEqual(sse_mid["telemetryCount"], 2)
        self.assertEqual(sse_mid["lastCursor"], "ep1:1")
        page.wait_for_timeout(150)
        with st["lock"]:
            snaps_before_resync = st["snapshot_calls"]
        self.assertGreaterEqual(snaps_before_resync, 3)
        st["conn1_ready_to_close"].set()
        page.wait_for_function(
            "document.querySelector('[data-testid=\"f0-sse-status\"]')"
            "?.textContent?.includes('已断开（数据可能陈旧）')",
            timeout=5000,
        )
        page.wait_for_function(
            "window.__coopSseState && window.__coopSseState.resyncCount >= 1",
            timeout=5000,
        )
        sse_after = page.evaluate("window.__coopSseState")
        self.assertEqual(sse_after["lastCursor"], "")
        self.assertIn((2, "ep1:1"), st["cursors"])
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with st["lock"]:
                if st["snapshot_calls"] > snaps_before_resync:
                    break
            page.wait_for_timeout(50)
        with st["lock"]:
            self.assertGreater(st["snapshot_calls"], snaps_before_resync)
        st["conn2_release"].set()

    def test_sse_reconnect_caught_up_recovers_missed_cursorless_telemetry(self) -> None:
        stub, thread, st = _start_sse_caught_up_stub_server()
        self.addCleanup(lambda: (st["conn1_close"].set(), st["conn2_release"].set(),
                                 stub.shutdown(), stub.server_close(), thread.join(timeout=5)))
        _ctx, page = self._new_page(1280, 900)
        page.goto(f"http://127.0.0.1:{stub.server_port}/", wait_until="domcontentloaded")
        page.wait_for_function(
            "window.__coopSseState && window.__coopSseState.lastCursor === 'ep1:1' "
            "&& window.__coopSseState.deltaCount === 1",
            timeout=5000,
        )
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with st["lock"]:
                if st["snapshot_calls"] >= 1:
                    break
            page.wait_for_timeout(50)
        page.wait_for_timeout(100)
        st["conn1_close"].set()
        page.wait_for_function(
            "document.querySelector('[data-testid=\"f0-sse-status\"]')"
            "?.textContent?.includes('已断开（数据可能陈旧）')",
            timeout=5000,
        )
        with st["lock"]:
            snaps_before_reconnect = st["snapshot_calls"]
        self.assertEqual(page.evaluate("window.__coopSseState.reconnectRefreshCount"), 0)
        self.assertTrue(st["conn2_sent_caught_up"].wait(timeout=5))
        page.wait_for_function(
            "window.__coopSseState && window.__coopSseState.reconnectRefreshCount >= 1 "
            "&& window.__coopSseState.lastCursor === 'ep1:1' "
            "&& window.__coopSseState.resyncCount === 0 "
            "&& document.querySelector('[data-testid=\"f0-sse-status\"]')"
            "?.textContent?.includes('实时同步')",
            timeout=5000,
        )
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with st["lock"]:
                if st["snapshot_calls"] > snaps_before_reconnect:
                    break
            page.wait_for_timeout(50)
        with st["lock"]:
            self.assertGreater(st["snapshot_calls"], snaps_before_reconnect)
        self.assertIn((2, "ep1:1"), st["cursors"])
        st["conn2_release"].set()

    def _run_proxy_case(self, page, url_path: str, prefix: str, expect_base: str, is_legacy: bool) -> None:
        seen_paths: list[str] = []
        proxy_origin = "http://proxy.test"

        def _handler(route):
            parsed = urlsplit(route.request.url)
            rel = parsed.path
            seen_paths.append(rel)
            if prefix and rel.startswith(prefix):
                rel = rel[len(prefix):] or "/"
            if rel.startswith("/api/v1/events"):
                # The real SSE stream is infinite (heartbeats reset the socket timeout);
                # fulfill one bounded frame so proxy prefixing on SSE is still exercised.
                route.fulfill(
                    status=200,
                    headers={"Content-Type": "text/event-stream; charset=utf-8"},
                    body='event: caught_up\ndata: {"cursor_id":"ep1:1"}\n\n',
                )
                return
            target = f"{self.base}{rel}" + (f"?{parsed.query}" if parsed.query else "")
            req = Request(target, headers={k: v for k, v in route.request.headers.items()
                                           if k.lower() not in ("host", "connection")})
            try:
                with _opener().open(req, timeout=5) as resp:
                    hdrs = {k: v for k, v in resp.headers.items()
                            if k.lower() not in ("content-length", "transfer-encoding", "connection")}
                    route.fulfill(status=resp.status, headers=hdrs, body=resp.read())
            except HTTPError as err:
                route.fulfill(status=err.code, body=err.read())

        page.route(f"{proxy_origin}/**", _handler)
        try:
            page.goto(f"{proxy_origin}{url_path}", wait_until="domcontentloaded")
            page.wait_for_function("typeof window.__SYNODX_BASE_PATH__ === 'string'", timeout=5000)
            actual = page.evaluate("window.__SYNODX_BASE_PATH__")
            self.assertEqual(actual, expect_base, f"url={url_path}")
            if not is_legacy:
                page.wait_for_selector('[data-testid="f0-legacy-link"]', timeout=5000)
                if expect_base:
                    self.assertTrue(any(p.startswith(expect_base + "/assets/") for p in seen_paths),
                                    f"assets missing prefix {expect_base}: {seen_paths}")
                    self.assertTrue(any(p.startswith(expect_base + "/api/") for p in seen_paths),
                                    f"api missing prefix {expect_base}: {seen_paths}")
                sse_path = (expect_base or "") + "/api/v1/events"
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline and not any(
                    p.startswith(sse_path) for p in seen_paths
                ):
                    page.wait_for_timeout(50)
                self.assertTrue(any(p.startswith(sse_path) for p in seen_paths),
                                f"SSE missing prefix {expect_base}: {seen_paths}")
                page.select_option("#f0-project-switcher", _PROJECT_A)
                href = page.get_attribute('[data-testid="f0-legacy-link"]', "href")
                self.assertEqual(href, f"{expect_base}/legacy?project={_PROJECT_A}")
        finally:
            page.unroute(f"{proxy_origin}/**")

    def test_proxy_subpath_and_legacy_matrix(self) -> None:
        cases = [
            ("/legacy", "", "", True),
            (f"/legacy?project={_PROJECT_A}", "", "", True),
            ("/coop/", "/coop", "/coop", False),
            ("/coop/legacy", "/coop", "/coop", True),
            ("/legacy/", "/legacy", "/legacy", False),
            ("/coop/legacy/", "/coop/legacy", "/coop/legacy", False),
        ]
        _ctx, page = self._new_page(1280, 900)
        for url_path, prefix, expect_base, is_legacy in cases:
            with self.subTest(url=url_path):
                self._run_proxy_case(page, url_path, prefix, expect_base, is_legacy)

    def test_qr_pairing_compatibility(self) -> None:
        req = Request(
            f"{self.base}/api/v1/pair/challenge",
            data=json.dumps({"role": "viewer", "ttl_sec": 60}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Synodx-Session-Token": self.token},
            method="POST",
        )
        with _opener().open(req, timeout=5) as resp:
            challenge = json.loads(resp.read().decode("utf-8"))
        cid = challenge["challenge_id"]
        code = challenge["one_time_code"]
        ctx, page = self._new_page(1280, 900)
        page.goto(f"{self.base}/?pair_cid={cid}&pair_code={code}", wait_until="domcontentloaded")
        page.wait_for_function(
            "!window.location.search.includes('pair_cid') && !window.location.search.includes('pair_code')",
            timeout=5000,
        )
        cookies = {c["name"]: c["value"] for c in ctx.cookies()}
        self.assertIn("synodx_device_token", cookies)
        device_token = cookies["synodx_device_token"]
        inbox_req = Request(
            f"{self.base}/api/v1/inbox",
            headers={"Cookie": f"synodx_device_token={device_token}"},
        )
        with _opener().open(inbox_req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)


if __name__ == "__main__":
    unittest.main()
