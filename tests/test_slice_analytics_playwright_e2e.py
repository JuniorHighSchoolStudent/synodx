"""Real headless Chromium Playwright E2E acceptance for WP-A3 analytics UI."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from synodx.dashboard_server import make_dashboard_server
from synodx.dispatch_analytics import record_dispatch_telemetry
from synodx.onboarded_project_registry import register_onboarded_project

_REQUIRE_PLAYWRIGHT = os.environ.get("COOP_REQUIRE_PLAYWRIGHT") == "1"
_PLAYWRIGHT_IMPORT_ERROR: Exception | None = None
try:
    from playwright.sync_api import sync_playwright
except (ImportError, ModuleNotFoundError) as exc:  # pragma: no cover - optional test dependency
    sync_playwright = None
    _PLAYWRIGHT_IMPORT_ERROR = exc

_SESSION_TOKEN = "slice-analytics-e2e-session-token"
_PROJECT_A, _PROJECT_B = "project-a", "project-b"
_POOL = "secret-pool-alpha"
_MODEL = "secret-model-xyz"
_COST_USD = 12.345678
_TOKEN_SUMMARY_TEXT = "18500 / 12350 / 6150"
_ANALYTICS_PATH = "/api/v1/control-center/analytics"
_COST_PATH = "/api/v1/control-center/cost-report"
_PLUGINS_PATH = "/api/v1/plugins"
_TARGET_PATHS = (_ANALYTICS_PATH, _COST_PATH, _PLUGINS_PATH)
_VIEWER_SENTINELS = (
    _POOL, _MODEL, "project-root-sentinel", "12.345678", "12.3457",
    "18500", "12350", "6150",
)
_UNKNOWN_BUDGET_SUMMARY = {
    "resumable_items": [],
    "runtime_health": {
        "metrics_status": "unknown_budget_exceeded",
        "resumable_count": None, "reclaimable_count": None,
        "reclaimable_bytes": None, "bloat_warning": None,
        "fast_mode": True, "deep_scan_skipped": True,
    },
}


def _opener():
    return build_opener(ProxyHandler({}))


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_prior_files(root_a: Path, root_b: Path) -> None:
    _write_json(root_a / "public-prior.json", {
        "schema": "public-benchmark-pricing-prior/1",
        "prior_version": "e2e-v1",
        "published_at": "2026-12-18T00:00:00Z",
        "source_url": "https://example.com/prior",
        "entries": {
            _POOL + ":" + _MODEL: {
                "prior_tier": "tier_e3", "credit_multiplier": 0.0, "free_tier": True,
            },
            "other-pool:*": {
                "prior_tier": "tier_e2", "credit_multiplier": 1.0, "free_tier": False,
            },
        },
    })
    (root_b / "corrupt-prior.json").write_text("{not-json", encoding="utf-8")


def _seed_project_files(root: Path) -> None:
    (root / ".trellis" / "spec").mkdir(parents=True, exist_ok=True)
    (root / ".trellis" / "spec" / "guide.md").write_text("# spec\n", encoding="utf-8")
    (root / ".trellis" / "tasks" / "task-1").mkdir(parents=True, exist_ok=True)
    (root / ".trellis" / "tasks" / "task-1" / "prd.md").write_text("# prd\n", encoding="utf-8")


def _seed_telemetry(root: Path, project_id: str) -> None:
    now = int(time.time())
    common = {"pool": _POOL, "model": _MODEL, "project_id": project_id, "now_ts": now}
    record_dispatch_telemetry(
        root, role="executor", ok=True, duration_ms=120, complexity="E3",
        credit_multiplier=0.0, dispatch_id="cli-1", slice_id="slice-alpha",
        source_kind="cli_dispatch", audit_verdict="PASS",
        token_usage={"usage_source": "runtime_reported", "input_tokens": 10000,
                     "output_tokens": 5000, "total_tokens": 15000},
        cost_estimate={"usage_source": "runtime_reported",
                       "cost_source": "pricing_table", "cost_usd": 0.0},
        **common,
    )
    record_dispatch_telemetry(
        root, role="REVIEW-1", ok=False, timed_out=True,
        error_code="executor_timeout", duration_ms=420, complexity="E3",
        credit_multiplier=1.0, dispatch_id="cli-2", slice_id="slice-alpha",
        source_kind="cli_dispatch", audit_verdict="CHANGES_REQUESTED",
        token_usage={"usage_source": "runtime_reported", "input_tokens": 2000,
                     "output_tokens": 1000, "total_tokens": 3000},
        cost_estimate={"usage_source": "runtime_reported",
                       "cost_source": "pricing_table", "cost_usd": _COST_USD},
        **dict(common, now_ts=now + 1),
    )
    record_dispatch_telemetry(
        root, role="mobile_turn", ok=True, duration_ms=80, complexity="E2",
        credit_multiplier=0.0, dispatch_id="mobile-1", source_kind="mobile_turn",
        turn_id="turn-1", slice_id="slice-beta", audit_verdict="SUPPORT",
        token_usage={"usage_source": "runtime_reported", "input_tokens": 300,
                     "output_tokens": 100, "total_tokens": 400},
        cost_estimate={"usage_source": "runtime_reported",
                       "cost_source": "pricing_table", "cost_usd": 0.0},
        **dict(common, now_ts=now + 2),
    )
    record_dispatch_telemetry(
        root, role="mobile_turn", ok=True, duration_ms=95, complexity="E2",
        credit_multiplier=0.0, dispatch_id="mobile-2", source_kind="mobile_turn",
        turn_id="turn-2", slice_id="slice-beta", audit_verdict="SUPPORT",
        token_usage={"usage_source": "runtime_reported", "input_tokens": 50,
                     "output_tokens": 50, "total_tokens": 100},
        cost_estimate={"usage_source": "runtime_reported",
                       "cost_source": "pricing_table", "cost_usd": 0.0},
        **dict(common, now_ts=now + 3),
    )


class SliceAnalyticsPlaywrightE2ETests(unittest.TestCase):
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
        # Windows server worker threads may briefly hold files after server_close.
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.sandbox = Path(self._tmp.name)
        self.root_a = self.sandbox / "project-root-sentinel-a"
        self.root_b = self.sandbox / "project-root-sentinel-b"
        for root in (self.root_a, self.root_b):
            (root / "coordination").mkdir(parents=True)
            _seed_project_files(root)
        self.global_path = self.sandbox / "global-config.json"
        self.cfg_a = self.root_a / "coordination" / "project-config.json"
        self.cfg_b = self.root_b / "coordination" / "project-config.json"
        _write_json(self.global_path, {
            "schema": "user-global-config/1",
            "allowed_import_roots": [str(self.sandbox)],
            "allowed_remote_hosts": ["github.com"],
        })
        base_cfg = {
            "schema": "project-coop-config/1", "mode": "active", "ui_mode": "expert",
            "enabled_plugins": ["project_spec.trellis"],
            "plugin_configs": {"project_spec.trellis": {"note": "OWNER_ONLY_PLUGIN_CONFIG"}},
            "scheduler_routing": {
                "default_route": "direct_turn", "default_preferred_pool": _POOL,
                "allow_auto_failover": True, "max_concurrent_projects": 2,
            },
            "pool_gates": {_POOL: True},
            "pool_usage_weights": {_POOL: 1.0},
            "pool_preferred_models": {_POOL: [_MODEL]},
            "cost_balance_mode": "free_first_weighted",
            "model_credit_multipliers": {_MODEL: 1.0},
        }
        _write_json(self.cfg_a, dict(
            base_cfg, project_id=_PROJECT_A, public_prior_path="public-prior.json"))
        _write_json(self.cfg_b, dict(
            base_cfg, project_id=_PROJECT_B, public_prior_path="corrupt-prior.json"))
        _write_prior_files(self.root_a, self.root_b)
        _seed_telemetry(self.root_a, _PROJECT_A)
        _seed_telemetry(self.root_b, _PROJECT_B)
        self.registry = self.sandbox / "registry.json"
        self.device_ledger = self.sandbox / "device-ledger.json"
        register_onboarded_project(
            _PROJECT_A, self.root_a, self.cfg_a, "active", 0, registry_path=self.registry)
        register_onboarded_project(
            _PROJECT_B, self.root_b, self.cfg_b, "active", 0, registry_path=self.registry)
        self.server, _token = make_dashboard_server(
            self.root_a, port=0, global_config_path=self.global_path,
            project_config_path=self.cfg_a, session_token=_SESSION_TOKEN,
            registry_path=self.registry, device_ledger_path=self.device_ledger,
            enable_device_pairing=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"
        self._contexts = []

    def tearDown(self) -> None:
        for context in self._contexts:
            try:
                context.close()
            except Exception:
                pass
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def _new_context(self, **kwargs):
        context = self.browser.new_context(**kwargs)
        self._contexts.append(context)
        return context

    def _http(self, path: str, body: dict | None = None, *,
              token: str | None = _SESSION_TOKEN) -> tuple[int, dict]:
        headers = {}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        if token is not None:
            headers["X-Synodx-Session-Token"] = token
        request = Request(self.base_url + path, data=data, headers=headers)
        try:
            with _opener().open(request, timeout=20) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def _pair_device(self, role: str) -> str:
        status, challenge = self._http(
            "/api/v1/pair/challenge", {"role": role, "ttl_sec": 60})
        self.assertEqual(status, 200, challenge)
        status, paired = self._http("/api/v1/pair/complete", {
            "challenge_id": challenge["challenge_id"],
            "one_time_code": challenge["one_time_code"],
            "device_label": role + "-analytics-e2e",
        }, token=None)
        self.assertEqual(status, 200, paired)
        return paired["device_token"]

    def _watch_page(self, page) -> dict:
        events = {
            "console_errors": [], "page_errors": [], "bad_responses": [],
            "requests": [], "responses": [], "target_responses": [],
        }

        def on_response(response):
            path = urlsplit(response.url).path
            events["responses"].append(
                {"path": path, "url": response.url, "status": response.status})
            if response.status >= 400:
                events["bad_responses"].append((response.status, response.url))
            if path in _TARGET_PATHS:
                events["target_responses"].append((path, response))

        def on_request(request):
            events["requests"].append({
                "url": request.url, "method": request.method,
                "headers": {key.lower(): value for key, value in request.headers.items()},
            })

        page.on("console", lambda msg: events["console_errors"].append(msg.text)
                if msg.type == "error" else None)
        page.on("pageerror", lambda error: events["page_errors"].append(str(error)))
        page.on("response", on_response)
        page.on("request", on_request)
        return events

    def _goto_dashboard(self, page, project_id: str = _PROJECT_A, *,
                        wait_synced: bool = True) -> None:
        page.goto(f"{self.base_url}/legacy?project={project_id}", wait_until="domcontentloaded")
        if wait_synced:
            page.wait_for_function(
                "document.getElementById('connection') && "
                "document.getElementById('connection').textContent.indexOf('已同步') >= 0",
                timeout=20000)
        else:
            page.wait_for_function(
                "window.__coopSchedulerAppUI && window.__coopPluginsImportUI "
                "&& window.__coopCore && window.__coopCore.authHeaders",
                timeout=20000)

    def _open_watched(self, context, project_id: str = _PROJECT_A):
        page = context.new_page()
        events = self._watch_page(page)
        self._goto_dashboard(page, project_id)
        return page, events

    def _click_group(self, page, group: str) -> None:
        page.click('[data-tab="view-config"]')
        page.wait_for_selector("#view-config:not(.hidden)")
        if group != "scheduler":
            page.click(f'[data-settings-target="{group}"]')
        page.wait_for_selector(
            f'.settings-pane[data-settings-group="{group}"].is-active', timeout=20000)

    def _wait_text(self, page, selector: str, text: str, timeout: int = 20000) -> None:
        page.wait_for_function(
            "([sel, wanted]) => { const el = document.querySelector(sel); "
            "return !!(el && el.textContent.indexOf(wanted) >= 0); }",
            arg=[selector, text], timeout=timeout)

    def _wait_for_filter_requests(self, page, events: dict, expected: dict) -> None:
        deadline = time.time() + 20
        while time.time() < deadline:
            ok = True
            for path in (_ANALYTICS_PATH, _COST_PATH):
                request_match = any(
                    urlsplit(row["url"]).path == path
                    and all(parse_qs(urlsplit(row["url"]).query).get(k, [None])[0] == v
                            for k, v in expected.items())
                    for row in events["requests"])
                response_match = any(
                    row["path"] == path and row["status"] == 200
                    and all(parse_qs(urlsplit(row["url"]).query).get(k, [None])[0] == v
                            for k, v in expected.items())
                    for row in events["responses"])
                if not (request_match and response_match):
                    ok = False
                    break
            if ok:
                return
            page.wait_for_timeout(50)
        self.fail(f"timeout waiting for both analytics and cost-report: {expected}")

    def _assert_clean(self, events: dict) -> None:
        self.assertEqual(events["console_errors"], [])
        self.assertEqual(events["page_errors"], [])
        self.assertEqual(events["bad_responses"], [])

    def _target_response_bodies(self, page, events: dict,
                                timeout: float = 20.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            latest = {}
            for path, response in events["target_responses"]:
                if response.status < 400:
                    latest[path] = response
            if all(path in latest for path in _TARGET_PATHS):
                return {
                    path: json.loads(response.body().decode("utf-8"))
                    for path, response in latest.items()
                }
            page.wait_for_timeout(50)
        self.fail("timeout waiting for analytics/cost-report/plugins responses")

    def _card_backgrounds(self, page) -> dict:
        return page.evaluate(
            """() => {
              const tokens = {};
              for (const name of ['--surface', '--surface-subtle']) {
                const probe = document.createElement('span');
                probe.style.backgroundColor = 'var(' + name + ')';
                probe.style.position = 'absolute';
                probe.style.visibility = 'hidden';
                document.body.appendChild(probe);
                tokens[name] = getComputedStyle(probe).backgroundColor;
                probe.remove();
              }
              const cards = {};
              for (const id of ['cfg-analytics', 'gc-and-cost-card']) {
                const el = document.getElementById(id);
                cards[id] = el ? getComputedStyle(el).backgroundColor : '';
              }
              return {cards, tokens};
            }""")

    def test_owner_group5_analytics_filters_tabs_and_dom(self) -> None:
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page, events = self._open_watched(context)
        self._click_group(page, "diagnostics")
        self._wait_text(page, "#cc-analytics-summary", "总派发")
        self._wait_text(page, "#cc-analytics-summary", "4 次")
        text = page.inner_text("#cc-analytics-summary")
        for marker in (
                "Token 汇总", "18500", "估算成本 USD", "$12.3457", "free_exec",
                "paid_exec", "audit", "审计结论：", "PASS=1", "SUPPORT=2",
                "CHANGES_REQUESTED=1", "BLOCK=0", "运行时失败：1",
                "executor_timeout=1", "按源池", "按模型", "按角色", "按席位/先验"):
            self.assertIn(marker, text)
        self.assertIn(_POOL, page.inner_text('.table-wrap[data-analytics-detail="pool"]'))
        page.select_option("#cc-analytics-days", "7")
        self._wait_for_filter_requests(page, events, {"days": "7", "source_kind": "all"})
        page.select_option("#cc-analytics-source-kind", "mobile_turn")
        self._wait_for_filter_requests(
            page, events, {"days": "7", "source_kind": "mobile_turn"})
        self._wait_text(page, "#cc-analytics-summary", "2 次")
        page.fill("#cc-analytics-slice-id", "slice-alpha")
        page.press("#cc-analytics-slice-id", "Tab")
        self._wait_for_filter_requests(page, events, {
            "days": "7", "source_kind": "mobile_turn", "slice_id": "slice-alpha"})
        self._wait_text(page, "#cc-analytics-summary", "0 次")
        self._wait_text(page, "#cc-analytics-summary", "窗口内暂无记录")
        page.fill("#cc-analytics-slice-id", "slice-beta")
        page.press("#cc-analytics-slice-id", "Tab")
        self._wait_for_filter_requests(page, events, {
            "days": "7", "source_kind": "mobile_turn", "slice_id": "slice-beta"})
        self._wait_text(page, "#cc-analytics-summary", "2 次")
        for path in (_ANALYTICS_PATH, _COST_PATH):
            requests = [
                row for row in events["requests"]
                if row["method"] == "GET" and urlsplit(row["url"]).path == path
                and parse_qs(urlsplit(row["url"]).query).get("slice_id") == ["slice-beta"]
            ]
            self.assertTrue(requests, path)
        for tab, marker in (
                ("pool", _POOL), ("model", _MODEL), ("role", "mobile_turn"),
                ("seat", _POOL)):
            page.click(f'[data-analytics-tab="{tab}"]')
            page.wait_for_selector(f'.table-wrap[data-analytics-detail="{tab}"]')
            detail = page.inner_text(f'.table-wrap[data-analytics-detail="{tab}"]')
            self.assertIn(marker, detail, tab)
            if tab == "seat":
                self.assertIn("公开先验：loaded", detail)
        self._assert_clean(events)

    def test_public_prior_loaded_and_load_error_and_token_summary(self) -> None:
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page, events = self._open_watched(context)
        self._click_group(page, "diagnostics")
        self._wait_text(page, "#cost-public-prior", "loaded")
        self._wait_text(page, "#cost-token-summary", _TOKEN_SUMMARY_TEXT)
        self.assertEqual(page.inner_text("#cost-token-summary"), _TOKEN_SUMMARY_TEXT)
        self.assertIn("prior_version=e2e-v1", page.inner_text("#cost-prior-detail"))
        body_text = page.inner_text("body")
        self.assertNotIn("not_loaded_yet (Slice D)", body_text)
        self.assertNotIn("预留展示位", body_text)
        page.select_option("#project-switcher", _PROJECT_B)
        page.wait_for_function(
            "document.getElementById('project-switcher').value === 'project-b'")
        self._wait_text(page, "#cost-public-prior", "load_error")
        self._wait_text(page, "#cost-token-summary", _TOKEN_SUMMARY_TEXT)
        self.assertIn("coop-b4a-quota-error",
                      page.get_attribute("#cost-public-prior", "class") or "")
        self.assertIn("coop-b4a-quota-error",
                      page.get_attribute("#cost-prior-detail", "class") or "")
        self.assertIn("load_error code=", page.inner_text("#cost-prior-detail"))
        body_text = page.inner_text("body")
        self.assertNotIn("not_loaded_yet (Slice D)", body_text)
        self.assertNotIn("预留展示位", body_text)
        self._assert_clean(events)

    def test_gc_health_unknown_budget_exceeded_never_fakes_zero(self) -> None:
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page, events = self._open_watched(context)
        self._click_group(page, "diagnostics")
        target = "synodx.dashboard_session_routes.summarize_runtime_lifecycle"
        with patch(target, return_value=_UNKNOWN_BUDGET_SUMMARY):
            with page.expect_response(
                    lambda response: urlsplit(response.url).path == _PLUGINS_PATH
                    and response.request.method == "GET", timeout=20000) as info:
                page.evaluate(
                    "() => window.__coopPluginsImportUI.reload('project-a')")
            response = info.value
            self.assertEqual(response.status, 200)
            payload = response.json()
        self.assertEqual(payload["gc_health"]["metrics_status"], "unknown_budget_exceeded")
        self._wait_text(page, "#gc-metrics-status", "unknown_budget_exceeded")
        for dom_id in ("gc-resumable-count", "gc-candidate-count", "gc-reclaimable-bytes"):
            value = page.inner_text(f"#{dom_id}").strip()
            self.assertEqual(value, "unknown", dom_id)
            self.assertNotEqual(value, "0", dom_id)
        self._assert_clean(events)

    def test_paired_viewer_group5_has_zero_leak(self) -> None:
        viewer_token = self._pair_device("viewer")
        context = self._new_context(viewport={"width": 1440, "height": 900})
        context.add_init_script(
            "try { localStorage.setItem('synodx_device_token', "
            + json.dumps(viewer_token) + "); } catch (err) {}")
        plain_html = _opener().open(
            self.base_url + "/legacy?project=project-a", timeout=20).read().decode("utf-8")
        no_meta_html = re.sub(
            r'<meta name="coop-session-token"[^>]*>', "", plain_html, count=1)

        def route_handler(route):
            if route.request.resource_type == "document":
                route.fulfill(status=200, content_type="text/html; charset=utf-8",
                              body=no_meta_html)
                return
            route.continue_()

        context.route("**/*", route_handler)
        page = context.new_page()
        events = self._watch_page(page)
        self._goto_dashboard(page, _PROJECT_A, wait_synced=False)
        self.assertEqual(page.locator('meta[name="coop-session-token"]').count(), 0)
        self._wait_text(page, "#cc-analytics-summary", "审计结论")
        self._wait_text(page, "#cost-token-summary", "redacted")
        self._click_group(page, "diagnostics")
        payloads = self._target_response_bodies(page, events)
        page_text = page.inner_text("body")
        sentinels = _VIEWER_SENTINELS + (str(self.root_a), self.root_a.as_posix())
        for path, payload in payloads.items():
            raw = json.dumps(payload, ensure_ascii=False)
            for sentinel in sentinels:
                self.assertNotIn(sentinel, raw, (path, sentinel))
                self.assertNotIn(sentinel, page_text, (path, sentinel))
        self.assertNotIn("not_loaded_yet (Slice D)", page_text)
        self.assertNotIn("预留展示位", page_text)
        target_requests = [
            row for row in events["requests"]
            if urlsplit(row["url"]).path in _TARGET_PATHS
        ]
        self.assertTrue(target_requests)
        for row in target_requests:
            self.assertEqual(
                row["headers"].get("authorization"), "Bearer " + viewer_token, row["url"])
            self.assertNotIn("x-synodx-session-token", row["headers"], row["url"])
        for path, response in events["target_responses"]:
            self.assertEqual(response.status, 200, path)
        self.assertEqual(events["page_errors"], [])
        # Explicit owner-only preflight endpoints; viewer must see zero other failures.
        expected_denied = {"/api/v1/devices", "/api/v1/tunnel/status", "/api/v1/events"}
        for status, url in events["bad_responses"]:
            self.assertEqual(status, 403, url)
            self.assertIn(urlsplit(url).path, expected_denied, url)
        self.assertLessEqual(len(events["console_errors"]), len(events["bad_responses"]))
        for message in events["console_errors"]:
            self.assertIn("403", message)
            self.assertNotIn("Uncaught", message)

    def test_theme_backgrounds_and_four_viewports_no_overflow(self) -> None:
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page, events = self._open_watched(context)
        self._click_group(page, "diagnostics")
        if page.evaluate("document.body.classList.contains('dark')"):
            page.click("#theme-toggle")
        page.wait_for_function("document.documentElement.dataset.theme === 'light'")
        light = self._card_backgrounds(page)
        self.assertEqual(light["cards"].keys(), {"cfg-analytics", "gc-and-cost-card"})
        for card_id, color in light["cards"].items():
            self.assertTrue(color, card_id)
            self.assertNotEqual(color, "rgba(0, 0, 0, 0)", card_id)
            self.assertEqual(color, light["tokens"]["--surface"], card_id)
        page.click("#theme-toggle")
        page.wait_for_function(
            "document.documentElement.dataset.theme === 'dark' "
            "&& document.body.classList.contains('dark')")
        dark = self._card_backgrounds(page)
        self.assertNotEqual(dark["tokens"]["--surface"], "rgb(255, 255, 255)")
        for card_id, color in dark["cards"].items():
            self.assertTrue(color, card_id)
            self.assertNotEqual(color, "rgb(255, 255, 255)", card_id)
            self.assertEqual(color, dark["tokens"]["--surface"], card_id)
        for width, height in (
                (1440, 900), (1280, 800), (1024, 768), (390, 844)):
            page.set_viewport_size({"width": width, "height": height})
            page.wait_for_timeout(150)
            overflow = page.evaluate(
                "document.documentElement.scrollWidth - window.innerWidth")
            self.assertLessEqual(overflow, 1, (width, height, overflow))
        self._assert_clean(events)

    def test_zero_console_page_and_network_errors_across_flows(self) -> None:
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page, events = self._open_watched(context)
        for tab in ("view-simple", "view-swimlane", "view-config",
                    "view-mobile"):
            page.click(f'[data-tab="{tab}"]')
            page.wait_for_timeout(100)
        if page.locator('[data-tab="view-archify"]').count() > 0:
            page.click('[data-tab="view-archify"]')
            page.wait_for_timeout(100)
        page.click('[data-tab="view-config"]')
        page.wait_for_selector("#view-config:not(.hidden)")
        for group in ("scheduler", "pools", "plugins", "import", "diagnostics"):
            page.click(f'[data-settings-target="{group}"]')
            page.wait_for_selector(
                f'.settings-pane[data-settings-group="{group}"].is-active')
            page.wait_for_timeout(80)
        self._wait_text(page, "#cc-analytics-summary", "审计结论")
        self._wait_text(page, "#plugins-feedback", "已同步插件")
        for tab in ("pool", "model", "role", "seat"):
            page.click(f'[data-analytics-tab="{tab}"]')
            page.wait_for_selector(f'.table-wrap[data-analytics-detail="{tab}"]')
        page.click("#theme-toggle")
        page.wait_for_timeout(100)
        self._assert_clean(events)


if __name__ == "__main__":
    unittest.main()
