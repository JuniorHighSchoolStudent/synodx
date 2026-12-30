"""Backend contract and real-backend Playwright E2E tests for Slice F-6."""
from __future__ import annotations

import json, os, re, tempfile, threading, time, unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.orchestration.projects.onboarded_project_registry import register_onboarded_project
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.orchestration.plan_review.plan_cross_review_engine import finalize_plan_review, freeze_plan_candidate, seal_r1_and_start_r2, start_blind_round1, submit_r1_review
from synodx.policy.trace.trace_timeline_contract import redact_trace_timeline_for_viewer
from synodx.policy.trace.trace_unified_dto import project_unified_trace_timeline, resolve_semantic_title

_REQUIRE_PLAYWRIGHT = os.environ.get("COOP_REQUIRE_PLAYWRIGHT") == "1"
_PLAYWRIGHT_IMPORT_ERROR: Exception | None = None
try:
    from playwright.sync_api import sync_playwright
except (ImportError, ModuleNotFoundError) as exc:  # pragma: no cover
    sync_playwright, _PLAYWRIGHT_IMPORT_ERROR = None, exc

_PROJECT_A, _SESSION_TOKEN = "proj-alpha", "f6-latest-flows-inspector-drag-token"
_ENV_KEYS = ("SYNODX_NO_BROWSER", "SYNODX_WATCHDOG_TELEMETRY_PATH", "SYNODX_DASHBOARD_SERVICE_PATH", "SYNODX_DASHBOARD_UI")
_BASE_SEC = 1_800_000_000
_BASE_MS = _BASE_SEC * 1000
_SLICE_ID, _SLICE_TITLE = "slice-f6", "F6 最新流向与详情抽屉"
_EXEC_TITLE = "实现层 · 跨度拖拽与详情抽屉"
_REVIEW_TITLE = "评审层 · 核查流向与拖拽交互"
_TASK_SUMMARY = "实现原生拖拽缩放、平移与丰富 Span 详情抽屉。"
_PLAN_ID, _PLAN_SHA, _BASE_COMMIT, _ANCHOR, _POLICY = "plan-f6", "a" * 64, "b" * 40, "c" * 40, "p" * 64


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _seed_plan_review(req: Path) -> None:
    ledger, receipt = req / "plan-review-ledger.json", req / "plan-approval-receipt.json"
    seats = ["REVIEW-1", "REVIEW-2", "SUP-1"]
    freeze_plan_candidate(
        ledger, plan_id=_PLAN_ID, plan_sha256=_PLAN_SHA, base_commit=_BASE_COMMIT,
        goal_digest="d" * 64, acceptance_criteria=["all required gates pass"],
        required_seats=seats, tainted_families=["author-family"],
        non_goals=["unrelated refactor"], cross_review_mode="on_disagreement", now_ts=_BASE_SEC)
    start_blind_round1(ledger, plan_id=_PLAN_ID, now_ts=_BASE_SEC + 1)
    for index, seat in enumerate(seats):
        submit_r1_review(ledger, plan_id=_PLAN_ID, now_ts=_BASE_SEC + 2 + index, submission={
            "seat": seat, "origin_family": f"family-{index + 1}",
            "actor_id": f"actor-{seat.lower()}", "capability_tier": "tier_s1",
            "plan_sha256": _PLAN_SHA, "verdict": "PASS", "findings": []})
    seal_r1_and_start_r2(ledger, plan_id=_PLAN_ID, now_ts=_BASE_SEC + 6)
    finalize_plan_review(ledger, plan_id=_PLAN_ID, receipt_path=receipt, now_ts=_BASE_SEC + 10)


def _decision(decision_id, role_slot, pool, tier, family, rejected) -> dict:
    return {"schema": "scheduling-evidence/1", "decision_id": decision_id,
            "role_slot": role_slot, "policy_basis": {"cost_balance_mode": "free_first_weighted"},
            "selected": {"pool_id": pool, "tier": tier, "origin_family": family},
            "family_isolation_basis": {"disjoint_proven": True},
            "reason_code": "free_first_weighted_selected", "rejected_summary": rejected}


