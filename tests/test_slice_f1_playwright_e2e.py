"""Real headless Playwright Chromium end-to-end acceptance for Slice F1 WP-F1C."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
import threading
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
except (ImportError, ModuleNotFoundError) as exc:  # pragma: no cover - depends on optional test dependency
    sync_playwright = None
    _PLAYWRIGHT_IMPORT_ERROR = exc

_SESSION_TOKEN = "slice-f1-e2e-session-token"
_PROJECT_A, _PROJECT_B = "project-a", "project-b"
_TARGET_PATHS = (
    "/api/v1/sessions",
    "/api/v1/trace/timeline",
    "/api/v1/plan-reviews",
    "/api/v1/scheduler/app",
    "/api/v1/plugins",
)
_CARD_IDS = (
    "plugins-management-card",
    "remote-import-card",
    "gc-and-cost-card",
    "bootstrap-eval-card",
)
_PLAN_SHA = "a" * 64
_BASE_COMMIT = "b" * 40
_GOAL_DIGEST = "d" * 64
_BUNDLE_SHA = "c" * 64


def _opener():
    return build_opener(ProxyHandler({}))


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _plan_record() -> dict:
    finding = {
        "finding_id": "F1-E2E-1",
        "severity": "Blocker",
        "category": "contract",
        "claim": "OWNER_VISIBLE_PLAN_CLAIM",
        "evidence": "line 1",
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
        "required_seats": ["REVIEW-1", "REVIEW-2"],
        "tainted_families": ["author-family"],
        "anchor": {
            "schema": "semantic-anchor/1", "plan_id": "plan-e2e",
            "plan_sha256": _PLAN_SHA, "base_commit": _BASE_COMMIT,
            "goal_digest": _GOAL_DIGEST,
            "acceptance_criteria": ["all required gates pass"],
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
        "architecture_layers": [],
        "roadmap_projection": [],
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
                "session_id": "s-e2e", "project_id": _PROJECT_A,
                "pool": "owner-pool", "model": "owner-model",
                "permission_set": "readonly", "revision": "rev-1",
                "registered_at": 100, "status": "running",
                "owner_actor_id": "alice", "authorized_actors": ["bob"],
            },
        },
        "links": [], "messages": [], "intents": [], "policy": None,
    }
    save_session_ledger(root_a / ".synodx" / "session-ledger.json", session_ledger)
    plan_ledger = {
        "schema": PLAN_LEDGER_SCHEMA,
        "plans": {"plan-e2e": _plan_record()},
        "receipts": {},
    }
    save_plan_review_ledger(
        root_a / ".synodx" / "plan-cross-review-ledger.json", plan_ledger)


class SliceF1PlaywrightE2ETests(unittest.TestCase):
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
        self.root_a, self.root_b = self.sandbox / "project-a", self.sandbox / "project-b"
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

    def _pair_device(self, role: str) -> str:
        status, challenge = self._http(
            "/api/v1/pair/challenge", {"role": role, "ttl_sec": 60})
        self.assertEqual(status, 200, challenge)
        status, paired = self._http("/api/v1/pair/complete", {
            "challenge_id": challenge["challenge_id"],
            "one_time_code": challenge["one_time_code"],
            "device_label": role + "-e2e",
        }, token=None)
        self.assertEqual(status, 200, paired)
        return paired["device_token"]

    def _open_dashboard(self, context, project_id: str = _PROJECT_A, *,
                        wait_synced: bool = True):
        page = context.new_page()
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
        return page

    def _collect_owner_views(self, page) -> dict:
        captured_requests = []

        def on_request(request):
            captured_requests.append({
                "path": urlsplit(request.url).path,
                "method": request.method,
                "headers": {key.lower(): value for key, value in request.headers.items()},
            })

        page.on("request", on_request)
        triggers = (
            ("/api/v1/sessions", "() => window.__coopSessionUI.reload('project-a')"),
            ("/api/v1/plan-reviews", "() => window.__coopPlanReviewUI.reload('project-a')"),
            ("/api/v1/scheduler/app", "() => window.__coopSchedulerAppUI.reload('project-a')"),
            ("/api/v1/plugins", "() => window.__coopPluginsImportUI.reload('project-a')"),
        )
        views = {}
        for path, expression in triggers:
            with page.expect_response(
                    lambda response, wanted=path: urlsplit(response.url).path == wanted
                    and response.request.method == "GET",
                    timeout=20000) as info:
                page.evaluate(expression)
            response = info.value
            self.assertEqual(response.status, 200, path)
            views[path] = response.json()
            matches = [row for row in captured_requests
                       if row["path"] == path and row["method"] == "GET"]
            self.assertTrue(matches, path)
            self.assertEqual(matches[-1]["headers"].get("x-synodx-session-token"),
                             _SESSION_TOKEN, path)
        with page.expect_response(
                lambda response: urlsplit(response.url).path == "/api/v1/trace/tasks"
                and response.request.method == "GET",
                timeout=20000) as tasks_info:
            page.evaluate("() => window.__coopTraceUI.reload('project-a')")
        tasks_response = tasks_info.value
        self.assertEqual(tasks_response.status, 200, "/api/v1/trace/tasks")
        tasks_query = parse_qs(urlsplit(tasks_response.url).query)
        self.assertEqual(tasks_query.get("project"), ["project-a"])
        tasks_payload = tasks_response.json()
        self.assertEqual(tasks_payload.get("schema"), "synodx-trace-tasks/1")
        task_matches = [row for row in captured_requests
                        if row["path"] == "/api/v1/trace/tasks" and row["method"] == "GET"]
        self.assertTrue(task_matches, "/api/v1/trace/tasks")
        self.assertEqual(task_matches[-1]["headers"].get("x-synodx-session-token"),
                         _SESSION_TOKEN, "/api/v1/trace/tasks")
        with page.expect_response(
                lambda response: urlsplit(response.url).path == "/api/v1/trace/timeline"
                and response.request.method == "GET",
                timeout=20000) as timeline_info:
            page.locator("#trace-open-legacy-btn").click()
        timeline_response = timeline_info.value
        self.assertEqual(timeline_response.status, 200, "/api/v1/trace/timeline")
        timeline_parts = urlsplit(timeline_response.url)
        timeline_query = parse_qs(timeline_parts.query)
        self.assertEqual(timeline_query.get("project"), ["project-a"])
        self.assertNotIn("scope", timeline_query)
        self.assertNotIn("scope=task", timeline_parts.query)
        views["/api/v1/trace/timeline"] = timeline_response.json()
        timeline_matches = [row for row in captured_requests
                            if row["path"] == "/api/v1/trace/timeline" and row["method"] == "GET"]
        self.assertTrue(timeline_matches, "/api/v1/trace/timeline")
        self.assertEqual(timeline_matches[-1]["headers"].get("x-synodx-session-token"),
                         _SESSION_TOKEN, "/api/v1/trace/timeline")
        return views

    def _assert_owner_views_not_redacted(self, views: dict) -> None:
        sessions = views["/api/v1/sessions"]
        row = next(item for item in sessions["sessions"] if item["session_id"] == "s-e2e")
        self.assertIs(row["content_redacted"], False)
        self.assertEqual(row.get("owner_actor_id"), "alice")
        scheduler = views["/api/v1/scheduler/app"]
        self.assertIs(scheduler["viewer_redacted"], False)
        self.assertEqual(
            scheduler["effective_routing"]["default_preferred_pool"], "pool-a-default")
        plugins = views["/api/v1/plugins"]
        self.assertEqual(plugins["role"], "owner")
        self.assertIs(plugins["redacted"], False)
        self.assertIn("plugin_configs", plugins)
        plans = views["/api/v1/plan-reviews"]["plans"]
        self.assertEqual(len(plans), 1)
        self.assertIn("anchor", plans[0])
        self.assertIs(plans[0].get("blind_isolated"), False)
        trace_text = json.dumps(views["/api/v1/trace/timeline"], ensure_ascii=False)
        self.assertIn("owner-pool", trace_text)

    def test_loopback_meta_session_headers_and_owner_views(self):
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = self._open_dashboard(context)
        context.clear_cookies()
        self.assertEqual(context.cookies(), [])
        views = self._collect_owner_views(page)
        self._assert_owner_views_not_redacted(views)

    def test_paired_viewer_device_is_redacted_and_write_controls_disabled(self):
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
        page = self._open_dashboard(context, wait_synced=False)
        self.assertEqual(context.cookies(), [])
        self.assertEqual(page.locator('meta[name="coop-session-token"]').count(), 0)
        requests = []
        page.on("request", lambda request: requests.append(request))
        with page.expect_response(
                lambda response: urlsplit(response.url).path == "/api/v1/scheduler/app"
                and response.request.method == "GET", timeout=20000) as info:
            page.evaluate("() => window.__coopSchedulerAppUI.reload('project-a')")
        scheduler = info.value.json()
        self.assertIs(scheduler["viewer_redacted"], True)
        device_requests = [request for request in requests
                           if urlsplit(request.url).path == "/api/v1/scheduler/app"]
        self.assertTrue(device_requests)
        headers = {key.lower(): value for key, value in device_requests[-1].headers.items()}
        self.assertEqual(headers.get("authorization"), "Bearer " + viewer_token)
        self.assertNotIn("x-synodx-session-token", headers)
        with page.expect_response(
                lambda response: urlsplit(response.url).path == "/api/v1/plugins"
                and response.request.method == "GET", timeout=20000) as info:
            page.evaluate("() => window.__coopPluginsImportUI.reload('project-a')")
        plugins = info.value.json()
        self.assertIs(plugins["redacted"], True)
        self.assertEqual(plugins["role"], "viewer")
        page.wait_for_function(
            "['sched-app-pause-btn','sched-app-resume-btn','sched-app-save-routing',"
            "'btn-toggle-trellis-plugin','btn-inspect-project','btn-import-remote']"
            ".every((id) => document.getElementById(id) && document.getElementById(id).disabled)",
            timeout=20000)

    def test_unauthenticated_requests_return_403(self):
        for path in ("/api/v1/sessions", "/api/v1/scheduler/app"):
            status, payload = self._http(path, token=None)
            self.assertEqual(status, 403, (path, payload))

    def test_multi_project_write_isolation_pause_resume_and_routing(self):
        context = self._new_context(viewport={"width": 1440, "height": 900})
        not_found = []
        page = context.new_page()
        page.on("response", lambda response: not_found.append(response.url)
                if response.status == 404 else None)
        page.goto(f"{self.base_url}/legacy?project={_PROJECT_A}", wait_until="domcontentloaded")
        page.wait_for_function(
            "document.getElementById('connection').textContent.indexOf('已同步') >= 0")
        page.click('[data-tab="view-config"]')
        page.wait_for_selector("#view-config:not(.hidden)")
        page.select_option("#project-switcher", _PROJECT_B)
        page.wait_for_function(
            "document.getElementById('sched-app-default-pool').value === 'pool-b-default'"
            " && document.getElementById('sched-app-pool-models').value.indexOf('pool-remove') >= 0",
            timeout=20000)
        a_config_before = self.cfg_a.read_bytes()
        a_effective_before = load_effective_config(
            self.root_a, global_config_path=self.global_path,
            project_config_path=self.cfg_a)["effective"]
        status, inbox_a_before = self._http("/api/v1/inbox?project=project-a")
        self.assertEqual(status, 200, inbox_a_before)
        page.click("#sched-app-pause-btn")
        page.wait_for_function(
            "document.getElementById('sched-app-dispatch-state').textContent.indexOf('paused') === 0",
            timeout=20000)
        page.click("#sched-app-resume-btn")
        page.wait_for_function(
            "document.getElementById('sched-app-dispatch-state').textContent === 'active'",
            timeout=20000)
        self.assertTrue(page.locator("#sched-app-pool-models").evaluate(
            "el => el.hasAttribute('readonly') && el.readOnly === true"))
        page.fill("#sched-app-default-pool", "pool-b-new")
        page.click("#sched-app-save-routing")
        page.wait_for_function(
            "document.getElementById('sched-app-feedback').textContent.indexOf("
            "'生效选路已通过 CAS 保存') >= 0", timeout=20000)
        page.wait_for_function(
            "document.getElementById('sched-app-default-pool-display').textContent === 'pool-b-new'",
            timeout=20000)
        page.click("#sched-app-jump-pools")
        page.wait_for_selector('.settings-pane[data-settings-group="pools"].is-active',
                               timeout=20000)
        self.assertTrue(page.locator("#cfg-models").is_visible())
        page.click('[data-settings-target="scheduler"]')
        page.wait_for_selector('.settings-pane[data-settings-group="scheduler"].is-active')
        page.wait_for_function(
            "!document.getElementById('btn-model-policy-save').disabled", timeout=20000)
        page.click("#cfg-global-policy-advanced")
        page.fill("#cfg-pool-preferred-models",
                  json.dumps({"pool-keep": ["model-keep"]}))
        page.click("#btn-model-policy-save")
        page.wait_for_function(
            "document.getElementById('cc-model-policy-output').textContent.indexOf("
            "'已保存并生效') >= 0", timeout=20000)
        page.wait_for_function(
            "document.getElementById('sched-app-pool-models').value.indexOf('pool-remove') < 0"
            " && document.getElementById('sched-app-pool-models').value.indexOf('pool-keep') >= 0",
            timeout=20000)
        self.assertEqual(not_found, [])
        b_effective = load_effective_config(
            self.root_b, global_config_path=self.global_path,
            project_config_path=self.cfg_b)["effective"]
        self.assertEqual(b_effective["scheduler_routing"]["default_preferred_pool"], "pool-b-new")
        self.assertEqual(b_effective["pool_preferred_models"], {"pool-keep": ["model-keep"]})
        self.assertEqual(self.cfg_a.read_bytes(), a_config_before)
        a_effective_after = load_effective_config(
            self.root_a, global_config_path=self.global_path,
            project_config_path=self.cfg_a)["effective"]
        self.assertEqual(a_effective_after, a_effective_before)
        status, inbox_a_after = self._http("/api/v1/inbox?project=project-a")
        self.assertEqual(status, 200, inbox_a_after)
        self.assertEqual(inbox_a_after["dispatch_state"], inbox_a_before["dispatch_state"])
        status, inbox_b = self._http("/api/v1/inbox?project=project-b")
        self.assertEqual(status, 200, inbox_b)
        self.assertEqual(inbox_b["dispatch_state"], "active")

    def test_pool_preferred_draft_survives_independent_scheduler_cas_save(self):
        """TS2-R3-001: touchAcl cross-pane draft must survive coop:config-applied resync."""
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = self._open_dashboard(context)
        page.click('[data-tab="view-config"]')
        page.wait_for_selector("#view-config:not(.hidden)")
        page.click('[data-settings-target="pools"]')
        page.wait_for_selector('.settings-pane[data-settings-group="pools"].is-active')
        add_input = '#cc-pool-model-matrix input[data-pool-add="1"][data-pool="pool-a"]'
        add_btn = '#cc-pool-model-matrix button[data-pool-add-btn="1"][data-pool="pool-a"]'
        page.wait_for_selector(
            '.pool-card[data-pool="pool-a"] details.pool-manual summary', timeout=20000)
        page.locator('.pool-card[data-pool="pool-a"] details.pool-manual summary').click()
        page.wait_for_selector(add_input, timeout=20000)
        page.fill(add_input, "model-a-extra")
        page.click(add_btn)
        page.wait_for_function(
            "JSON.parse(document.getElementById('cfg-pool-preferred-models').value)"
            "['pool-a'].indexOf('model-a-extra') >= 0", timeout=20000)

        # Independent scheduler-app CAS save dispatches coop:config-applied -> loadSummary(true).
        page.click('[data-settings-target="scheduler"]')
        page.wait_for_selector('.settings-pane[data-settings-group="scheduler"].is-active')
        page.wait_for_function(
            "!document.getElementById('sched-app-save-routing').disabled", timeout=20000)
        page.fill("#sched-app-default-pool", "pool-a-routed")
        page.click("#sched-app-save-routing")
        page.wait_for_function(
            "document.getElementById('sched-app-feedback').textContent.indexOf("
            "'生效选路已通过 CAS 保存') >= 0", timeout=20000)
        page.wait_for_function(
            "document.getElementById('sched-app-default-pool-display').textContent"
            " === 'pool-a-routed'", timeout=20000)

        # Back to pools: unsaved pool_preferred_models draft must be preserved.
        page.click('[data-settings-target="pools"]')
        page.wait_for_selector('.settings-pane[data-settings-group="pools"].is-active')
        page.wait_for_function(
            "JSON.parse(document.getElementById('cfg-pool-preferred-models').value)"
            "['pool-a'].indexOf('model-a-extra') >= 0", timeout=20000)
        page.wait_for_function(
            "document.getElementById('cc-model-policy-output').textContent.indexOf("
            "'保留草稿') >= 0", timeout=20000)

        # Preview then apply persists the diff cleanly alongside the CAS routing save.
        page.click("#btn-model-policy-preview")
        page.wait_for_function(
            "!document.getElementById('btn-model-policy-apply').disabled", timeout=20000)
        page.click("#btn-model-policy-apply")
        page.wait_for_function(
            "document.getElementById('cc-model-policy-output').textContent.indexOf("
            "'已保存并生效') >= 0", timeout=20000)
        effective = load_effective_config(
            self.root_a, global_config_path=self.global_path,
            project_config_path=self.cfg_a)["effective"]
        self.assertIn("model-a-extra", effective["pool_preferred_models"]["pool-a"])
        self.assertEqual(
            effective["scheduler_routing"]["default_preferred_pool"], "pool-a-routed")

    def test_layout_settings_console_errors_and_card_groups(self):
        context = self._new_context(viewport={"width": 1440, "height": 900})
        console_errors, page_errors, bad_responses = [], [], []
        page = context.new_page()
        page.on("console", lambda msg: console_errors.append(msg.text)
                if msg.type == "error" else None)
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.on("response", lambda response: bad_responses.append(
            (response.status, response.url)) if response.status >= 400 else None)
        page.goto(f"{self.base_url}/legacy?project={_PROJECT_A}", wait_until="domcontentloaded")
        page.wait_for_function(
            "document.getElementById('connection').textContent.indexOf('已同步') >= 0")
        for tab in ("view-swimlane", "view-simple", "view-mobile", "view-config"):
            page.click(f'[data-tab="{tab}"]')
            page.wait_for_timeout(150)
        page.click('[data-tab="view-config"]')
        for group in ("scheduler", "pools", "plugins", "import", "diagnostics"):
            page.click(f'[data-settings-target="{group}"]')
            page.wait_for_timeout(50)
            self.assertEqual(
                page.locator("#cc-policy-toolbar").is_visible(),
                group in ("scheduler", "pools"), group)
        snapshot = page.evaluate(
            """() => {
              const cardIds = %s;
              const cards = {};
              const groups = {};
              for (const id of cardIds) {
                const el = document.getElementById(id);
                const pane = el && el.closest ? el.closest('.settings-pane') : null;
                cards[id] = pane ? pane.getAttribute('data-settings-group') : null;
                groups[cards[id]] = (groups[cards[id]] || []).concat([id]);
              }
              return {
                cards: cards, groups: groups,
                subnav: document.querySelectorAll('.cfg-subnav').length,
                onboard: Array.from(document.querySelectorAll('#cc-onboard-mode option'))
                  .map((opt) => opt.value)
              };
            }""" % json.dumps(list(_CARD_IDS)))
        self.assertEqual(snapshot["cards"], {
            "plugins-management-card": "plugins",
            "remote-import-card": "import",
            "gc-and-cost-card": "diagnostics",
            "bootstrap-eval-card": "diagnostics",
        })
        self.assertEqual(snapshot["groups"], {
            "plugins": ["plugins-management-card"],
            "import": ["remote-import-card"],
            "diagnostics": ["gc-and-cost-card", "bootstrap-eval-card"],
        })
        self.assertEqual(snapshot["subnav"], 0)
        self.assertEqual(snapshot["onboard"], ["observe"])
        self.assertEqual(console_errors, [])
        self.assertEqual(page_errors, [])
        self.assertEqual(bad_responses, [])

    def test_settings_quick_links_activate_mobile_and_jump_to_runtime(self):
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = self._open_dashboard(context)
        page.click('[data-tab="view-config"]')
        page.wait_for_selector("#view-config:not(.hidden)")
        page.click('[data-settings-target="import"]')
        page.wait_for_selector('.settings-pane[data-settings-group="import"].is-active')
        page.click('[data-activate-tab="view-mobile"]')
        page.wait_for_selector("#view-mobile:not(.hidden)")
        self.assertFalse(
            page.locator("#view-mobile").evaluate("el => el.classList.contains('hidden')"))
        page.click('[data-tab="view-config"]')
        page.wait_for_selector("#view-config:not(.hidden)")
        page.click('[data-settings-target="import"]')
        page.wait_for_selector('.settings-pane[data-settings-group="import"].is-active')
        page.click('[data-settings-jump-target="cfg-runtime"]')
        page.wait_for_selector(
            '.settings-pane[data-settings-group="scheduler"].is-active', timeout=20000)
        self.assertTrue(page.locator("#cfg-runtime").evaluate(
            "el => el.parentElement.open === true"))
        self.assertTrue(page.locator("#scope").is_visible())

    def test_safety_bubble_nonempty_and_empty_computed_styles(self):
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = self._open_dashboard(context)
        page.wait_for_function(
            "document.getElementById('simple-safety-alerts').getAttribute('data-alert-state')"
            " === 'alert' && document.getElementById('simple-safety-alerts')"
            ".getAttribute('data-empty') === '0'", timeout=20000)
        nonempty = page.evaluate(
            """() => {
              const el = document.getElementById('simple-safety-alerts');
              return {empty: el.getAttribute('data-empty'),
                      display: getComputedStyle(el).display};
            }""")
        self.assertEqual(nonempty, {"empty": "0", "display": "flex"})
        page.select_option("#project-switcher", _PROJECT_B)
        page.wait_for_function(
            "document.getElementById('simple-safety-alerts').getAttribute('data-alert-state')"
            " === 'ok' && document.getElementById('simple-safety-alerts')"
            ".getAttribute('data-empty') === '1'", timeout=20000)
        empty = page.evaluate(
            """() => {
              const el = document.getElementById('simple-safety-alerts');
              return {empty: el.getAttribute('data-empty'),
                      display: getComputedStyle(el).display};
            }""")
        self.assertEqual(empty, {"empty": "1", "display": "none"})

    def test_dark_theme_has_no_pure_white_panels_or_inputs(self):
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = self._open_dashboard(context)
        if not page.evaluate("document.body.classList.contains('dark')"):
            page.click("#theme-toggle")
        page.wait_for_function(
            "document.documentElement.dataset.theme === 'dark' "
            "&& document.body.classList.contains('dark')")
        colors = page.evaluate(
            """() => {
              const ids = ['scheduler-app-control-card', 'plugins-management-card',
                           'session-manager-panel', 'plan-review-panel'];
              const out = {};
              for (const id of ids) {
                const root = document.getElementById(id);
                out[id] = {panel: getComputedStyle(root).backgroundColor, inputs: []};
                root.querySelectorAll('input, select, textarea').forEach((node) => {
                  out[id].inputs.push({tag: node.tagName, id: node.id || '',
                                       bg: getComputedStyle(node).backgroundColor});
                });
              }
              return out;
            }""")
        for panel_id, row in colors.items():
            self.assertNotEqual(row["panel"], "rgb(255, 255, 255)", panel_id)
            for field in row["inputs"]:
                self.assertNotEqual(field["bg"], "rgb(255, 255, 255)", (panel_id, field))

    def test_four_viewports_have_zero_horizontal_overflow(self):
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = self._open_dashboard(context)
        page.click('[data-tab="view-config"]')
        for width, height in ((390, 844), (768, 1024), (1024, 768), (1440, 900)):
            page.set_viewport_size({"width": width, "height": height})
            page.wait_for_timeout(150)
            overflow = page.evaluate(
                "document.documentElement.scrollWidth - window.innerWidth")
            self.assertLessEqual(overflow, 0, (width, height, overflow))


if __name__ == "__main__":
    unittest.main()
