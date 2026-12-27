"""Real headless Chromium Playwright end-to-end acceptance for Slice F2 WP-F2C."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from urllib.parse import parse_qs, urlsplit

from synodx.dashboard_server import make_dashboard_server
from synodx.layered_config_manager import load_effective_config
from synodx.onboarded_project_registry import register_onboarded_project
from synodx.store_plan_cross_review import PLAN_LEDGER_SCHEMA, save_plan_review_ledger
from synodx.store_session_thread_ledger import SESSION_LEDGER_SCHEMA, save_session_ledger

_REQUIRE_PLAYWRIGHT = os.environ.get("COOP_REQUIRE_PLAYWRIGHT") == "1"
_PLAYWRIGHT_IMPORT_ERROR: Exception | None = None
try:
    from playwright.sync_api import sync_playwright
except (ImportError, ModuleNotFoundError) as exc:  # pragma: no cover - optional dependency
    sync_playwright = None
    _PLAYWRIGHT_IMPORT_ERROR = exc

_SESSION_TOKEN = "slice-f2-e2e-session-token"
_PROJECT_A, _PROJECT_B = "project-a", "project-b"
_PLAN_SHA = "a" * 64
_BASE_COMMIT = "b" * 40
_GOAL_DIGEST = "d" * 64
_BUNDLE_SHA = "c" * 64
_SYNCED_JS = (
    "document.getElementById('connection') && "
    "document.getElementById('connection').textContent.indexOf('已同步') >= 0"
)


def _opener():
    return build_opener(ProxyHandler({}))


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _plan_record() -> dict:
    finding = {
        "finding_id": "F2-E2E-1", "severity": "Blocker", "category": "contract",
        "claim": "OWNER_VISIBLE_PLAN_CLAIM", "evidence": "line 1",
        "suggested_fix": "keep owner projection",
    }
    submission = {
        "seat": "REVIEW-1", "origin_family": "family-a", "actor_id": "actor-r1",
        "capability_tier": "tier_s1", "plan_sha256": _PLAN_SHA,
        "verdict": "CHANGES_REQUESTED", "findings": [finding],
    }
    return {
        "plan_id": "plan-e2e", "plan_sha256": _PLAN_SHA,
        "state": "changes_requested", "cross_review_mode": "on_disagreement",
        "required_seats": ["REVIEW-1", "REVIEW-2"], "tainted_families": ["author-family"],
        "anchor": {
            "schema": "semantic-anchor/1", "plan_id": "plan-e2e",
            "plan_sha256": _PLAN_SHA, "base_commit": _BASE_COMMIT,
            "goal_digest": _GOAL_DIGEST, "acceptance_criteria": ["all required gates pass"],
            "non_goals": ["unrelated refactor"],
        },
        "r1_bundle_sha256": _BUNDLE_SHA,
        "r1_submissions": [submission], "r2_submissions": [],
    }


def _seed_project_files(root_a: Path) -> None:
    (root_a / ".trellis" / "spec").mkdir(parents=True, exist_ok=True)
    (root_a / ".trellis" / "spec" / "guide.md").write_text("# spec\n", encoding="utf-8")
    (root_a / ".trellis" / "tasks" / "task-1").mkdir(parents=True, exist_ok=True)
    (root_a / ".trellis" / "tasks" / "task-1" / "prd.md").write_text("# prd\n", encoding="utf-8")
    projection = {
        "architecture_layers": [], "roadmap_projection": [],
        "multi_agent_collaboration": {},
        "open_blockers": [{"id": "B-E2E", "title": "需要主人确认的阻断项"}],
    }
    _write_json(
        root_a / "coordination" / "requests" / "req-alert"
        / "product-collab-design-arch-roadmap-projection-1.json",
        projection,
    )
    session_ledger = {
        "schema": SESSION_LEDGER_SCHEMA,
        "sessions": {
            "s-e2e": {
                "session_id": "s-e2e", "project_id": _PROJECT_A, "pool": "owner-pool",
                "model": "owner-model", "permission_set": "readonly", "revision": "rev-1",
                "registered_at": 100, "status": "running", "owner_actor_id": "alice",
                "authorized_actors": ["bob"],
            },
        },
        "links": [], "messages": [], "intents": [], "policy": None,
    }
    save_session_ledger(root_a / ".synodx" / "session-ledger.json", session_ledger)
    plan_ledger = {"schema": PLAN_LEDGER_SCHEMA, "plans": {"plan-e2e": _plan_record()},
                   "receipts": {}}
    save_plan_review_ledger(
        root_a / ".synodx" / "plan-cross-review-ledger.json", plan_ledger)


class SliceF2PlaywrightE2ETests(unittest.TestCase):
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
        self.root_a, self.root_b = self.sandbox / _PROJECT_A, self.sandbox / _PROJECT_B
        for root in (self.root_a, self.root_b):
            (root / "coordination").mkdir(parents=True)
        self.global_path = self.sandbox / "global-config.json"
        self.cfg_a = self.root_a / "coordination" / "project-config.json"
        self.cfg_b = self.root_b / "coordination" / "project-config.json"
        _write_json(self.global_path, {
            "schema": "user-global-config/1",
            "allowed_import_roots": [str(self.sandbox)],
            "allowed_remote_hosts": ["github.com"],
        })
        _write_json(self.cfg_a, {
            "schema": "project-coop-config/1", "project_id": _PROJECT_A,
            "mode": "active", "ui_mode": "expert",
            "enabled_plugins": ["project_spec.trellis"],
            "plugin_configs": {"project_spec.trellis": {"note": "OWNER_ONLY_PLUGIN_CONFIG"}},
            "scheduler_routing": {
                "default_route": "direct_turn", "default_preferred_pool": "pool-a-default",
                "allow_auto_failover": True, "max_concurrent_projects": 2,
            },
            "pool_preferred_models": {"pool-a": ["model-a"]},
        })
        _write_json(self.cfg_b, {
            "schema": "project-coop-config/1", "project_id": _PROJECT_B,
            "mode": "active", "ui_mode": "expert",
            "scheduler_routing": {
                "default_route": "direct_turn", "default_preferred_pool": "pool-b-default",
                "allow_auto_failover": True, "max_concurrent_projects": 2,
            },
            "pool_preferred_models": {
                "pool-keep": ["model-keep"], "pool-remove": ["model-remove"],
            },
        })
        self.registry = self.sandbox / "registry.json"
        self.device_ledger = self.sandbox / "device-ledger.json"
        register_onboarded_project(
            _PROJECT_A, self.root_a, self.cfg_a, "active", 0, registry_path=self.registry)
        register_onboarded_project(
            _PROJECT_B, self.root_b, self.cfg_b, "active", 0, registry_path=self.registry)
        _seed_project_files(self.root_a)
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

    def _open_dashboard(self, context, project_id: str = _PROJECT_A):
        page = context.new_page()
        page.goto(f"{self.base_url}/legacy?project={project_id}", wait_until="domcontentloaded")
        page.wait_for_function(_SYNCED_JS, timeout=20000)
        return page

    @staticmethod
    def _wait_synced(page) -> None:
        page.wait_for_function(_SYNCED_JS, timeout=20000)

    @staticmethod
    def _active_tab(page) -> str:
        return page.evaluate(
            "document.querySelector('.tab-pane:not(.hidden)')?.id || ''")

    @staticmethod
    def _topbar_metrics(page) -> dict:
        return page.evaluate("""() => ({
          height: document.querySelector('header.topbar').getBoundingClientRect().height,
          overflow: document.documentElement.scrollWidth - window.innerWidth,
        })""")

    @staticmethod
    def _switch_project(page, project_id: str) -> None:
        page.select_option("#project-switcher", project_id)
        page.wait_for_function(
            "pid => document.getElementById('project-title').textContent === pid",
            arg=project_id, timeout=20000)

    @staticmethod
    def _mobile_panel_state(page) -> dict:
        return page.evaluate("""() => {
          const out = {};
          document.querySelectorAll('[data-mobile-panel]').forEach((panel) => {
            out[panel.getAttribute('data-mobile-panel')] =
              panel.classList.contains('hidden');
          });
          return out;
        }""")

    def _assert_simple_mode_hidden(self, page) -> None:
        self.assertTrue(page.evaluate("document.body.classList.contains('ui-simple')"))
        self.assertEqual(page.locator('[data-expert-only="1"]').count(), 7)
        snapshot = page.evaluate("""() => {
          const ids = ['topbar-expert-menu', 'topbar-scheduler-shortcut',
                       'archify-spec-link', 'btn-trace-open-cost-diagnostics'];
          const expert = Array.from(document.querySelectorAll('[data-expert-only="1"]'))
            .map((node) => getComputedStyle(node).display);
          const safety = document.getElementById('simple-safety-alerts');
          return {
            ids: ids.map((id) => [id, getComputedStyle(document.getElementById(id)).display]),
            expert: expert,
            safety: getComputedStyle(safety).display,
            empty: safety.getAttribute('data-empty'),
          };
        }""")
        for node_id, display in snapshot["ids"]:
            self.assertEqual(display, "none", node_id)
        self.assertEqual(len(snapshot["expert"]), 7)
        self.assertTrue(all(display == "none" for display in snapshot["expert"]))
        self.assertEqual(snapshot["empty"], "0")
        self.assertEqual(snapshot["safety"], "flex")

    def _effective_pool(self, root: Path, cfg: Path) -> str:
        effective = load_effective_config(
            root, global_config_path=self.global_path,
            project_config_path=cfg)["effective"]
        return effective["scheduler_routing"]["default_preferred_pool"]

    def _assert_disk_default_pool(
            self, root: Path, cfg: Path, expected: str) -> None:
        effective = load_effective_config(
            root, global_config_path=self.global_path,
            project_config_path=cfg)["effective"]
        self.assertEqual(
            effective["scheduler_routing"]["default_preferred_pool"], expected)

    @staticmethod
    def _apply_response(page):
        return page.expect_response(
            lambda r: urlsplit(r.url).path == "/api/v1/config/apply"
            and r.request.method == "POST", timeout=20000)

    def _save_main_pool(self, page, pool: str) -> None:
        page.fill("#sched-app-default-pool", pool)
        with self._apply_response(page) as resp_info:
            page.click("#sched-app-save-routing")
        self.assertEqual(resp_info.value.status, 200)

    def _apply_drawer_pool(self, page, pool: str) -> None:
        page.fill("#sched-default-pool", pool)
        page.click("#sched-routing-preview")
        page.wait_for_function(
            "!document.getElementById('sched-routing-apply').disabled", timeout=20000)
        with self._apply_response(page) as resp_info:
            page.click("#sched-routing-apply")
        self.assertEqual(resp_info.value.status, 200)

    @staticmethod
    def _more_open_metrics(page) -> dict:
        return page.evaluate("""() => {
          const header = document.querySelector('header.topbar');
          const main = document.querySelector('main');
          const rect = header.getBoundingClientRect();
          const toggle = document.getElementById('mobile-more-toggle');
          return {
            moreOpen: header.classList.contains('more-open'),
            overflow: document.documentElement.scrollWidth - window.innerWidth,
            headerScrollOverflow: header.scrollWidth - header.clientWidth,
            headerRight: rect.right,
            headerBottom: rect.bottom,
            mainTop: main.getBoundingClientRect().top,
            expanded: toggle.getAttribute('aria-expanded'),
            label: toggle.textContent,
          };
        }""")

    def _assert_dark_theme(self, page) -> None:
        self._toggle_dark(page)
        for node_id, colors in self._dark_colors(page).items():
            self.assertNotEqual(colors["panel"], "rgb(255, 255, 255)", node_id)
            for field_color in colors["inputs"]:
                self.assertNotEqual(field_color, "rgb(255, 255, 255)",
                                    (node_id, field_color))

    def _switch_a_b_a_concurrently(self, page) -> list[tuple[str, str]]:
        snapshot_requests = []

        def on_request(request):
            parts = urlsplit(request.url)
            if parts.path == "/api/v1/snapshot":
                project = parse_qs(parts.query).get("project", [""])[0]
                snapshot_requests.append((request.method, project))

        def delay_project_b(route):
            time.sleep(0.15)
            try:
                route.continue_()
            except Exception:
                pass

        pattern = "**/api/v1/snapshot?project=project-b*"
        page.on("request", on_request)
        page.route(pattern, delay_project_b)
        try:
            page.select_option("#project-switcher", _PROJECT_B)
            page.select_option("#project-switcher", _PROJECT_A)
        finally:
            page.unroute(pattern, delay_project_b)
        page.wait_for_function(
            "() => document.getElementById('project-title').textContent === "
            "'project-a' && document.getElementById('sched-app-default-pool')"
            ".value === 'pool-a-default' && document.getElementById('connection')"
            ".textContent.indexOf('已同步') >= 0", timeout=20000)
        page.wait_for_timeout(300)
        return snapshot_requests

    @staticmethod
    def _toggle_dark(page) -> None:
        if not page.evaluate("document.body.classList.contains('dark')"):
            page.click("#theme-toggle")
        page.wait_for_function(
            "document.documentElement.dataset.theme === 'dark' "
            "&& document.body.classList.contains('dark')")

    @staticmethod
    def _dark_colors(page) -> dict:
        return page.evaluate("""() => {
          const ids = ['topbar-expert-menu', 'cfg-roles', 'sched-routing-card',
                       'cfg-kpi-summary'];
          const out = {};
          for (const id of ids) {
            const node = document.getElementById(id);
            const row = {panel: getComputedStyle(node).backgroundColor, inputs: []};
            node.querySelectorAll('input, select, textarea').forEach((field) => {
              row.inputs.push(getComputedStyle(field).backgroundColor);
            });
            out[id] = row;
          }
          return out;
        }""")

    def test_topbar_single_row_height_overflow_and_expert_menu(self):
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = self._open_dashboard(context)
        for width, height in ((768, 1024), (1024, 768), (1440, 900)):
            page.set_viewport_size({"width": width, "height": height})
            page.wait_for_timeout(150)
            metrics = self._topbar_metrics(page)
            self.assertLessEqual(metrics["height"], 60, (width, height, metrics))
            self.assertLessEqual(metrics["overflow"], 0, (width, height, metrics))
        page.set_viewport_size({"width": 390, "height": 844})
        page.wait_for_timeout(150)
        self.assertLessEqual(self._topbar_metrics(page)["overflow"], 0)
        page.click("#mobile-more-toggle")
        page.wait_for_function(
            "document.querySelector('header.topbar').classList.contains('more-open')",
            timeout=20000)
        more = self._more_open_metrics(page)
        self.assertTrue(more["moreOpen"])
        self.assertEqual(more["expanded"], "true")
        self.assertLessEqual(more["overflow"], 0, more)
        self.assertLessEqual(more["headerScrollOverflow"], 0, more)
        self.assertLessEqual(more["headerRight"], 390 + 1, more)
        self.assertLessEqual(more["headerBottom"], more["mainTop"] + 1, more)
        page.click("#mobile-more-toggle")
        page.wait_for_function(
            "!document.querySelector('header.topbar').classList.contains('more-open') "
            "&& document.getElementById('mobile-more-toggle')"
            ".getAttribute('aria-expanded') === 'false'", timeout=20000)
        self.assertEqual(self._more_open_metrics(page)["label"], "更多")
        self._switch_project(page, _PROJECT_B)
        self.assertEqual(page.input_value("#project-switcher"), _PROJECT_B)
        self.assertEqual(page.locator("#project-title").text_content(), _PROJECT_B)
        self._switch_project(page, _PROJECT_A)
        page.set_viewport_size({"width": 1440, "height": 900})
        page.wait_for_timeout(150)
        page.wait_for_function(
            "document.getElementById('digest').textContent.length > 0", timeout=20000)
        page.click("#topbar-expert-menu > summary")
        for node_id in ("bound-root", "dev-exec-status", "digest", "audit"):
            self.assertTrue(page.locator(f"#{node_id}").is_visible(), node_id)
            self.assertTrue(page.evaluate(
                "id => !!document.getElementById(id).closest('#topbar-expert-menu')",
                node_id), node_id)
        self.assertTrue(page.evaluate("document.getElementById('topbar-expert-menu').open"))
        page.keyboard.press("Escape")
        self.assertFalse(page.evaluate("document.getElementById('topbar-expert-menu').open"))

    def test_four_tabs_no_archify_tab_kpi_relocated_and_trace_autoload(self):
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        tasks_responses, timeline_responses = [], []
        page.on("response", lambda response: tasks_responses.append(response)
                if urlsplit(response.url).path == "/api/v1/trace/tasks" else None)
        page.on("response", lambda response: timeline_responses.append(response)
                if urlsplit(response.url).path == "/api/v1/trace/timeline" else None)
        with page.expect_response(
            lambda r: urlsplit(r.url).path == "/api/v1/trace/tasks"
            and r.request.method == "GET"
            and parse_qs(urlsplit(r.url).query).get("project") == [_PROJECT_A],
            timeout=20000,
        ) as initial_info:
            page.goto(f"{self.base_url}/legacy?project={_PROJECT_A}", wait_until="domcontentloaded")
        self.assertEqual(initial_info.value.status, 200)
        self._wait_synced(page)
        page.wait_for_selector("#trace-tracks-canvas .trace-empty-state", timeout=20000)
        page.wait_for_function(
            "document.querySelector('#trace-tracks-canvas .trace-empty-state') && "
            "document.querySelector('#trace-tracks-canvas .trace-empty-state').textContent.indexOf('暂无已确认成功的任务运行') >= 0",
            timeout=20000)
        tabs = page.evaluate(
            "Array.from(document.querySelectorAll('nav [data-tab]')).map(b => b.dataset.tab)")
        self.assertEqual(tabs, ["view-swimlane", "view-simple", "view-mobile", "view-config"])
        self.assertEqual(page.locator("#view-archify").count(), 0)
        self.assertEqual(page.locator("#archify-frame").count(), 0)
        self.assertIn("/archify/workflow", page.get_attribute("#archify-external-link", "href"))
        self.assertEqual(page.locator("#archify-spec-link").count(), 1)
        snapshot = page.evaluate("""() => {
          const before = [];
          let node = document.querySelector('main').previousElementSibling;
          while (node) { before.push(node); node = node.previousElementSibling; }
          const kpiIds = ['kpi-pools', 'kpi-slices', 'kpi-watchdog', 'kpi-quorum'];
          const summary = document.getElementById('cfg-kpi-summary');
          const diagnostics = summary
            ? summary.closest('[data-settings-group="diagnostics"]') : null;
          const contained = kpiIds.map((id) => {
            const node = document.getElementById(id);
            if (!node || !summary || !diagnostics) return false;
            return node.closest('#cfg-kpi-summary') === summary &&
              node.closest('[data-settings-group="diagnostics"]') === diagnostics &&
              diagnostics.contains(summary) && diagnostics.contains(node);
          });
          return {
            beforeKpi: before.filter((el) => el.classList?.contains('kpi-grid')).length,
            strayKpi: Array.from(document.querySelectorAll('.kpi-grid'))
              .filter((el) => !el.closest('#cfg-kpi-summary')).length,
            ids: kpiIds.map((id) => document.querySelectorAll('#' + id).length),
            group: summary
              ? summary.closest('[data-settings-group]')?.getAttribute('data-settings-group')
              : null,
            diagnosticsContainsSummary: !!(diagnostics && summary
              && diagnostics.contains(summary)),
            contained: contained,
          };
        }""")
        self.assertEqual(snapshot, {
            "beforeKpi": 0, "strayKpi": 0, "ids": [1, 1, 1, 1],
            "group": "diagnostics", "diagnosticsContainsSummary": True,
            "contained": [True, True, True, True],
        })
        self.assertEqual(self._active_tab(page), "view-swimlane")
        self.assertEqual(page.evaluate(
            "document.querySelector('.flow-subtab.is-active')?.dataset.flowView"), "trace")
        self.assertTrue(tasks_responses)
        initial = tasks_responses[0]
        initial_parts = urlsplit(initial.url)
        initial_query = parse_qs(initial_parts.query)
        self.assertEqual(initial.request.method, "GET")
        self.assertEqual(initial_parts.path, "/api/v1/trace/tasks")
        self.assertEqual(initial_query.get("project"), [_PROJECT_A])
        self.assertEqual(initial_query.get("status"), ["succeeded"])
        self.assertEqual(initial_query.get("limit"), ["1"])
        self.assertEqual(initial.status, 200)
        initial_payload = initial.json()
        self.assertEqual(initial_payload.get("schema"), "synodx-trace-tasks/1")
        self.assertEqual(initial_payload.get("items"), [])
        self.assertEqual(timeline_responses, [])
        self.assertTrue(page.locator("#trace-timeline-panel").is_visible())

    def test_four_cross_view_jump_paths(self):
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        audit_requests = []
        page.on("request", lambda request: audit_requests.append(request)
                if urlsplit(request.url).path == "/api/v1/docs/audit" else None)
        page.goto(f"{self.base_url}/legacy?project={_PROJECT_A}", wait_until="domcontentloaded")
        self._wait_synced(page)
        page.click("#btn-trace-open-cost-diagnostics")
        page.wait_for_selector('.settings-pane[data-settings-group="diagnostics"].is-active')
        self.assertEqual(self._active_tab(page), "view-config")
        self.assertTrue(page.locator("#gc-and-cost-card").is_visible())
        page.click('[data-tab="view-swimlane"]')
        page.wait_for_timeout(100)
        page.click("#topbar-scheduler-shortcut")
        page.wait_for_selector('.settings-pane[data-settings-group="scheduler"].is-active')
        self.assertEqual(self._active_tab(page), "view-config")
        self.assertTrue(page.locator("#scheduler-app-control-card").is_visible())
        page.click("#topbar-expert-menu > summary")
        page.click("#audit")
        page.wait_for_selector("#global-action-toast button", timeout=20000)
        self.assertTrue(audit_requests)
        page.click("#global-action-toast button")
        page.wait_for_timeout(300)
        self.assertEqual(self._active_tab(page), "view-config")
        self.assertTrue(page.locator("#audit-result").is_visible())
        self.assertTrue(page.evaluate(
            "!!document.getElementById('audit-result').closest('details')?.open"))
        page.click('[data-tab="view-simple"]')
        page.wait_for_timeout(100)
        page.click("#btn-workbench-open-approvals")
        page.wait_for_selector('[data-mobile-subview="inbox"].is-active')
        self.assertEqual(self._active_tab(page), "view-mobile")
        self.assertTrue(page.locator("#mobile-inbox-list").is_visible())

    def test_mobile_subviews_deep_link_and_simple_mode_seven_nodes(self):
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = self._open_dashboard(context)
        page.click('[data-tab="view-mobile"]')
        page.wait_for_selector("#view-mobile:not(.hidden)")
        self.assertEqual(self._mobile_panel_state(page), {"inbox": False, "sessions": True})
        page.click('[data-mobile-subview="sessions"]')
        page.wait_for_timeout(150)
        self.assertEqual(self._mobile_panel_state(page), {"inbox": True, "sessions": False})
        self.assertTrue(page.locator("#session-manager-panel").is_visible())
        page.click('[data-mobile-subview="inbox"]')
        page.wait_for_selector("#mobile-inbox-list", state="visible", timeout=20000)
        self.assertEqual(self._mobile_panel_state(page), {"inbox": False, "sessions": True})
        self.assertTrue(page.locator("#mobile-inbox-list").is_visible())
        page.close()
        deep_link = f"{self.base_url}/legacy?project={_PROJECT_A}#view-mobile"
        deep_page = context.new_page()
        deep_page.goto(deep_link, wait_until="domcontentloaded")
        self._wait_synced(deep_page)
        self.assertFalse(deep_page.evaluate(
            "document.body.classList.contains('ui-simple')"))
        self.assertEqual(deep_page.evaluate("window.location.hash"), "#view-mobile")
        self.assertEqual(self._active_tab(deep_page), "view-mobile")
        self.assertFalse(deep_page.locator("#view-mobile").evaluate(
            "el => el.classList.contains('hidden')"))
        self.assertTrue(deep_page.locator("#view-swimlane").evaluate(
            "el => el.classList.contains('hidden')"))
        with self._apply_response(deep_page) as resp_info:
            deep_page.click("#ui-mode-toggle")
        self.assertEqual(resp_info.value.status, 200)
        deep_page.wait_for_function("document.body.classList.contains('ui-simple')")
        deep_page.wait_for_timeout(200)
        self.assertEqual(deep_page.evaluate("window.location.hash"), "#view-mobile")
        self.assertEqual(self._active_tab(deep_page), "view-mobile")
        deep_page.reload(wait_until="domcontentloaded")
        self._wait_synced(deep_page)
        deep_page.wait_for_function("document.body.classList.contains('ui-simple')")
        deep_page.wait_for_timeout(200)
        self.assertEqual(deep_page.evaluate("window.location.hash"), "#view-mobile")
        self.assertEqual(self._active_tab(deep_page), "view-mobile")
        self.assertFalse(deep_page.locator("#view-mobile").evaluate(
            "el => el.classList.contains('hidden')"))
        self._assert_simple_mode_hidden(deep_page)
        with self._apply_response(deep_page) as resp_info:
            deep_page.click("#ui-mode-toggle")
        self.assertEqual(resp_info.value.status, 200)
        deep_page.wait_for_function("!document.body.classList.contains('ui-simple')")
        deep_page.wait_for_timeout(200)
        self.assertEqual(deep_page.locator('[data-expert-only="1"]').count(), 7)
        self.assertTrue(deep_page.locator("#topbar-expert-menu").is_visible())
        self.assertTrue(deep_page.locator("#scheduler-app-control-card").is_hidden())

    def test_scheduler_drawers_bidirectional_sync_dark_theme_and_project_switch_clean(self):
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        console_errors, page_errors, bad_responses = [], [], []
        page.on("console", lambda msg: console_errors.append(msg.text)
                if msg.type == "error" else None)
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.on("response", lambda response: bad_responses.append(
            (response.status, response.url)) if response.status >= 400 else None)
        page.goto(f"{self.base_url}/legacy?project={_PROJECT_A}", wait_until="domcontentloaded")
        self._wait_synced(page)
        page.click('[data-tab="view-config"]')
        page.wait_for_selector("#view-config:not(.hidden)")
        config_before = self.cfg_a.read_bytes()
        self.assertEqual(self._effective_pool(self.root_a, self.cfg_a), "pool-a-default")
        for node_id in ("cfg-roles", "sched-routing-card"):
            self.assertEqual(page.evaluate(
                "id => document.getElementById(id).tagName", node_id), "DETAILS")
            self.assertFalse(page.evaluate(
                "id => document.getElementById(id).open", node_id), node_id)
        self.assertTrue(page.locator("#scheduler-app-control-card").is_visible())
        page.wait_for_function(
            "document.getElementById('sched-app-default-pool').value === 'pool-a-default'",
            timeout=20000)
        snapshot_requests = self._switch_a_b_a_concurrently(page)
        requested_projects = [
            project for method, project in snapshot_requests if method == "GET"]
        self.assertIn(_PROJECT_B, requested_projects)
        self.assertIn(_PROJECT_A, requested_projects)
        self.assertEqual(page.input_value("#project-switcher"), _PROJECT_A)
        self.assertEqual(page.locator("#project-title").text_content(), _PROJECT_A)
        self.assertEqual(page.input_value("#sched-app-default-pool"), "pool-a-default")
        self.assertEqual(page.locator("#sched-app-default-pool-display").text_content(),
                         "pool-a-default")
        self.assertEqual(console_errors, [])
        self.assertEqual(page_errors, [])
        self.assertEqual(bad_responses, [])
        self._switch_project(page, _PROJECT_B)
        page.wait_for_function(
            "document.getElementById('sched-app-default-pool').value === 'pool-b-default'",
            timeout=20000)
        self._save_main_pool(page, "pool-sync-from-main")
        self._assert_disk_default_pool(
            self.root_b, self.cfg_b, "pool-sync-from-main")
        page.wait_for_function(
            "document.getElementById('sched-app-feedback').textContent"
            ".indexOf('CAS') >= 0", timeout=20000)
        page.evaluate("document.getElementById('sched-routing-card').open = true")
        page.wait_for_function(
            "document.getElementById('sched-default-pool').value === "
            "'pool-sync-from-main'", timeout=20000)
        self._apply_drawer_pool(page, "pool-sync-from-drawer")
        self._assert_disk_default_pool(
            self.root_b, self.cfg_b, "pool-sync-from-drawer")
        page.wait_for_function(
            "document.getElementById('sched-app-default-pool').value === "
            "'pool-sync-from-drawer'", timeout=20000)
        self.assertEqual(page.input_value("#sched-app-default-pool"),
                         "pool-sync-from-drawer")
        self.assertEqual(page.locator("#sched-app-default-pool-display").text_content(),
                         "pool-sync-from-drawer")
        self.assertEqual(self.cfg_a.read_bytes(), config_before)
        self.assertEqual(self._effective_pool(self.root_a, self.cfg_a), "pool-a-default")
        self._assert_dark_theme(page)
        for project_id in (_PROJECT_B, _PROJECT_A):
            self._switch_project(page, project_id)
            page.wait_for_timeout(300)
        self.assertEqual(console_errors, [])
        self.assertEqual(page_errors, [])
        self.assertEqual(bad_responses, [])


if __name__ == "__main__":
    unittest.main()