def _telemetry_record(dispatch_id, *, ts_ms, duration_ms, role, pool, model,
                      wp_title, task_summary, token_usage, **extra) -> dict:
    record = {
        "dispatch_id": dispatch_id, "attempt_index": 1, "pool": pool, "model": model,
        "role": role, "ok": True, "project_id": _PROJECT_A, "slice_id": _SLICE_ID,
        "wp_id": "WP-A", "run_id": "run-f6", "ts_ms": ts_ms, "duration_ms": duration_ms,
        "slice_title": _SLICE_TITLE, "wp_title": wp_title, "task_summary": task_summary,
        "token_usage": {"schema": "runtime-token-usage/1", "usage_source": "runtime_reported",
                        **token_usage},
        "cost_estimate": {"schema": "cost-estimate/1", "usage_source": "runtime_reported",
                          "cost_source": "pricing_table", "cost_usd": 0.12}}
    record.update(extra)
    return record


def _seed_f6_flow(root: Path) -> dict:
    (root / ".git").mkdir(parents=True, exist_ok=True)
    _write_json(root / "coordination" / "project-workflow.json", {
        "schema": "project-business-workflow/1", "swimlanes": [], "workflow_stages": []})
    runtime = resolve_project_runtime_dir(root)
    runtime.mkdir(parents=True, exist_ok=True)
    req = root / "coordination" / "requests" / "req-f6"
    req.mkdir(parents=True, exist_ok=True)
    _seed_plan_review(req)
    _write_json(req / "exec-receipt.json", {"dispatch_id": "d-exec-f6"})
    _write_json(req / "audit-f6.json", {
        "schema": "wp-audit-receipt/1", "slice_id": _SLICE_ID, "wp_id": "WP-A",
        "effective_policy_digest": _POLICY, "code_anchor_commit": _ANCHOR,
        "verdict": "PASS", "dispatch_id": "d-review-f6",
        "seat": {"role": "REVIEW-1", "pool": "pool-review", "model_id": "model-review"}})
    _write_json(req / "dispatch-manifest.json", {
        "schema": "dispatch-governance-manifest/1", "project_id": _PROJECT_A,
        "slice_id": _SLICE_ID, "run_id": "run-f6", "title": "F6 最新流向与详情抽屉验收",
        "plan_id": _PLAN_ID, "plan_sha256": _PLAN_SHA, "base_commit": _BASE_COMMIT,
        "plan_ledger_path": "plan-review-ledger.json",
        "plan_approval_receipt_path": "plan-approval-receipt.json", "effective_policy_digest": _POLICY,
        "commits": [{"wp_id": "WP-A", "commit": _ANCHOR, "receipt_path": "exec-receipt.json"}],
        "work_packages": {"WP-A": {"audit_seats": [{
            "role": "REVIEW-1", "blind": False, "audit_receipt_path": "audit-f6.json"}]}}})
    exec_record = _telemetry_record(
        "d-exec-f6", ts_ms=_BASE_MS + 30_000, duration_ms=120_000, role="EXEC-E2",
        pool="pool-exec", model="model-exec", wp_title=_EXEC_TITLE, task_summary=_TASK_SUMMARY,
        token_usage={"input_tokens": 1200, "cached_input_tokens": 200, "output_tokens": 300,
                     "reasoning_tokens": 100, "total_tokens": 1800},
        plan_id=_PLAN_ID, plan_anchor_digest=_PLAN_SHA,
        scheduling_decision=_decision("dec-f6-exec", "EXEC-E2", "pool-exec", "tier_e2",
            "family-exec", [{"reason_code": "pool_gate_disabled", "count": 2}, {"reason_code": "cooldown_active", "count": 1}]))
    review_record = _telemetry_record(
        "d-review-f6", ts_ms=_BASE_MS + 1_150_000, duration_ms=60_000, role="REVIEW-1",
        pool="pool-review", model="model-review", wp_title=_REVIEW_TITLE,
        task_summary="核查拖拽缩放、平移及详情抽屉交互。",
        token_usage={"input_tokens": 600, "cached_input_tokens": 50, "output_tokens": 150,
                     "reasoning_tokens": 20, "total_tokens": 770},
        scheduling_decision=_decision("dec-f6-rev", "REVIEW-1", "pool-review", "tier_s1",
            "family-review", [{"reason_code": "tainted_origin_family", "count": 1}]))
    lines = [json.dumps(record, ensure_ascii=False) for record in (exec_record, review_record)]
    (runtime / "dispatch-telemetry.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"exec": exec_record, "review": review_record}


def _opener():
    return build_opener(ProxyHandler({}))


class _SandboxServerMixin:
    def setUp(self) -> None:
        self._saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.sandbox = Path(self._tmp.name)
        os.environ.update({
            "SYNODX_NO_BROWSER": "1",
            "SYNODX_WATCHDOG_TELEMETRY_PATH": str(self.sandbox / "watchdog.json"),
            "SYNODX_DASHBOARD_SERVICE_PATH": str(self.sandbox / "service.json")})
        os.environ.pop("SYNODX_DASHBOARD_UI", None)
        _write_json(self.sandbox / "global.json", {"schema": "user-global-config/1"})
        self.root_a = self.sandbox / _PROJECT_A
        self.cfg_a = self.root_a / "coordination" / "project-config.json"
        _write_json(self.cfg_a, {"schema": "project-coop-config/1",
                                 "project_id": _PROJECT_A, "mode": "active"})
        self.registry_path = self.sandbox / "registry.json"
        register_onboarded_project(_PROJECT_A, self.root_a, self.cfg_a, "active", 0,
                                   registry_path=self.registry_path)
        self.server, self.thread, self.token = None, None, _SESSION_TOKEN
        _seed_f6_flow(self.root_a)
        self.base = self._start_server()

    def tearDown(self) -> None:
        server, self.server = self.server, None
        if server is not None:
            server.shutdown()
            server.server_close()
            if self.thread is not None:
                self.thread.join(timeout=5)
                self.thread = None
        self._tmp.cleanup()
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _start_server(self) -> str:
        self.server, self.token = make_dashboard_server(
            self.root_a, port=0, global_config_path=self.sandbox / "global.json",
            project_config_path=self.cfg_a, registry_path=self.registry_path,
            session_token=_SESSION_TOKEN, device_ledger_path=self.sandbox / "devices.json")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return f"http://127.0.0.1:{self.server.server_port}"

    def _http_get(self, path: str, *, token: str | None = None):
        request = Request(self.base + path, headers={"X-Synodx-Session-Token": token or self.token})
        try:
            with _opener().open(request, timeout=20) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))


