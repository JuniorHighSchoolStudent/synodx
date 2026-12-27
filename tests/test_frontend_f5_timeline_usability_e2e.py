"""Backend unit and real-backend Playwright E2E tests for Slice F-5 timeline usability."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.orchestration.projects.onboarded_project_registry import register_onboarded_project
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.policy.trace.trace_unified_helpers import _owner_lane_label
from synodx.telemetry.trace.trace_lane_registry import build_trace_timeline
from synodx.policy.trace.trace_unified_dto import project_unified_trace_timeline

_REQUIRE_PLAYWRIGHT = os.environ.get("COOP_REQUIRE_PLAYWRIGHT") == "1"
_PLAYWRIGHT_IMPORT_ERROR: Exception | None = None
try:
    from playwright.sync_api import sync_playwright
except (ImportError, ModuleNotFoundError) as exc:  # pragma: no cover - optional dependency
    sync_playwright = None
    _PLAYWRIGHT_IMPORT_ERROR = exc

_PROJECT_ID = "proj-a"
_PROJECT_A = "proj-alpha"
_SESSION_TOKEN = "f5-timeline-e2e-token"
_ENV_KEYS = (
    "SYNODX_NO_BROWSER", "SYNODX_WATCHDOG_TELEMETRY_PATH",
    "SYNODX_DASHBOARD_SERVICE_PATH", "SYNODX_DASHBOARD_UI",
)


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _fresh_root(base: Path, name: str) -> Path:
    root = base / name
    (root / ".git").mkdir(parents=True, exist_ok=True)
    resolve_project_runtime_dir(root).mkdir(parents=True, exist_ok=True)
    return root


def _write_telemetry(root: Path, records: list[dict]) -> None:
    runtime = resolve_project_runtime_dir(root)
    runtime.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(record, ensure_ascii=False) for record in records]
    (runtime / "dispatch-telemetry.jsonl").write_text(
        "\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _telemetry_record(dispatch_id: str, *, ts_ms: int, duration_ms: int,
                      role: str = "EXEC-E2", **extra) -> dict:
    record = {
        "dispatch_id": dispatch_id, "attempt_index": 1, "pool": "pool-a",
        "model": "model-a", "role": role, "ok": True, "project_id": _PROJECT_ID,
        "wp_id": "WP-A", "ts_ms": ts_ms, "duration_ms": duration_ms,
    }
    record.update(extra)
    return record


def _stages_topology(project_id: str = _PROJECT_ID) -> dict:
    return {
        "schema": "project-swimlane-topology/1", "project_id": project_id,
        "topology_source": "explicit_workflow_file",
        "nodes": [
            {"id": "docs", "lane_id": "docs", "label": "docs", "status": "done"},
            {"id": "frontend", "lane_id": "frontend", "label": "frontend", "status": "doing"},
        ],
        "edges": [{"id": "e-docs-frontend", "from": "docs", "to": "frontend"}],
    }


class TestF5UntimedProjectStagesAndLaneLabels(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_untimed_project_stages_preserved_and_unified_projection(self):
        root = _fresh_root(self.base, "stages")
        _write_telemetry(root, [
            _telemetry_record("d-exec", ts_ms=1_000_000, duration_ms=120_000),
            _telemetry_record("d-review", role="REVIEW-1", ts_ms=2_000_000, duration_ms=60_000),
        ])
        detail = build_trace_timeline(root, project_id=_PROJECT_ID, topology=_stages_topology())
        self.assertEqual(detail["schema"], "synodx-trace-timeline/1")
        self.assertEqual(detail["diagnostics"]["project_stages"]["corrupt"], 0)
        raw_stages = {span["span_id"]: span for span in detail["spans"] if span.get("source_kind") == "project_stage"}
        self.assertEqual(set(raw_stages), {"docs", "frontend"})
        for stage_id, span in raw_stages.items():
            self.assertIs(span.get("ts_missing"), True, stage_id)

        owner = project_unified_trace_timeline(detail, project_id=_PROJECT_ID)
        viewer = project_unified_trace_timeline(detail, project_id=_PROJECT_ID, viewer=True)
        self.assertEqual(owner["schema"], "synodx-trace-unified/2")
        self.assertEqual(viewer["schema"], "synodx-trace-unified/2")
        owner_spans = {span["span_id"]: span for span in owner["spans"]}
        for stage_id in ("docs", "frontend"):
            self.assertIsNone(owner_spans[stage_id]["ts_ms"], stage_id)
        self.assertEqual(owner_spans["docs"]["semantic_title"], "项目阶段 · docs")
        self.assertEqual(owner_spans["frontend"]["semantic_title"], "项目阶段 · frontend")
        untimed_viewer = [span for span in viewer["spans"] if span["ts_ms"] is None]
        self.assertEqual(len(untimed_viewer), 2)
        self.assertTrue(all(span["semantic_title"] == "项目阶段 · 推进" for span in untimed_viewer))
        viewer_dump = json.dumps(viewer, ensure_ascii=False)
        self.assertNotIn("docs", viewer_dump)
        self.assertNotIn("frontend", viewer_dump)
        expected_bounds = {"start_ms": 1_000_000.0, "end_ms": 2_060_000.0, "duration_ms": 1_060_000.0}
        for view in (owner, viewer):
            self.assertEqual(view["time_bounds"], expected_bounds)
        owner_flows = [flow for flow in owner["flows"]
                       if {flow["from_span_id"], flow["to_span_id"]} & {"docs", "frontend"}]
        self.assertTrue(owner_flows)
        self.assertTrue(all(flow["unresolved_endpoint"] is True for flow in owner_flows))
        self.assertTrue(viewer["flows"])
        self.assertTrue(all(flow["unresolved_endpoint"] is True for flow in viewer["flows"]))

    def test_explicit_zero_ts_project_stage_preserved_without_ts_missing(self):
        topology = {
            "schema": "project-swimlane-topology/1", "project_id": _PROJECT_ID,
            "topology_source": "explicit_workflow_file", "edges": [],
            "nodes": [{"id": "zero-stage", "lane_id": "zero", "label": "zero-stage",
                       "status": "done", "ts_ms": 0}],
        }
        detail = build_trace_timeline(
            _fresh_root(self.base, "zero-ts"), project_id=_PROJECT_ID, topology=topology)
        raw = next(span for span in detail["spans"]
                   if span.get("source_kind") == "project_stage")
        self.assertEqual((raw["span_id"], raw["ts_ms"]), ("zero-stage", 0))
        self.assertNotIn("ts_missing", raw)
        unified = project_unified_trace_timeline(detail, project_id=_PROJECT_ID)
        projected = next(span for span in unified["spans"] if span.get("span_id") == "zero-stage")
        self.assertEqual(projected["ts_ms"], 0)

    def test_owner_lane_label_prefers_chinese_and_viewer_whitelist(self):
        cases = (
            ({"track_id": "cli_dispatch:exec", "label": "CLI Execution", "display_label": "开发实现"}, "开发实现"),
            ({"track_id": "cli_dispatch:review", "label": "CLI Review", "display_label": "代码评审"}, "代码评审"),
            ({"track_id": "project_stages", "label": "Project Stages", "display_label": "项目阶段"}, "项目阶段"),
        )
        for track, expected in cases:
            with self.subTest(track=track["track_id"]):
                self.assertEqual(_owner_lane_label(track, "执行泳道"), expected)
                self.assertEqual(_owner_lane_label(track, None), expected)
        tracks = [
            {"track_id": "cli_dispatch:exec", "label": "CLI Execution",
             "display_label": "开发实现", "plugin_id": "p", "kind": "source"},
            {"track_id": "cli_dispatch:review", "label": "CLI Review",
             "display_label": "代码评审", "plugin_id": "p", "kind": "source"},
            {"track_id": "project_stages", "label": "Project Stages",
             "display_label": "项目阶段", "plugin_id": "p", "kind": "source"},
            {"track_id": "cli_dispatch:advisory", "label": "CLI Advisory",
             "display_label": "自定义敏感泳道", "plugin_id": "p", "kind": "source"},
        ]
        spans = [{"span_id": "docs", "track_id": "project_stages", "source_kind": "project_stage",
                  "label": "docs", "status": "ok", "ts_ms": 0, "ts_missing": True}]
        payload = {"schema": "synodx-trace-timeline/1", "project_id": _PROJECT_ID,
                   "tracks": tracks, "spans": spans, "flows": []}
        owner = project_unified_trace_timeline(payload, project_id=_PROJECT_ID)
        viewer = project_unified_trace_timeline(payload, project_id=_PROJECT_ID, viewer=True)
        owner_labels = {lane["lane_label"] for stage in owner["stage_tracks"] for lane in stage["lanes"]}
        self.assertEqual(owner_labels, {"开发实现", "代码评审", "项目阶段", "自定义敏感泳道"})
        viewer_labels = {lane["lane_label"] for stage in viewer["stage_tracks"] for lane in stage["lanes"]}
        self.assertEqual(viewer_labels, {"开发实现", "代码评审", "项目阶段", "顾问席（0 票权）"})
        viewer_dump = json.dumps(viewer, ensure_ascii=False)
        for forbidden in ("自定义敏感泳道", "CLI Execution", "CLI Review", "Project Stages"):
            self.assertNotIn(forbidden, viewer_dump)


def _prepare_e2e_root(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / ".git").mkdir(parents=True, exist_ok=True)
    resolve_project_runtime_dir(root).mkdir(parents=True, exist_ok=True)
    _write_json(root / "coordination" / "project-workflow.json", {
        "schema": "project-business-workflow/1",
        "swimlanes": [{"id": "docs", "label": "docs"}, {"id": "frontend", "label": "frontend"}],
        "workflow_stages": [
            {"id": "docs", "lane_id": "docs", "title": "docs", "status": "done", "kind": "backend", "depends_on": []},
            {"id": "frontend", "lane_id": "frontend", "title": "frontend", "status": "done", "kind": "frontend", "depends_on": ["docs"]},
        ],
    })


def _seed_e2e_task(root: Path) -> None:
    _prepare_e2e_root(root)
    req_dir = root / "coordination" / "requests" / "req-f5"
    _write_json(req_dir / "receipt-0.json", {"dispatch_id": "d-exec"})
    _write_json(req_dir / "dispatch-manifest.json", {
        "schema": "dispatch-governance-manifest/1", "project_id": _PROJECT_A,
        "slice_id": "slice-f5", "run_id": "run-f5",
        "title": "F5 时间线可用性验收", "effective_policy_digest": "d" * 64,
        "commits": [{"wp_id": "WP-A", "commit": "a" * 40, "receipt_path": "receipt-0.json"}],
        "work_packages": {"WP-A": {"audit_seats": [{
            "role": "REVIEW-1", "blind": False, "audit_receipt_path": "audit-a.json"}]}},
    })
    _write_json(req_dir / "audit-a.json", {
        "schema": "wp-audit-receipt/1", "slice_id": "slice-f5", "wp_id": "WP-A",
        "effective_policy_digest": "d" * 64, "code_anchor_commit": "a" * 40,
        "verdict": "PASS", "dispatch_id": "d-review",
        "seat": {"role": "REVIEW-1", "pool": "pool-a", "model_id": "model-a"},
    })
    common = {"project_id": _PROJECT_A, "slice_id": "slice-f5", "run_id": "run-f5"}
    _write_telemetry(root, [
        _telemetry_record("d-exec", ts_ms=1_000_000, duration_ms=120_000,
                          wp_title="实现层 · F5 时间线可用性", **common),
        _telemetry_record("d-review", role="REVIEW-1", ts_ms=3_000_000, duration_ms=60_000,
                          wp_title="评审层 · F5 时间线可用性", **common),
    ])


class _F5SandboxServerMixin:
    def _init_sandbox(self) -> None:
        self._saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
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
        _write_json(self.cfg_a, {"schema": "project-coop-config/1",
                                 "project_id": _PROJECT_A, "mode": "active"})
        self.registry_path = self.sandbox / "registry.json"
        register_onboarded_project(_PROJECT_A, self.root_a, self.cfg_a, "active", 0,
                                   registry_path=self.registry_path)
        self.server = None
        self.thread = None

    def _start_server(self) -> str:
        self.server, _token = make_dashboard_server(
            self.root_a, port=0, global_config_path=self.global_path,
            project_config_path=self.cfg_a, registry_path=self.registry_path,
            session_token=_SESSION_TOKEN, device_ledger_path=self.sandbox / "devices.json",
        )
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


class TestF5TimelineUsabilityPlaywrightE2E(unittest.TestCase, _F5SandboxServerMixin):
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
        self._init_sandbox()
        self.base = self._start_server()

    def tearDown(self) -> None:
        self._cleanup_sandbox()

    def _new_page(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 900})
        page = ctx.new_page()
        page.set_default_timeout(20000)
        self.addCleanup(ctx.close)
        return page

    def _monitors(self, page) -> dict:
        mon = {"console": [], "pageerror": [], "external": [], "responses": []}
        page.on("console", lambda m: mon["console"].append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: mon["pageerror"].append(str(e)))
        page.on("request", lambda r: mon["external"].append(r.url)
                if r.url.startswith(("http://", "https://"))
                and not r.url.startswith(self.base) else None)
        page.on("response", lambda r: mon["responses"].append({
            "path": urlsplit(r.url).path, "status": r.status,
        }) if "/api/v1/" in r.url else None)
        return mon

    def _assert_clean(self, mon: dict) -> None:
        self.assertEqual(mon["external"], [], f"external requests: {mon['external']}")
        self.assertEqual(mon["console"], [], f"console errors: {mon['console']}")
        self.assertEqual(mon["pageerror"], [], f"page errors: {mon['pageerror']}")
        bad = [item for item in mon["responses"] if item["status"] >= 400]
        self.assertEqual(bad, [], f"http >= 400 responses: {bad}")

    def _open_flow(self, page) -> None:
        page.goto(self.base + "/?project=" + _PROJECT_A, wait_until="domcontentloaded")
        page.click('[data-testid="f0-nav-flow"]')
        page.wait_for_selector('[data-testid="f1-trace-canvas"]', state="visible")
        page.wait_for_selector('[data-testid="f1-untimed-strip"]', state="visible")
        page.wait_for_function(
            "() => document.querySelectorAll('[data-testid=\"f1-task-item\"]').length >= 1")

    @staticmethod
    def _wait_until(page, predicate, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            page.wait_for_timeout(50)
        return bool(predicate())

    @staticmethod
    def _width(page, testid: str) -> float:
        return page.evaluate(
            "(id) => { const el = document.querySelector('[data-testid=\"' + id + '\"]');"
            " return el ? el.getBoundingClientRect().width : 0; }", testid)

    def _assert_tree_baseline(self, page) -> None:
        tree = page.locator('[data-testid="f1-track-tree"]')
        tree.wait_for(state="visible")
        self.assertEqual(tree.get_attribute("data-collapsed"), "false")
        width = self._width(page, "f1-track-tree")
        self.assertTrue(0 < width <= 140, width)
        tree_text = tree.inner_text()
        self.assertTrue("开发实现" in tree_text and "代码评审" in tree_text)
        for hidden in ("项目阶段", "docs", "frontend"):
            self.assertNotIn(hidden, tree_text)
        self.assertEqual(page.locator('[data-testid="f1-stage-toggle"]').count(), 2)
        page.wait_for_function("() => document.querySelector('[data-testid=\"f4-timeline-compact-toggle\"]')?.getAttribute('aria-pressed') === 'true'")
        content = page.content()
        self.assertFalse("CLI Execution" in content or "Project Stages" in content)
        strip_text = page.locator('[data-testid="f1-untimed-strip"]').inner_text()
        self.assertTrue("项目阶段 · docs" in strip_text and "项目阶段 · frontend" in strip_text)

    def _assert_toggle_empty_lanes(self, page) -> None:
        toggle = page.locator('[data-testid="f5-toggle-empty-lanes"]')
        toggle.wait_for(state="visible")
        self.assertEqual(toggle.get_attribute("aria-pressed"), "false")
        self.assertRegex(toggle.inner_text().strip(), r"^显示空泳道 \(\d+\)$")
        toggle.click()
        page.wait_for_function("() => document.querySelector('[data-testid=\"f5-toggle-empty-lanes\"]')?.getAttribute('aria-pressed') === 'true'")
        self.assertIn("隐藏空泳道", toggle.inner_text())
        page.wait_for_function("() => (document.querySelector('[data-testid=\"f1-track-tree\"]')?.textContent || '').includes('项目阶段')")
        toggle.click()
        page.wait_for_function("() => document.querySelector('[data-testid=\"f5-toggle-empty-lanes\"]')?.getAttribute('aria-pressed') === 'false'")
        self.assertRegex(toggle.inner_text().strip(), r"^显示空泳道 \(\d+\)$")
        page.wait_for_function("() => !(document.querySelector('[data-testid=\"f1-track-tree\"]')?.textContent || '').includes('项目阶段')")

    def _assert_zoom(self, page) -> None:
        zoom = page.locator('[data-testid="f5-zoom-level"]')
        zoom.wait_for(state="visible")
        self.assertEqual(zoom.inner_text().strip(), "100%")
        page.click('[data-testid="f1-zoom-in"]')
        page.wait_for_function("() => parseInt(document.querySelector('[data-testid=\"f5-zoom-level\"]')?.textContent || '0', 10) > 100")
        self.assertGreater(int(zoom.inner_text().strip().rstrip("%")), 100)

    def _assert_track_tree_collapse_expands_canvas(self, page) -> None:
        canvas_before = self._width(page, "f1-trace-canvas")
        self.assertGreater(canvas_before, 0)
        page.click('[data-testid="f5-track-tree-toggle"]')
        page.wait_for_function("() => document.querySelector('[data-testid=\"f1-track-tree\"]')?.getAttribute('data-collapsed') === 'true'")
        self.assertTrue(self._wait_until(
            page, lambda: 0 < self._width(page, "f1-track-tree") <= 36
            and self._width(page, "f1-trace-canvas") >= canvas_before + 80),
            "collapsed tree/canvas width expectation not met")
        page.click('[data-testid="f5-track-tree-toggle"]')
        page.wait_for_function("() => document.querySelector('[data-testid=\"f1-track-tree\"]')?.getAttribute('data-collapsed') === 'false'")
        self.assertTrue(self._wait_until(
            page, lambda: 0 < self._width(page, "f1-track-tree") <= 140
            and abs(self._width(page, "f1-trace-canvas") - canvas_before) <= 4))

    def _assert_focus_latest_and_project_scope(self, page) -> None:
        expected_key = page.locator('[data-testid="f1-task-item"]').first.get_attribute("data-task-key")
        self.assertTrue(expected_key)
        with page.expect_response(lambda r: "/api/v1/trace/timeline" in r.url
                                  and "task_key=" in r.url and r.status == 200):
            page.click('[data-testid="f5-focus-latest-task"]')
        page.wait_for_function("() => Boolean(new URLSearchParams(window.location.search).get('trace_task'))")
        task_key = page.evaluate("new URLSearchParams(window.location.search).get('trace_task')")
        self.assertEqual(task_key, expected_key)
        with page.expect_response(lambda r: "/api/v1/trace/timeline" in r.url
                                  and "task_key=" not in r.url and r.status == 200):
            page.click('[data-testid="f1-scope-project"]')
        page.wait_for_function("() => !new URLSearchParams(window.location.search).get('trace_task') && !new URLSearchParams(window.location.search).get('trace_run')")
        page.wait_for_selector('[data-testid="f1-untimed-strip"]', state="visible")

    def _assert_task_panel_toggle(self, page) -> None:
        toggle = page.locator('[data-testid="f5-task-panel-toggle"]')
        toggle.wait_for(state="visible")
        self.assertEqual(toggle.get_attribute("aria-expanded"), "true")
        self.assertGreaterEqual(page.locator('[data-testid="f1-task-item"]').count(), 1)
        toggle.click()
        page.wait_for_function("() => document.querySelector('[data-testid=\"f5-task-panel-toggle\"]')?.getAttribute('aria-expanded') === 'false'")
        self.assertEqual(page.locator('[data-testid="f1-task-item"]').count(), 0)
        toggle.click()
        page.wait_for_function("() => document.querySelector('[data-testid=\"f5-task-panel-toggle\"]')?.getAttribute('aria-expanded') === 'true'")
        page.wait_for_function("() => document.querySelectorAll('[data-testid=\"f1-task-item\"]').length >= 1")

    def test_timeline_usability_controls_real_backend(self) -> None:
        _seed_e2e_task(self.root_a)
        page = self._new_page()
        mon = self._monitors(page)
        self._open_flow(page)
        self._assert_tree_baseline(page)
        self._assert_toggle_empty_lanes(page)
        self._assert_zoom(page)
        self._assert_track_tree_collapse_expands_canvas(page)
        self._assert_focus_latest_and_project_scope(page)
        self._assert_task_panel_toggle(page)
        self._assert_clean(mon)


if __name__ == "__main__":
    unittest.main()