class TestF6OrderAndContextContract(_SandboxServerMixin, unittest.TestCase):
    def _timeline(self, query: str):
        return self._http_get(
            f"/api/v1/trace/timeline?format=unified&project={_PROJECT_A}{query}")

    def test_timeline_order_default_latest_asc_aliases_and_invalid(self) -> None:
        status, latest = self._timeline("")
        self.assertEqual(status, 200, latest)
        self.assertEqual(latest["schema"], "synodx-trace-unified/2")
        status, explicit_latest = self._timeline("&order=latest")
        self.assertEqual(status, 200, explicit_latest)
        latest_ids = [span["span_id"] for span in latest["spans"]]
        self.assertEqual(latest_ids, [span["span_id"] for span in explicit_latest["spans"]])
        self.assertGreaterEqual(len(latest_ids), 6)
        self.assertEqual(latest["spans"][0]["span_id"], "dispatch:d-review-f6:1")
        self.assertEqual(latest["spans"][0]["ts_ms"],
                         max(span["ts_ms"] for span in latest["spans"]))
        status_asc, asc = self._timeline("&order=asc")
        status_chrono, chrono = self._timeline("&order=chronological")
        self.assertEqual((status_asc, status_chrono), (200, 200))
        asc_ids = [span["span_id"] for span in asc["spans"]]
        self.assertEqual(asc_ids, [span["span_id"] for span in chrono["spans"]])
        self.assertNotEqual(asc_ids, latest_ids)
        self.assertEqual(asc_ids[0], "plan:plan-f6")
        asc_times = [span["ts_ms"] for span in asc["spans"]]
        self.assertEqual(asc_times, sorted(asc_times))
        self.assertLess(asc_times[0], latest["spans"][0]["ts_ms"])
        self.assertTrue(latest.get("flows") and asc.get("flows"))
        status_bad, body = self._timeline("&order=sideways")
        self.assertEqual(status_bad, 400, body)
        self.assertIs(body.get("ok"), False)
        self.assertEqual(body["error"]["code"], "invalid_trace_query")

    def test_markdown_title_owner_and_viewer_context_contract(self) -> None:
        self.assertEqual(resolve_semantic_title(
            {"wp_title": "**前端画布改造**： 1. usePerfettoViewport.ts 细节"}),
            "前端画布改造")
        values = {"slice": "slice-f6-secret", "wp": "WP-F6-SECRET",
                  "slice_title": "前端画布改造验收", "wp_title": "实现层 · 跨度拖拽与详情抽屉",
                  "task_title": "任务标题-秘密", "summary": "实现跨度拖拽与详情抽屉。",
                  "verdict": "PASS", "task_key": "req-f6:slice-f6", "run_version": "run-f6",
                  "display": "实现层 · 跨度拖拽与详情抽屉"}
        span = {"span_id": "dispatch:d-exec-f6:1", "track_id": "cli_dispatch:exec",
                "source_kind": "cli_dispatch", "source_record_id": "d-exec-f6",
                "label": "EXEC model", "status": "ok", "ts_ms": 1000, "duration_ms": 100}
        span.update({"slice_id": values["slice"], "wp_id": values["wp"],
                     "slice_title": values["slice_title"], "wp_title": values["wp_title"],
                     "task_title": values["task_title"], "task_summary": values["summary"],
                     "verdict": values["verdict"], "task_key": values["task_key"],
                     "run_version": values["run_version"], "display_title": values["display"]})
        raw = {"project_id": _PROJECT_A, "projection_revision": "rev-f6",
               "tracks": [{"track_id": "cli_dispatch:exec", "label": "CLI Execution",
                           "display_label": "开发实现"}], "spans": [span], "flows": []}
        owner = project_unified_trace_timeline(raw, project_id=_PROJECT_A, viewer=False)
        owner_span = owner["spans"][0]
        self.assertEqual(owner_span["subtitle"], f'{values["slice_title"]} · {values["wp"]}')
        context = owner_span["task_context"]
        self.assertIsInstance(context, dict)
        for key, expected in (("slice_title", values["slice_title"]), ("wp_id", values["wp"]),
                              ("task_summary", values["summary"]),
                              ("verdict", values["verdict"]), ("task_key", values["task_key"]),
                              ("run_version", values["run_version"])):
            self.assertEqual(context.get(key), expected, key)
        viewer = project_unified_trace_timeline(
            redact_trace_timeline_for_viewer(raw), project_id=_PROJECT_A, viewer=True)
        viewer_span = viewer["spans"][0]
        self.assertIsNone(viewer_span["subtitle"])
        self.assertIsNone(viewer_span["task_context"])
        dump = json.dumps(viewer, ensure_ascii=False)
        for leaked in (*values.values(), "d-exec-f6"):
            self.assertNotIn(leaked, dump, f"viewer leaked {leaked}")


class TestF6InspectorAndDragPlaywrightE2E(_SandboxServerMixin, unittest.TestCase):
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
            raise (AssertionError(message) if _REQUIRE_PLAYWRIGHT else unittest.SkipTest(message))
        cls.browser = cls._playwright.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls) -> None:
        browser = getattr(cls, "browser", None)
        if browser is not None:
            browser.close()
        playwright = getattr(cls, "_playwright", None)
        if playwright is not None:
            playwright.stop()

    def _new_page(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 900})
        page = ctx.new_page()
        page.set_default_timeout(20000)
        self.addCleanup(ctx.close)
        return page

    def _monitors(self, page) -> dict:
        mon = {"console": [], "pageerror": [], "external": [], "bad_http": []}
        page.on("console", lambda m: mon["console"].append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: mon["pageerror"].append(str(e)))
        page.on("request", lambda r: mon["external"].append(r.url)
                if r.url.startswith(("http://", "https://"))
                and not r.url.startswith(self.base) else None)
        page.on("response", lambda r: mon["bad_http"].append({
            "path": urlsplit(r.url).path, "status": r.status}) if r.status >= 400 else None)
        return mon

    def _assert_clean(self, mon: dict) -> None:
        self.assertEqual(mon["external"], [], f"external requests: {mon['external']}")
        self.assertEqual(mon["console"], [], f"console errors: {mon['console']}")
        self.assertEqual(mon["pageerror"], [], f"page errors: {mon['pageerror']}")
        self.assertEqual(mon["bad_http"], [], f"http >= 400 responses: {mon['bad_http']}")

    @staticmethod
    def _wait_until(page, predicate, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            page.wait_for_timeout(50)
        return bool(predicate())

    @staticmethod
    def _zoom(page) -> int:
        return int(page.locator('[data-testid="f5-zoom-level"]').inner_text().strip().rstrip("%"))

    @staticmethod
    def _minimap_left(page) -> float:
        return float(page.evaluate(
            "() => parseFloat(document.querySelector('[data-testid=\"f6-minimap-viewport\"]')"
            "?.style.left || 'NaN')"))

    @staticmethod
    def _drag_coords(page, x1: float, x2: float, y: float) -> None:
        page.mouse.move(x1, y)
        page.mouse.down()
        page.mouse.move(x2, y, steps=10)
        page.mouse.up()

    def _open_flow(self, page) -> dict:
        page.goto(self.base + "/?project=" + _PROJECT_A, wait_until="domcontentloaded")
        with page.expect_response(lambda r: "/api/v1/trace/timeline" in r.url
                                  and "task_key=" not in r.url and r.status == 200) as info:
            page.click('[data-testid="f0-nav-flow"]')
        payload = info.value.json()
        page.wait_for_selector('[data-testid="f1-trace-canvas"]', state="visible")
        page.wait_for_function(
            "() => document.querySelectorAll('[data-testid=\"f1-span-hit\"]').length >= 1")
        return payload

    def _assert_landing(self, page, payload: dict) -> None:
        self.assertEqual(payload["schema"], "synodx-trace-unified/2")
        self.assertGreater(len(payload.get("flows", [])), 0)
        summary = page.evaluate(
            "() => document.querySelector('[data-testid=\"f1-toggle-flows\"]')?.parentElement?.textContent || ''")
        self.assertNotIn("0 条流向", summary)
        self.assertRegex(summary, r"[1-9]\d* 条流向")
        page.wait_for_function(
            "() => document.querySelector('[data-testid=\"f4-timeline-compact-toggle\"]')"
            "?.getAttribute('aria-pressed') === 'true'")
        self.assertIn("紧凑时间轴",
                      page.locator('[data-testid="f4-timeline-compact-toggle"]').inner_text())
        texts = page.locator('[data-testid="f1-span-hit"]').all_inner_texts()
        self.assertGreaterEqual(len(texts), 3)
        self.assertIn(_REVIEW_TITLE, texts[0])
        self.assertIn(_EXEC_TITLE, texts[1])
        for text in texts:
            for forbidden in ("**", "1. usePerfettoViewport", "cli_dispatch", "d-exec-f6", "d-review-f6"):
                self.assertNotIn(forbidden, text)

    def _assert_exec_inspector(self, page) -> None:
        page.locator('[data-testid="f1-span-hit"]').filter(has_text=_EXEC_TITLE).first.click()
        inspector = page.locator('[data-testid="f1-span-inspector"]')
        inspector.wait_for(state="visible")
        summary = page.locator('[data-testid="f6-inspector-summary"]')
        summary.wait_for(state="visible")
        summary_text = summary.inner_text()
        for expected in (_SLICE_TITLE, "WP-A", _EXEC_TITLE, "任务摘要", "实现原生拖拽缩放"):
            self.assertIn(expected, summary_text)
        compact = re.sub(r"\s+", "", inspector.inner_text())
        for expected in ("阶段/泳道：开发执行/开发实现", "开始：", "结束：",
                         "Token与成本", "总计1800", "输入1200", "输出300", "缓存200", "推理100"):
            self.assertIn(expected, compact)
        self.assertNotIn("开始：未知", compact)
        self.assertNotIn("结束：未知", compact)
        rejected = page.locator('[data-testid="f6-rejected-summary"]')
        rejected.wait_for(state="visible")
        rejected_text = re.sub(r"\s+", "", rejected.inner_text())
        for expected in ("源池门禁停用", "×2", "冷却中"):
            self.assertIn(expected, rejected_text)

    def _assert_drag_zoom(self, page) -> None:
        zoom = page.locator('[data-testid="f5-zoom-level"]')
        zoom.wait_for(state="visible")
        self.assertEqual(zoom.inner_text().strip(), "100%")
        canvas = page.locator('[data-testid="f1-trace-canvas"]')
        canvas.scroll_into_view_if_needed()
        box = canvas.bounding_box()
        self.assertIsNotNone(box)
        y = box["y"] + max(20.0, box["height"] * 0.55)
        self._drag_coords(page, box["x"] + box["width"] * 0.20,
                          box["x"] + box["width"] * 0.60, y)
        self.assertTrue(self._wait_until(page, lambda: self._zoom(page) > 100))
        self.assertGreater(self._zoom(page), 100)
        self.assertNotIn("NaN", page.content())

    def _assert_pan_and_minimap(self, page) -> None:
        canvas = page.locator('[data-testid="f1-trace-canvas"]')
        zoom_before, left_before = self._zoom(page), self._minimap_left(page)
        canvas.scroll_into_view_if_needed()
        box = canvas.bounding_box()
        self.assertIsNotNone(box)
        center_x = box["x"] + box["width"] * 0.5
        y = box["y"] + max(20.0, box["height"] * 0.55)
        self._drag_coords(page, center_x, center_x - 90.0, y)
        self.assertTrue(self._wait_until(
            page, lambda: self._minimap_left(page) > left_before + 0.5))
        left_after_pan = self._minimap_left(page)
        self.assertEqual(self._zoom(page), zoom_before)
        page.click('[data-testid="f6-pan-left"]')
        self.assertTrue(self._wait_until(
            page, lambda: self._minimap_left(page) < left_after_pan - 0.2))
        left_after_left = self._minimap_left(page)
        page.click('[data-testid="f6-pan-right"]')
        self.assertTrue(self._wait_until(
            page, lambda: self._minimap_left(page) > left_after_left + 0.2))
        left_after_buttons = self._minimap_left(page)
        viewport = page.locator('[data-testid="f6-minimap-viewport"]')
        viewport.scroll_into_view_if_needed()
        vbox = viewport.bounding_box()
        self.assertIsNotNone(vbox)
        vx, vy = vbox["x"] + vbox["width"] / 2, vbox["y"] + vbox["height"] / 2
        page.mouse.move(vx, vy)
        page.mouse.down()
        page.mouse.move(vx - 150.0, vy, steps=10)
        page.mouse.up()
        self.assertTrue(self._wait_until(
            page, lambda: self._minimap_left(page) < left_after_buttons - 0.5))
        self.assertEqual(self._zoom(page), zoom_before)

    def test_latest_flows_inspector_drag_zoom_pan_and_minimap(self) -> None:
        page = self._new_page()
        mon = self._monitors(page)
        payload = self._open_flow(page)
        self._assert_landing(page, payload)
        self._assert_exec_inspector(page)
        self._assert_drag_zoom(page)
        self._assert_pan_and_minimap(page)
        self._assert_clean(mon)

    def _seed_telemetry_only_project_b(self, now_sec: float) -> None:
        root_b = self.sandbox / "proj-beta"
        cfg_b = root_b / "coordination" / "project-config.json"
        (root_b / ".git").mkdir(parents=True, exist_ok=True)
        _write_json(cfg_b, {"schema": "project-coop-config/1", "project_id": "proj-beta", "mode": "active"})
        register_onboarded_project("proj-beta", root_b, cfg_b, "active", 0, registry_path=self.registry_path)

        req_root = self.root_a / "coordination" / "requests"
        if req_root.exists():
            import shutil
            shutil.rmtree(req_root)
        runtime = resolve_project_runtime_dir(self.root_a)
        base_ms = int((now_sec - 3900) * 1000)
        lines = [
            json.dumps({
                "dispatch_id": "audit-wt-1", "attempt_index": 1, "pool": "pool-review",
                "model": "gpt-6.3-astra", "role": "REVIEW-1", "ok": True,
                "project_id": _PROJECT_A, "slice_id": "WORKING-TREE", "wp_id": "WT-1800000100",
                "ts": now_sec - 3700, "ts_ms": base_ms + 30_000, "duration_ms": 120_000,
            }, ensure_ascii=False),
            json.dumps({
                "dispatch_id": "audit-wt-cancel", "attempt_index": 1, "pool": "pool-adv",
                "model": "carbon", "role": "ADVISORY-1", "semantic_state": "cancelled",
                "project_id": _PROJECT_A, "slice_id": "WORKING-TREE", "wp_id": "WT-1800001800",
                "ts": now_sec - 1800, "ts_ms": base_ms + 1_800_000, "duration_ms": None,
            }, ensure_ascii=False),
            json.dumps({
                "dispatch_id": "audit-wt-2", "attempt_index": 1, "pool": "pool-sup",
                "model": "grok-4.7", "role": "SUP-1", "ok": False, "timed_out": True,
                "project_id": _PROJECT_A, "slice_id": "WORKING-TREE", "wp_id": "WT-1800003600",
                "ts": now_sec - 120, "ts_ms": base_ms + 3_600_000, "duration_ms": 240_000,
            }, ensure_ascii=False),
        ]
        (runtime / "dispatch-telemetry.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

        runtime_b = resolve_project_runtime_dir(root_b)
        runtime_b.mkdir(parents=True, exist_ok=True)
        b_start_ms = int((now_sec + 86_400) * 1000)
        (runtime_b / "dispatch-telemetry.jsonl").write_text("\n".join([
            json.dumps({
                "dispatch_id": "b-1", "attempt_index": 1, "pool": "pool-b",
                "model": "gpt-6.3-astra", "role": "REVIEW-1", "ok": True,
                "project_id": "proj-beta", "slice_id": "WORKING-TREE", "wp_id": "WT-B1",
                "ts": now_sec - 60, "ts_ms": b_start_ms, "duration_ms": 60_000,
            }),
            json.dumps({
                "dispatch_id": "b-2", "attempt_index": 1, "pool": "pool-b",
                "model": "grok-4.7", "role": "SUP-1", "ok": True,
                "project_id": "proj-beta", "slice_id": "WORKING-TREE", "wp_id": "WT-B2",
                "ts": now_sec - 30, "ts_ms": b_start_ms + 1_800_000, "duration_ms": 60_000,
            }),
        ]) + "\n", encoding="utf-8")

    def _assert_viewer_zero_fill_redaction(self) -> None:
        v_page = self._new_page()
        v_mon = self._monitors(v_page)
        def redact_snapshot(route) -> None:
            resp = route.fetch()
            body = resp.json()
            body.pop("slice_task_summary", None)
            body["redacted"] = True
            body["viewer"] = True
            body["cost_summary"] = {"total_count": 3}
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
        v_page.route("**/api/v1/snapshot*", redact_snapshot)
        v_page.goto(self.base + "/?project=" + _PROJECT_A, wait_until="domcontentloaded")
        v_pulse = v_page.locator('[data-testid="f7-workbench-telemetry-pulse"]')
        v_pulse.wait_for(state="visible")
        v_text = v_pulse.inner_text()
        self.assertIn("总计 3 Span", v_text)
        self.assertIn("执行派发：未知 · 跨家族审监：未知", v_text)
        self.assertNotIn("跨家族审监 0 席", v_text)
        self._assert_clean(v_mon)

    def test_telemetry_only_project_workbench_pulse_wave_focus_and_minimap_sparkline(self) -> None:
        # B3 check first: while formal manifest task exists, filtering formal tasks to 0 must NOT switch to waves
        pre_page = self._new_page()
        pre_mon = self._monitors(pre_page)
        self._open_flow(pre_page)
        pre_page.wait_for_selector('[data-testid="f1-task-item"]', state="visible")
        pre_page.fill('[data-testid="f1-task-search"]', "no-such-formal-task-xyz")
        self.assertTrue(self._wait_until(
            pre_page, lambda: pre_page.locator('[data-testid="f1-task-item"]').count() == 0))
        self.assertEqual(pre_page.locator('[data-testid="f7-wave-item"]').count(), 0)
        self.assertNotIn("正式清单任务 0 项", pre_page.locator("main").inner_text())
        self._assert_clean(pre_mon)

        # Set up project B to verify cross-project switch clears zoomed wave focus (B2)
        self._seed_telemetry_only_project_b(time.time())

        page = self._new_page()
        mon = self._monitors(page)
        # Seed stale trace_task/trace_run query params to ensure panorama CTA clears them (B2)
        page.goto(
            self.base + "/?project=" + _PROJECT_A + "&trace_task=stale-k&trace_run=stale-r",
            wait_until="domcontentloaded",
        )
        pulse = page.locator('[data-testid="f7-workbench-telemetry-pulse"]')
        pulse.wait_for(state="visible")
        pulse_text = pulse.inner_text()
        self.assertIn("实时遥测执行与异族审监脉冲", pulse_text)
        self.assertIn("总计 3 Span", pulse_text)
        self.assertIn("跨家族审监 3 席", pulse_text)
        self.assertIn("执行派发 0 席", pulse_text)
        page.click('[data-testid="f7-open-flow-panorama"]')
        page.wait_for_selector('[data-testid="f1-trace-canvas"]', state="visible")
        self.assertFalse(page.evaluate("() => window.location.search.includes('trace_task')"))
        page.wait_for_selector('[data-testid="f7-wave-strip"]', state="visible")
        self.assertEqual(page.locator('[data-testid="f1-task-item"]').count(), 0)
        self.assertEqual(page.locator('[data-testid="f7-wave-item"]').count(), 3)
        # B1 check: cancelled wave with null duration must report 已取消 & 跨度 未知 (never 运行通过 / 0ms)
        cancel_card = page.locator('[data-testid="f7-wave-item"]').filter(has_text="WT-1800001800")
        self.assertIn("已取消", cancel_card.inner_text())
        self.assertIn("跨度 未知", cancel_card.inner_text())
        self.assertNotIn("运行通过", cancel_card.inner_text())
        self.assertGreaterEqual(page.locator('[data-testid="f6-minimap"] svg rect').count(), 3)
        self.assertEqual(self._zoom(page), 100)
        page.click('[data-testid="f5-focus-latest-task"]')
        self.assertTrue(self._wait_until(page, lambda: self._zoom(page) > 100))
        page.wait_for_selector('[data-testid="f1-span-inspector"]', state="visible")
        # B2 check: switching to proj-beta while zoomed on a wave must reset to 100% panoramic fit
        page.select_option('[data-testid="f0-project-switcher"]', "proj-beta")
        self.assertTrue(self._wait_until(
            page, lambda: page.locator('[data-testid="f7-wave-item"]').count() == 2
            and self._zoom(page) == 100))
        self._assert_clean(mon)

        # Viewer zero-fill redaction check: missing slice_task_summary must never invent 0 audit calls
        self._assert_viewer_zero_fill_redaction()


if __name__ == "__main__":
    unittest.main()
