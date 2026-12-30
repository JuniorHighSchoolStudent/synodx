"""Real-backend headless Playwright E2E acceptance for Slice F-3 workbench & tasks."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn
from synodx.orchestration.projects.onboarded_project_registry import register_onboarded_project
from synodx.orchestration.scheduler.owner_intent_gateway import resolve_mobile_sync_dir
from synodx.runtime.paths import resolve_project_runtime_dir

_REQUIRE_PLAYWRIGHT = os.environ.get("COOP_REQUIRE_PLAYWRIGHT") == "1"
_PLAYWRIGHT_IMPORT_ERROR: Exception | None = None
try:
    from playwright.sync_api import sync_playwright
except (ImportError, ModuleNotFoundError) as exc:  # pragma: no cover - optional dependency
    sync_playwright = None
    _PLAYWRIGHT_IMPORT_ERROR = exc

_SESSION_TOKEN = "f3-workbench-tasks-e2e-token"
_PROJECT_A, _PROJECT_B = "proj-alpha", "proj-beta"
_POOL_ID, _MODEL_ID = "pool-seed", "model-seed"
_ENV_KEYS = (
    "SYNODX_NO_BROWSER",
    "SYNODX_WATCHDOG_TELEMETRY_PATH",
    "SYNODX_DASHBOARD_SERVICE_PATH",
    "SYNODX_DASHBOARD_UI",
    "SYNODX_OWNER_ELEVATION_KEY_PATH",
)
_SENSITIVE_PATHS = ("/api/v1/inbox", "/api/v1/voice/intakes", "/api/v1/voice/capabilities")
_TRACE_TASK_TITLE = "工作台联动 · 精确任务时间线验收"
_TRACE_SLICE = "slice-workbench-link"
_TRACE_RUN = "run-workbench-link"
_TRACE_REQ = "req-workbench-link"
_TRACE_WP_TITLE = "实现层 · 工作台任务卡直达时间线"
_TRACE_POLICY = "d" * 64
_TRACE_SHA = "a" * 40
_DEMAND_TEXT = "请整理本轮验收需求并给出只读分析建议"
_APPROVAL_TTL = 1800
_STALE_HELP_TITLE = "项目甲待答复求助"
_STALE_SESSION_ID = "sess-proj-a-active"
_SESSION_ACTIVE, _SESSION_RESUMABLE, _SESSION_GC = (
    "sess-active-1", "sess-resumable-1", "sess-gc-1")
_WRITE_BUTTON_IDS = (
    "f3-approve-once", "f3-approve-session", "f3-approve-deny",
    "f3-intake-submit", "f3-turn-cancel-btn", "f3-session-continue-btn",
    "f3-session-rotate-btn", "f3-grant-revoke-btn",
)


def _opener():
    return build_opener(ProxyHandler({}))


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _digest(payload: object) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _git(root: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(root), *args],
        check=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return completed.stdout.strip()


def _init_git_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "e2e@example.com")
    _git(root, "config", "user.name", "F3 E2E")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "README.md").write_text("# F3 E2E Project\n", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(root, "commit", "-q", "-m", "init")
    return _git(root, "rev-parse", "HEAD").lower()


def _path_of(url: str) -> str:
    return urlsplit(url).path


def _url_query_first(url: str, key: str, default: str = "") -> str:
    values = parse_qs(urlsplit(url).query).get(key)
    return values[0] if values else default


def _request_record(request) -> dict:
    parsed = urlsplit(request.url)
    return {
        "url": request.url,
        "path": parsed.path,
        "query": parse_qs(parsed.query),
        "headers": {k.lower(): v for k, v in request.headers.items()},
        "method": request.method,
        "request": request,
    }


def _request_json(rec: dict):
    request = rec.get("request")
    if request is None:
        return None
    try:
        raw = request.post_data
    except Exception:  # pragma: no cover - diagnostic fallback
        return None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _query_first(rec: dict, key: str, default: str = "") -> str:
    return (rec["query"].get(key) or [default])[0]


def _is_post_to(response, path: str) -> bool:
    return response.request.method == "POST" and _path_of(response.url) == path


def _console_allowed(message: str, allowed: tuple[str, ...]) -> bool:
    return any(part in message for part in allowed)


def _write_telemetry(root: Path, records: list[dict]) -> None:
    runtime = resolve_project_runtime_dir(root)
    runtime.mkdir(parents=True, exist_ok=True)
    path = runtime / "dispatch-telemetry.jsonl"
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if existing and not existing.endswith("\n"):
        existing += "\n"
    lines = [json.dumps(record, ensure_ascii=False) for record in records]
    path.write_text(existing + "\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _trace_record(dispatch_id: str, *, role: str, ts_ms: int, wp_title: str,
                  duration_ms: int = 50) -> dict:
    return {
        "ts_ms": ts_ms, "duration_ms": duration_ms, "dispatch_id": dispatch_id,
        "attempt_index": 1, "pool": _POOL_ID, "model": _MODEL_ID, "role": role,
        "ok": True, "project_id": _PROJECT_A, "slice_id": _TRACE_SLICE,
        "wp_id": "WP-A", "run_id": _TRACE_RUN, "wp_title": wp_title,
        "slice_title": _TRACE_TASK_TITLE,
    }


def _seed_workbench_trace_task(root: Path) -> None:
    _write_json(root / "coordination" / "project-workflow.json", {
        "schema": "project-business-workflow/1", "swimlanes": [], "workflow_stages": [],
    })
    exec_did, review_did = "d-exec-" + _TRACE_SLICE, "d-review-" + _TRACE_SLICE
    req_dir = root / "coordination" / "requests" / _TRACE_REQ
    _write_json(req_dir / "receipt-0.json", {"dispatch_id": exec_did})
    _write_json(req_dir / "dispatch-manifest.json", {
        "schema": "dispatch-governance-manifest/1", "project_id": _PROJECT_A,
        "slice_id": _TRACE_SLICE, "run_id": _TRACE_RUN, "title": _TRACE_TASK_TITLE,
        "effective_policy_digest": _TRACE_POLICY,
        "commits": [{"wp_id": "WP-A", "commit": _TRACE_SHA, "receipt_path": "receipt-0.json"}],
        "work_packages": {"WP-A": {"audit_seats": [{
            "role": "REVIEW-1", "blind": False, "audit_receipt_path": "audit-a.json",
        }]}},
    })
    _write_json(req_dir / "audit-a.json", {
        "schema": "wp-audit-receipt/1", "slice_id": _TRACE_SLICE, "wp_id": "WP-A",
        "effective_policy_digest": _TRACE_POLICY, "code_anchor_commit": _TRACE_SHA,
        "verdict": "PASS", "dispatch_id": review_did,
        "seat": {"role": "REVIEW-1", "pool": _POOL_ID, "model": _MODEL_ID},
    })
    _write_telemetry(root, [
        _trace_record(exec_did, role="EXEC-E2", ts_ms=100000, wp_title=_TRACE_WP_TITLE),
        _trace_record(review_did, role="REVIEW-1", ts_ms=105000, duration_ms=10,
                      wp_title="评审层 · 核查时间线联动"),
    ])


def _approval_extra(turn_id: str, project_id: str, session_id: str, head: str,
                    now_ts: float) -> dict:
    pool, model, permission = _POOL_ID, _MODEL_ID, "readonly"
    fingerprint, prompt_sha = "e" * 64, "f" * 64
    command_digest = _digest({
        "project_id": project_id, "mode": "work", "approved_pool": pool,
        "approved_model": model, "required_permission": permission,
        "executor_fingerprint": fingerprint, "frozen_prompt_sha256": prompt_sha,
    })
    expires_at = round(float(now_ts) + _APPROVAL_TTL, 3)
    return {
        "project_id": project_id, "session_id": session_id, "approved_pool": pool,
        "approved_model": model, "required_permission": permission,
        "executor_fingerprint": fingerprint, "frozen_prompt_sha256": prompt_sha,
        "approval_required": True, "approval_expires_at": expires_at,
        "command_digest": command_digest,
        "approval_digest": _digest({
            "turn_id": turn_id, "project_id": project_id, "session_id": session_id,
            "revision": head, "command_digest": command_digest,
            "approval_expires_at": expires_at,
        }),
    }


def _seed_turn(root: Path, *, turn_id: str, project_id: str, head: str,
               status: str, now_ts: float | None = None) -> dict:
    stamp = time.time() if now_ts is None else float(now_ts)
    session_id = "mob-sess-" + turn_id[-6:]
    extra = {"project_id": project_id, "session_id": session_id,
             "approval_required": status == "awaiting_approval"}
    if status == "awaiting_approval":
        extra = _approval_extra(turn_id, project_id, session_id, head, stamp)
    return create_task_turn(
        root, prompt="验收回合 " + turn_id,
        mode="work" if status == "awaiting_approval" else "ask",
        actor_id="owner-actor", preferred_pool=_POOL_ID, turn_id=turn_id,
        initial_status=status, revision=head, extra_fields=extra, now_ts=stamp,
    )


def _seed_session_ledger(root: Path, sessions: list[dict]) -> None:
    ledger = {
        "schema": "session-thread-ledger/1",
        "sessions": {item["session_id"]: item for item in sessions},
        "links": [], "messages": [], "intents": [], "policy": None,
    }
    path = resolve_project_runtime_dir(root) / "session-ledger.json"
    _write_json(path, ledger)


def _session_record(session_id: str, project_id: str, bucket: str,
                    registered_at: int) -> dict:
    return {
        "session_id": session_id, "project_id": project_id, "pool": _POOL_ID,
        "model": _MODEL_ID, "permission_set": "readonly", "revision": "rev-" + session_id,
        "lifecycle_bucket": bucket, "registered_at": registered_at,
        "owner_actor_id": "local-loopback", "authorized_actors": ["local-loopback"],
        "native_session_id": "native-" + session_id,
    }


def _bump_inbox_revision_on_disk(root: Path) -> int:
    path = resolve_mobile_sync_dir(root) / "inbox-state.json"
    state = _read_json(path)
    state["inbox_revision"] = int(state.get("inbox_revision", 1)) + 1
    _write_json(path, state)
    return state["inbox_revision"]


class _SandboxServerMixin:
    def _init_sandbox(self, *, register_two: bool = True) -> None:
        self._saved_env = {k: os.environ.get(k) for k in _ENV_KEYS}
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.sandbox = Path(self._tmp.name)
        os.environ["SYNODX_NO_BROWSER"] = "1"
        os.environ["SYNODX_WATCHDOG_TELEMETRY_PATH"] = str(self.sandbox / "watchdog.json")
        os.environ["SYNODX_DASHBOARD_SERVICE_PATH"] = str(self.sandbox / "service.json")
        os.environ.pop("SYNODX_DASHBOARD_UI", None)
        self.global_path = self.sandbox / "global.json"
        _write_json(self.global_path, {"schema": "user-global-config/1"})
        from tests._owner_auth_helper import write_active_test_config
        from synodx.policy.config.owner_elevation_guard import OWNER_KEY_ENV, ensure_owner_key
        self._owner_key_path = self.sandbox / "test-owner-elevation-key.json"
        ensure_owner_key(key_path=self._owner_key_path)
        os.environ[OWNER_KEY_ENV] = str(self._owner_key_path)
        self.root_a = self.sandbox / _PROJECT_A
        self.head_a = _init_git_repo(self.root_a)
        self.cfg_a = self.root_a / ".git" / "synodx" / "project-config.json"
        write_active_test_config(self.root_a, {
            "schema": "project-coop-config/1", "project_id": _PROJECT_A,
        }, config_path=self.cfg_a, project_id=_PROJECT_A, key_path=self._owner_key_path)
        self.registry_path = self.sandbox / "registry.json"
        register_onboarded_project(
            _PROJECT_A, self.root_a, self.cfg_a, "active", 0, registry_path=self.registry_path)
        if register_two:
            self.root_b = self.sandbox / _PROJECT_B
            self.head_b = _init_git_repo(self.root_b)
            self.cfg_b = self.root_b / ".git" / "synodx" / "project-config.json"
            write_active_test_config(self.root_b, {
                "schema": "project-coop-config/1", "project_id": _PROJECT_B,
            }, config_path=self.cfg_b, project_id=_PROJECT_B, key_path=self._owner_key_path)
            register_onboarded_project(
                _PROJECT_B, self.root_b, self.cfg_b, "active", 0,
                registry_path=self.registry_path)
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


class _BrowserHelpersMixin:
    def _new_page(self, width: int = 1280, height: int = 900):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        page.set_default_timeout(20000)
        self.addCleanup(ctx.close)
        return ctx, page

    def _http(self, path: str, body: dict | None = None, *,
              token: str | None = _SESSION_TOKEN):
        headers = {}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        if token is not None:
            headers["X-Synodx-Session-Token"] = token
        req = Request(self.base + path, data=data, headers=headers)
        try:
            with _opener().open(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def _pair_device(self, role: str, label: str | None = None) -> str:
        status, challenge = self._http(
            "/api/v1/pair/challenge", {"role": role, "ttl_sec": 60})
        self.assertEqual(status, 200, challenge)
        status, paired = self._http("/api/v1/pair/complete", {
            "challenge_id": challenge["challenge_id"],
            "one_time_code": challenge["one_time_code"],
            "device_label": label or (role + "-e2e"),
        }, token=None)
        self.assertEqual(status, 200, paired)
        return paired["device_token"]

    def _monitors(self, page) -> dict:
        mon = {"console": [], "pageerror": [], "external": [],
               "requests": [], "responses": []}
        page.on("console", lambda m: mon["console"].append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: mon["pageerror"].append(str(e)))
        page.on("request", lambda r: self._note_request(mon, r))
        page.on("response", lambda r: self._note_response(mon, r))
        return mon

    def _note_request(self, mon: dict, request) -> None:
        mon["requests"].append(_request_record(request))
        url = request.url
        if url.startswith(("http://", "https://")) and not url.startswith(self.base):
            mon["external"].append(url)

    @staticmethod
    def _note_response(mon: dict, response) -> None:
        if "/api/v1/" not in response.url:
            return
        mon["responses"].append({
            "url": response.url,
            "path": _path_of(response.url),
            "status": response.status,
            "method": response.request.method,
        })

    def _assert_clean(self, mon: dict, allowed_console: tuple[str, ...] = ()) -> None:
        self.assertEqual(mon["external"], [], f"external requests: {mon['external']}")
        unexpected = [
            msg for msg in mon["console"] if not _console_allowed(msg, allowed_console)]
        self.assertEqual(unexpected, [], f"console errors: {unexpected}")
        self.assertEqual(mon["pageerror"], [], f"page errors: {mon['pageerror']}")

    @staticmethod
    def _requests_for(mon: dict, suffix: str, *, method: str | None = None) -> list[dict]:
        rows = [rec for rec in mon["requests"] if rec["path"].endswith(suffix)]
        if method is not None:
            rows = [rec for rec in rows if rec["method"] == method]
        return rows

    @staticmethod
    def _wait_until(page, predicate, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            page.wait_for_timeout(50)
        return bool(predicate())

    @staticmethod
    def _wait_count(page, selector: str, count: int, *, exact: bool = True) -> None:
        page.wait_for_function(
            "(arg) => { const n = document.querySelectorAll(arg.selector).length;"
            " return arg.exact ? n === arg.count : n >= arg.count; }",
            arg={"selector": selector, "count": count, "exact": exact},
        )

    @staticmethod
    def _wait_enabled(page, selector: str) -> None:
        page.wait_for_function(
            "(sel) => { const el = document.querySelector(sel); return !!el && !el.disabled; }",
            arg=selector,
        )

    def _open_app(self, page, project: str | None = None) -> None:
        target = self.base + "/" + (f"?project={project}" if project else "")
        page.goto(target, wait_until="domcontentloaded")
        page.wait_for_selector('[data-testid="f0-nav-workbench"]')

    def _open_tasks(self, page, *, tab: str | None = None) -> None:
        page.click('[data-testid="f0-nav-tasks"]')
        page.wait_for_selector('[data-testid="f3-tasks-summary"]', state="visible")
        if tab == "sessions":
            page.click('[data-testid="f3-tab-sessions"]')
            page.wait_for_selector('[data-testid="f3-sessions-panel"]', state="visible")
        elif tab == "inbox":
            page.click('[data-testid="f3-tab-inbox"]')
            page.wait_for_selector('[data-testid="f3-action-inbox-panel"]', state="visible")

    def _create_help(self, title: str, question: str,
                     options: tuple[str, ...] = ("按方案甲继续", "按方案乙继续")) -> str:
        status, item = self._http(f"/api/v1/help-requests?project={_PROJECT_A}", {
            "work_ref": "wp-f3-e2e", "role_id": "role-f3-e2e", "title": title,
            "question": question, "options": list(options), "context_refs": [],
            "severity": "awaiting_owner",
        })
        self.assertEqual(status, 200, item)
        return item["help_id"]

    def _switch_project(self, page, project: str) -> None:
        with page.expect_response(
            lambda r: _path_of(r.url) == "/api/v1/snapshot"
            and _url_query_first(r.url, "project") == project and r.status == 200
        ):
            page.select_option("#f0-project-switcher", project)


class FrontendF3WorkbenchTasksE2ETests(
    unittest.TestCase, _SandboxServerMixin, _BrowserHelpersMixin
):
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

    def test_ssot_pending_counts_unified_across_sidebar_workbench_and_tasks_zero_cdn(self) -> None:
        self._create_help("待答复求助一", "问题一")
        self._create_help("待答复求助二", "问题二")
        _seed_turn(self.root_a, turn_id="trn-pending-1", project_id=_PROJECT_A,
                   head=self.head_a, status="awaiting_approval")
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_app(page)
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f3-sidebar-tasks-badge\"]')"
            "?.textContent || '').trim() === '3'")
        pending_card = page.locator('[data-testid="f3-kpi-pending"]')
        pending_card.wait_for(state="visible")
        self.assertIn("3", pending_card.inner_text())
        self.assertIn("求助 2 · 审批 1", pending_card.inner_text())
        page.click('[data-testid="f3-goto-inbox"]')
        page.wait_for_selector('[data-testid="f3-tasks-summary"]', state="visible")
        for testid, expected in (
            ("f3-tasks-kpi-pending", "3"),
            ("f3-tasks-kpi-help", "2"),
            ("f3-tasks-kpi-approvals", "1"),
        ):
            value = page.locator(f'[data-testid="{testid}"]').inner_text()
            self.assertIn(expected, value, f"{testid}: {value}")
        main_text = page.locator("main").inner_text()
        self.assertNotIn("已配对设备", main_text)
        self.assertEqual(page.locator('[data-testid="f0-legacy-link"]').count(), 0)
        self._assert_clean(mon)

    def test_workbench_active_tasks_click_navigates_to_flow_and_selects_exact_task_run(self) -> None:
        _seed_workbench_trace_task(self.root_a)
        status, payload = self._http(
            f"/api/v1/trace/tasks?format=unified&project={_PROJECT_A}")
        self.assertEqual(status, 200, payload)
        tasks = payload.get("tasks") or []
        self.assertTrue(tasks, "seeded trace task missing from /api/v1/trace/tasks")
        task = next(item for item in tasks if item.get("semantic_title") == _TRACE_TASK_TITLE)
        task_key = str(task.get("task_key") or "")
        run_version = str(task.get("run_version") or "")
        self.assertTrue(task_key)
        self.assertTrue(run_version)
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_app(page)
        card = page.locator(f'[data-testid="f3-task-card"][data-task-key="{task_key}"]')
        card.wait_for(state="visible")
        self.assertIn(_TRACE_TASK_TITLE, card.inner_text())
        self.assertEqual(card.get_attribute("data-run-version"), run_version)

        def is_selected_timeline(response) -> bool:
            return (
                response.request.method == "GET"
                and _path_of(response.url) == "/api/v1/trace/timeline"
                and _url_query_first(response.url, "task_key") == task_key
                and _url_query_first(response.url, "run_version") == run_version
                and response.status == 200
            )

        with page.expect_response(is_selected_timeline):
            card.click()
        page.wait_for_function(
            "(arg) => { const p = new URLSearchParams(location.search);"
            " return p.get('trace_task') === arg.task && p.get('trace_run') === arg.run; }",
            arg={"task": task_key, "run": run_version},
        )
        page.wait_for_selector('[data-testid="f1-tab-trace"]', state="visible")
        self.assertIn("流程与评审", page.locator("main").inner_text())
        matched = [
            rec for rec in self._requests_for(mon, "/api/v1/trace/timeline")
            if _query_first(rec, "task_key") == task_key
            and _query_first(rec, "run_version") == run_version
        ]
        self.assertTrue(matched, "timeline request did not carry task_key and run_version")
        self.assertEqual(_query_first(matched[-1], "format"), "unified")
        self.assertEqual(_query_first(matched[-1], "task_key"), task_key)
        self.assertEqual(_query_first(matched[-1], "run_version"), run_version)
        self._assert_clean(mon)

    def _resolve_help_with_lesson(self, page, help_id: str, lesson_text: str) -> dict:
        card = page.locator(f'[data-testid="f3-help-card"][data-help-id="{help_id}"]')
        card.wait_for(state="visible")
        card.locator('[data-testid="f3-help-option"]').first.click()
        card.locator('[data-testid="f3-help-note"]').fill("已确认按推荐方案处理")
        card.locator('[data-testid="f3-help-crystallize-toggle"]').check()
        card.locator('[data-testid="f3-help-lesson-summary"]').fill(lesson_text)
        with page.expect_response(
            lambda r: _is_post_to(r, "/api/v1/intents")
        ) as info:
            card.locator('[data-testid="f3-help-resolve-btn"]').click()
        response = info.value
        self.assertEqual(response.status, 200)
        body = json.loads(response.request.post_data or "{}")
        self.assertEqual(body.get("intent_type"), "resolve_help_request")
        self.assertIs(type(body.get("expected_revision")), int)
        self.assertEqual(body.get("expected_revision"), 3)
        self.assertTrue(body.get("idempotency_key"))
        payload = body.get("payload") or {}
        self.assertEqual(payload.get("help_id"), help_id)
        self.assertIs(payload.get("crystallize_draft_lesson"), True)
        self.assertEqual(payload.get("lesson_summary"), lesson_text)
        self.assertIsNotNone(response.json().get("draft_lesson_id"))
        return body

    def test_help_request_resolve_with_draft_lesson_crystallization_and_409_cas(self) -> None:
        help_one = self._create_help("经验提炼求助", "如何沉淀本次经验？")
        help_two = self._create_help("版本冲突求助", "如何在旧版本下提交？")
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_app(page)
        self._open_tasks(page, tab="inbox")
        self._wait_count(page, '[data-testid="f3-help-card"]', 2)
        self._resolve_help_with_lesson(page, help_one, "先确认方案，再沉淀经验草案")
        self._wait_count(page, '[data-testid="f3-help-card"]', 1)
        status, inbox = self._http(f"/api/v1/inbox?project={_PROJECT_A}")
        self.assertEqual(status, 200, inbox)
        self.assertEqual(inbox.get("inbox_revision"), 4)
        self.assertEqual(inbox.get("draft_lesson_count"), 1)
        resolved = [item for item in inbox.get("help_requests") or []
                    if item.get("help_id") == help_one]
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0].get("status"), "resolved")
        self._wait_until(page, lambda: len(
            self._requests_for(mon, "/api/v1/inbox", method="GET")) >= 2)
        page.wait_for_timeout(200)
        new_revision = _bump_inbox_revision_on_disk(self.root_a)
        self.assertEqual(new_revision, 5)
        card_two = page.locator(
            f'[data-testid="f3-help-card"][data-help-id="{help_two}"]')
        card_two.wait_for(state="visible")
        card_two.locator('[data-testid="f3-help-note"]').fill("第二次答复")
        with page.expect_response(
            lambda r: _is_post_to(r, "/api/v1/intents")
        ) as info:
            card_two.locator('[data-testid="f3-help-resolve-btn"]').click()
        conflict = info.value
        self.assertEqual(conflict.status, 409)
        self.assertEqual(conflict.json().get("error"), "inbox_revision_conflict")
        banner = page.locator('[data-testid="f3-inbox-conflict"]')
        banner.wait_for(state="visible")
        self.assertIn("409", banner.inner_text())
        self.assertIn("inbox_revision_conflict", banner.inner_text())
        self._assert_clean(mon, allowed_console=("409",))

    def _exercise_approve_actions(self, page) -> None:
        self._wait_count(page, '[data-testid="f3-approval-row"]', 2)
        row_one = page.locator(
            '[data-testid="f3-approval-row"][data-turn-id="trn-approve-1"]')
        with page.expect_response(
            lambda r: _is_post_to(r, "/api/v1/scheduler/approve")
        ) as info:
            row_one.locator('[data-testid="f3-approve-once"]').click()
        first = info.value
        self.assertEqual(first.status, 200)
        body_one = json.loads(first.request.post_data or "{}")
        self.assertEqual(body_one.get("turn_id"), "trn-approve-1")
        self.assertEqual(body_one.get("action"), "allow_once")
        self.assertEqual(
            body_one.get("approval_digest"), self.turn_one["approval_digest"])
        self.assertEqual((first.json().get("turn") or {}).get("status"), "queued")
        self._wait_count(page, '[data-testid="f3-approval-row"]', 1)
        row_two = page.locator(
            '[data-testid="f3-approval-row"][data-turn-id="trn-approve-2"]')
        with page.expect_response(
            lambda r: _is_post_to(r, "/api/v1/scheduler/approve")
        ) as info_two:
            row_two.locator('[data-testid="f3-approve-deny"]').click()
        second = info_two.value
        self.assertEqual(second.status, 200)
        body_two = json.loads(second.request.post_data or "{}")
        self.assertEqual(body_two.get("turn_id"), "trn-approve-2")
        self.assertEqual(body_two.get("action"), "deny")
        self.assertEqual(
            body_two.get("approval_digest"), self.turn_two["approval_digest"])
        self.assertEqual((second.json().get("turn") or {}).get("status"), "cancelled")
        self._wait_count(page, '[data-testid="f3-approval-row"]', 0)
        status, turns = self._http(f"/api/v1/turns?project={_PROJECT_A}&limit=20")
        self.assertEqual(status, 200, turns)
        by_id = {row["turn_id"]: row for row in turns.get("turns") or []}
        self.assertEqual(by_id["trn-approve-1"].get("status"), "queued")
        self.assertEqual(by_id["trn-approve-2"].get("status"), "cancelled")

    def _exercise_turn_cancel(self, page) -> None:
        page.click('[data-testid="f3-tab-sessions"]')
        page.wait_for_selector('[data-testid="f3-sessions-panel"]', state="visible")
        row = page.locator('[data-testid="f3-turn-row"][data-turn-id="trn-queued-1"]')
        row.wait_for(state="visible")
        with page.expect_response(
            lambda r: _is_post_to(r, "/api/v1/turns/cancel")
        ) as info:
            row.locator('[data-testid="f3-turn-cancel-btn"]').click()
        response = info.value
        self.assertEqual(response.status, 200)
        body = json.loads(response.request.post_data or "{}")
        self.assertEqual(body.get("turn_id"), "trn-queued-1")
        self.assertEqual((response.json().get("turn") or {}).get("status"), "cancelled")
        status, turns = self._http(f"/api/v1/turns?project={_PROJECT_A}&limit=20")
        self.assertEqual(status, 200, turns)
        by_id = {row["turn_id"]: row for row in turns.get("turns") or []}
        self.assertEqual(by_id["trn-queued-1"].get("status"), "cancelled")

    def test_turn_approval_allow_once_deny_and_turn_cancel_real_backend(self) -> None:
        now = time.time()
        self.turn_one = _seed_turn(
            self.root_a, turn_id="trn-approve-1", project_id=_PROJECT_A,
            head=self.head_a, status="awaiting_approval", now_ts=now)
        self.turn_two = _seed_turn(
            self.root_a, turn_id="trn-approve-2", project_id=_PROJECT_A,
            head=self.head_a, status="awaiting_approval", now_ts=now + 1)
        _seed_turn(
            self.root_a, turn_id="trn-queued-1", project_id=_PROJECT_A,
            head=self.head_a, status="queued", now_ts=now + 2)
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_app(page)
        self._open_tasks(page, tab="inbox")
        self._exercise_approve_actions(page)
        self._exercise_turn_cancel(page)
        self._assert_clean(mon)

    def _exercise_dispatch_pause_resume(self, page) -> None:
        self._open_app(page)
        page.wait_for_selector('[data-testid="f3-quick-control-card"]', state="visible")
        self._wait_enabled(page, '[data-testid="f3-dispatch-toggle-btn"]')
        toggle = page.locator('[data-testid="f3-dispatch-toggle-btn"]')
        self.assertIn("暂停派发", toggle.inner_text())
        with page.expect_response(
            lambda r: _is_post_to(r, "/api/v1/intents")
        ) as info:
            toggle.click()
        pause = info.value
        self.assertEqual(pause.status, 200)
        pause_body = json.loads(pause.request.post_data or "{}")
        self.assertEqual(pause_body.get("intent_type"), "set_dispatch_control")
        self.assertIs(type(pause_body.get("expected_revision")), int)
        self.assertEqual(pause_body.get("expected_revision"), 1)
        self.assertEqual((pause_body.get("payload") or {}).get("action"), "pause")
        self.assertTrue(pause_body.get("idempotency_key"))
        status, inbox = self._http(f"/api/v1/inbox?project={_PROJECT_A}")
        self.assertEqual(status, 200, inbox)
        self.assertEqual(inbox.get("dispatch_state"), "paused_quiescent")
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f3-dispatch-control-status\"]')"
            "?.textContent || '').includes('已提交暂停派发')")
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f3-kpi-dispatch\"]')"
            "?.textContent || '').includes('已静止暂停')")
        page.wait_for_function(
            "(arg) => (document.querySelector('[data-testid=\"f3-dispatch-toggle-btn\"]')"
            "?.textContent || '').includes(arg)", arg="恢复派发")
        with page.expect_response(
            lambda r: _is_post_to(r, "/api/v1/intents")
        ) as info_resume:
            toggle.click()
        resume = info_resume.value
        self.assertEqual(resume.status, 200)
        resume_body = json.loads(resume.request.post_data or "{}")
        self.assertEqual(resume_body.get("intent_type"), "set_dispatch_control")
        self.assertIs(type(resume_body.get("expected_revision")), int)
        self.assertEqual(resume_body.get("expected_revision"), 2)
        self.assertEqual((resume_body.get("payload") or {}).get("action"), "resume")
        status, inbox = self._http(f"/api/v1/inbox?project={_PROJECT_A}")
        self.assertEqual(status, 200, inbox)
        self.assertEqual(inbox.get("dispatch_state"), "active")
        self.assertEqual(inbox.get("inbox_revision"), 3)
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f3-kpi-dispatch\"]')"
            "?.textContent || '').includes('活跃运行')")
        page.wait_for_function(
            "(arg) => (document.querySelector('[data-testid=\"f3-dispatch-toggle-btn\"]')"
            "?.textContent || '').includes(arg)", arg="暂停派发")

    def _exercise_demand_intake(self, page) -> None:
        self._open_tasks(page, tab="inbox")
        page.wait_for_selector('[data-testid="f3-demand-intake-card"]', state="visible")
        body_text = page.locator("body").inner_text().lower()
        for residue in ("voice blurt", "crystallize", "blurt"):
            self.assertNotIn(residue, body_text)
        self.assertIn(
            "快速需求录入与提炼",
            page.locator('[data-testid="f3-demand-intake-card"]').inner_text())
        page.fill('[data-testid="f3-intake-text"]', _DEMAND_TEXT)
        with page.expect_response(
            lambda r: _is_post_to(r, "/api/v1/voice/intake")
        ) as info:
            page.click('[data-testid="f3-intake-submit"]')
        response = info.value
        self.assertEqual(response.status, 200)
        body = json.loads(response.request.post_data or "{}")
        self.assertEqual(body.get("raw_transcript"), _DEMAND_TEXT)
        self.assertEqual(body.get("source"), "manual_transcript")
        self.assertIs(body.get("submit_as_help_request"), False)
        self.assertEqual(body.get("mode"), "ask")
        self.assertTrue((response.json() or {}).get("intake_id"))
        page.wait_for_function(
            "(arg) => (document.querySelector('[data-testid=\"f3-intake-history\"]')"
            "?.textContent || '').includes(arg)", arg=_DEMAND_TEXT)
        status, listing = self._http(f"/api/v1/voice/intakes?project={_PROJECT_A}")
        self.assertEqual(status, 200, listing)
        texts = [
            str(item.get("cleaned_text") or item.get("raw_transcript") or "")
            for item in listing.get("intakes") or []
        ]
        self.assertTrue(any(_DEMAND_TEXT in text for text in texts), texts)

    def _assert_observe_project_work_disabled(self, page) -> None:
        _write_json(self.cfg_b, {
            "schema": "project-coop-config/1", "project_id": _PROJECT_B,
            "mode": "observe",
        })
        status, snapshot = self._http(f"/api/v1/snapshot?project={_PROJECT_B}")
        self.assertEqual(status, 200, snapshot)
        effective = (snapshot.get("config_view") or {}).get("effective") or {}
        self.assertEqual(effective.get("mode"), "observe")
        self._switch_project(page, _PROJECT_B)
        page.wait_for_function(
            "() => document.querySelector('[data-testid=\"f3-intake-mode\"]"
            " option[value=\"work\"]')?.disabled === true")
        self.assertTrue(
            page.locator('[data-testid="f3-intake-mode"] option[value="work"]').is_disabled())
        page.click('[data-testid="f0-nav-workbench"]')
        page.wait_for_selector('[data-testid="f3-quick-control-card"]', state="visible")
        page.wait_for_function(
            "() => document.querySelector('[data-testid=\"f3-quick-mode-select\"]"
            " option[value=\"work\"]')?.disabled === true")
        quick_text = page.locator('[data-testid="f3-quick-mode-select"]').inner_text()
        self.assertIn("只读观察项目不可用", quick_text)

    def test_dispatch_pause_resume_and_quick_demand_intake_chinese_ui_zero_english_leaks(
        self,
    ) -> None:
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._exercise_dispatch_pause_resume(page)
        self._exercise_demand_intake(page)
        self._assert_observe_project_work_disabled(page)
        self._assert_clean(mon)

    def _seed_sessions(self) -> None:
        _seed_session_ledger(self.root_a, [
            _session_record(_SESSION_ACTIVE, _PROJECT_A, "active", 1700000001),
            _session_record(_SESSION_RESUMABLE, _PROJECT_A, "resumable", 1700000002),
            _session_record(_SESSION_GC, _PROJECT_A, "gc_candidate", 1700000003),
        ])

    def _exercise_session_buckets(self, page) -> None:
        self._open_app(page)
        self._open_tasks(page, tab="sessions")
        self._wait_count(page, '[data-testid="f3-session-row"]', 3)
        for testid, expected in (
            ("f3-bucket-all", "3"),
            ("f3-bucket-active", "1"),
            ("f3-bucket-resumable", "1"),
            ("f3-bucket-gc_candidate", "1"),
        ):
            text = page.locator(f'[data-testid="{testid}"]').inner_text()
            self.assertIn(expected, text, f"{testid}: {text}")
        page.click('[data-testid="f3-bucket-resumable"]')
        self._wait_count(page, '[data-testid="f3-session-row"]', 1)
        self.assertEqual(
            page.locator('[data-testid="f3-session-row"]').first.get_attribute("data-session-id"),
            _SESSION_RESUMABLE)
        page.click('[data-testid="f3-bucket-active"]')
        self._wait_count(page, '[data-testid="f3-session-row"]', 1)
        self.assertEqual(
            page.locator('[data-testid="f3-session-row"]').first.get_attribute("data-session-id"),
            _SESSION_ACTIVE)
        page.click('[data-testid="f3-bucket-all"]')
        self._wait_count(page, '[data-testid="f3-session-row"]', 3)

    def _exercise_session_continue(self, page) -> None:
        row = page.locator(
            f'[data-testid="f3-session-row"][data-session-id="{_SESSION_ACTIVE}"]')
        row.wait_for(state="visible")
        with page.expect_response(
            lambda r: r.request.method == "GET"
            and _path_of(r.url) == f"/api/v1/sessions/{_SESSION_ACTIVE}"
        ) as info:
            row.locator('[data-testid="f3-session-open-btn"]').click()
        self.assertEqual(info.value.status, 200)
        sheet = page.locator('[data-testid="f3-session-sheet"]')
        sheet.wait_for(state="visible")
        sheet_text = sheet.inner_text()
        self.assertIn(_SESSION_ACTIVE, sheet_text)
        self.assertIn("生命周期与元数据", sheet_text)
        self._wait_enabled(page, '[data-testid="f3-session-continue-btn"]')
        page.fill('[data-testid="f3-session-continue-summary"]', "继续推进后续验收步骤")
        with page.expect_response(
            lambda r: _is_post_to(r, "/api/v1/sessions/continue")
        ) as info_continue:
            page.click('[data-testid="f3-session-continue-btn"]')
        response = info_continue.value
        self.assertEqual(response.status, 200)
        body = json.loads(response.request.post_data or "{}")
        self.assertEqual(body.get("session_id"), _SESSION_ACTIVE)
        self.assertEqual(body.get("expected_head"), self.head_a)
        self.assertEqual(len(str(body.get("expected_head") or "")), 40)
        self.assertTrue(body.get("idempotency_key"))
        self.assertEqual(body.get("prompt_summary"), "继续推进后续验收步骤")
        self.assertTrue((response.json() or {}).get("intent_id"))
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f3-session-continue-status\"]')"
            "?.textContent || '').includes('已提交续作会话意图')")

    def test_sessions_list_buckets_detail_sheet_and_session_continue_real_backend(self) -> None:
        self._seed_sessions()
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._exercise_session_buckets(page)
        self._exercise_session_continue(page)
        self._assert_clean(mon)

    def _exercise_owner_project_switch(self) -> None:
        self._create_help(_STALE_HELP_TITLE, "项目甲待答复问题")
        self._seed_sessions()
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_app(page)
        self._open_tasks(page, tab="inbox")
        self._wait_count(page, '[data-testid="f3-help-card"]', 1)
        self.assertIn(_STALE_HELP_TITLE, page.locator("main").inner_text())
        page.click('[data-testid="f3-tab-sessions"]')
        page.wait_for_selector('[data-testid="f3-sessions-panel"]', state="visible")
        row = page.locator(
            f'[data-testid="f3-session-row"][data-session-id="{_SESSION_ACTIVE}"]')
        row.wait_for(state="visible")
        with page.expect_response(
            lambda r: r.request.method == "GET"
            and _path_of(r.url) == f"/api/v1/sessions/{_SESSION_ACTIVE}"
        ):
            row.locator('[data-testid="f3-session-open-btn"]').click()
        sheet = page.locator('[data-testid="f3-session-sheet"]')
        sheet.wait_for(state="visible")
        self._switch_project(page, _PROJECT_B)
        page.wait_for_selector('[data-testid="f3-session-sheet"]', state="detached")
        self._wait_count(page, '[data-testid="f3-session-row"]', 0)
        page.wait_for_function(
            "() => (document.querySelector('main')?.textContent || '')"
            ".includes('当前筛选条件下暂无会话')")
        main_text = page.locator("main").inner_text()
        self.assertNotIn(_SESSION_ACTIVE, main_text)
        self.assertIn(f"project={_PROJECT_B}", page.url)
        page.click('[data-testid="f3-tab-inbox"]')
        page.wait_for_selector('[data-testid="f3-demand-intake-card"]', state="visible")
        self._wait_count(page, '[data-testid="f3-help-card"]', 0)
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f3-help-section\"]')"
            "?.textContent || '').includes('当前筛选条件下暂无求助')")
        main_text = page.locator("main").inner_text()
        self.assertNotIn(_STALE_HELP_TITLE, main_text)
        for testid in ("f3-tasks-kpi-pending", "f3-tasks-kpi-help", "f3-tasks-kpi-sessions"):
            text = page.locator(f'[data-testid="{testid}"]').inner_text()
            self.assertIn("0", text, f"{testid}: {text}")
        self._assert_clean(mon)

    def _prepare_viewer_page(self, page) -> dict:
        token = self._pair_device("viewer", label="viewer-e2e")
        page.add_init_script(
            "try { localStorage.setItem('synodx_device_token', "
            + json.dumps(token) + "); } catch (err) {}")
        page.context.add_cookies([{
            "name": "synodx_device_token", "value": token, "url": self.base,
        }])
        no_meta_html = re.sub(
            r'<meta name="coop-session-token"[^>]*>', "",
            _opener().open(self.base + "/", timeout=20).read().decode("utf-8"), count=1)
        state = {"hold_next_snapshot": True, "held": []}

        def route_handler(route) -> None:
            request = route.request
            if request.resource_type == "document":
                route.fulfill(status=200, content_type="text/html; charset=utf-8",
                              body=no_meta_html)
                return
            if _path_of(request.url) == "/api/v1/snapshot" and state["hold_next_snapshot"]:
                state["hold_next_snapshot"] = False
                state["held"].append(route)
                return
            route.continue_()

        page.route(self.base + "/**", route_handler)
        return state

    def _assert_viewer_write_controls_disabled(self, page) -> None:
        for testid in _WRITE_BUTTON_IDS:
            buttons = page.locator(f'[data-testid="{testid}"]')
            for index in range(buttons.count()):
                self.assertTrue(
                    buttons.nth(index).is_disabled(),
                    f"{testid} should be disabled for viewer")
        for testid in ("f3-intake-text", "f3-intake-as-help"):
            controls = page.locator(f'[data-testid="{testid}"]')
            for index in range(controls.count()):
                self.assertTrue(
                    controls.nth(index).is_disabled(),
                    f"{testid} should be disabled for viewer")

    def _exercise_viewer_fail_closed(self) -> None:
        _seed_turn(self.root_a, turn_id="trn-viewer-approval", project_id=_PROJECT_A,
                   head=self.head_a, status="awaiting_approval")
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        state = self._prepare_viewer_page(page)
        target = self.base + f"/?project={_PROJECT_A}"
        page.goto(target, wait_until="domcontentloaded")
        page.wait_for_selector('[data-testid="f0-nav-tasks"]')
        page.click('[data-testid="f0-nav-tasks"]')
        page.wait_for_timeout(350)
        self.assertEqual(len(state["held"]), 1)
        self.assertEqual(
            self._sensitive_requests(mon), [],
            "sensitive GET fired while initial snapshot was delayed")
        state["held"].pop(0).continue_()
        page.wait_for_selector('[data-testid="f3-viewer-readonly-banner"]', state="visible")
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f3-help-section\"]')"
            "?.textContent || '').includes('当前为只读视图，求助正文与代码差异已按权限隐藏')")
        self._wait_count(page, '[data-testid="f3-approval-row"]', 1)
        self._assert_viewer_write_controls_disabled(page)
        page.click('[data-testid="f3-tab-sessions"]')
        page.wait_for_selector('[data-testid="f3-sessions-panel"]', state="visible")
        row = page.locator(
            f'[data-testid="f3-session-row"][data-session-id="{_SESSION_ACTIVE}"]')
        row.wait_for(state="visible")
        page.wait_for_selector('[data-testid="f3-turn-cancel-btn"]', state="visible")
        self._assert_viewer_write_controls_disabled(page)
        with page.expect_response(
            lambda r: r.request.method == "GET"
            and _path_of(r.url) == f"/api/v1/sessions/{_SESSION_ACTIVE}"
        ):
            row.locator('[data-testid="f3-session-open-btn"]').click()
        page.wait_for_selector('[data-testid="f3-session-sheet"]', state="visible")
        page.wait_for_selector(
            '[data-testid="f3-session-sheet"] [data-testid="f3-session-continue-btn"]',
            state="attached")
        self._assert_viewer_write_controls_disabled(page)
        page.keyboard.press("Escape")
        page.wait_for_selector('[data-testid="f3-session-sheet"]', state="detached")
        self._switch_project(page, _PROJECT_B)
        page.wait_for_selector('[data-testid="f3-viewer-readonly-banner"]', state="visible")
        self._wait_count(page, '[data-testid="f3-session-row"]', 0)
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f3-sessions-panel\"]')"
            "?.textContent || '').includes('当前筛选条件下暂无会话')")
        page.click('[data-testid="f3-tab-inbox"]')
        page.wait_for_selector('[data-testid="f3-action-inbox-panel"]', state="visible")
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f3-help-section\"]')"
            "?.textContent || '').includes('当前为只读视图')")
        page.click('[data-testid="f3-tab-sessions"]')
        page.wait_for_selector('[data-testid="f3-sessions-panel"]', state="visible")
        self._wait_count(page, '[data-testid="f3-session-row"]', 0)
        page.click('[data-testid="f3-tab-inbox"]')
        page.wait_for_selector('[data-testid="f3-action-inbox-panel"]', state="visible")
        page.click('[data-testid="f0-nav-workbench"]')
        page.wait_for_selector('[data-testid="f3-viewer-readonly-banner"]', state="visible")
        for testid in ("f3-dispatch-toggle-btn", "f3-quick-dispatch-submit"):
            self.assertTrue(
                page.locator(f'[data-testid="{testid}"]').is_disabled(),
                f"{testid} should be disabled for viewer")
        page.click('[data-testid="f0-nav-tasks"]')
        page.wait_for_selector('[data-testid="f3-action-inbox-panel"]', state="visible")
        self.assertEqual(self._sensitive_requests(mon), [])
        forbidden = [item for item in mon["responses"] if item["status"] == 403]
        self.assertEqual(forbidden, [])
        snapshot_reqs = self._requests_for(mon, "/api/v1/snapshot")
        self.assertTrue(snapshot_reqs)
        self.assertTrue(any(
            rec["headers"].get("authorization", "").startswith("Bearer ")
            for rec in snapshot_reqs))
        self.assertTrue(any(
            not rec["headers"].get("x-synodx-session-token") for rec in snapshot_reqs))
        self._assert_clean(mon)

    @staticmethod
    def _sensitive_requests(mon: dict) -> list[dict]:
        return [rec for rec in mon["requests"] if rec["path"] in _SENSITIVE_PATHS]

    def test_project_switch_resets_state_and_viewer_readonly_fail_closed_zero_unredacted_calls(
        self,
    ) -> None:
        self._exercise_owner_project_switch()
        self._exercise_viewer_fail_closed()

    def _assert_zero_sensitive_since(self, mon: dict, mark: int) -> None:
        for path in _SENSITIVE_PATHS:
            matched = [rec for rec in mon["requests"][mark:] if rec["path"] == path]
            self.assertEqual(
                matched, [], f"unexpected sensitive GET {path} during delayed snapshot window")

    def _assert_tasks_write_controls_disabled(self, page) -> None:
        for testid in (
            "f3-intake-text", "f3-intake-as-help", "f3-intake-mode", "f3-intake-submit",
        ):
            controls = page.locator(f'[data-testid="{testid}"]')
            self.assertGreater(controls.count(), 0, testid)
            for index in range(controls.count()):
                self.assertTrue(controls.nth(index).is_disabled(), testid)

    def _assert_no_enabled_tasks_write_controls(self, page) -> None:
        test_ids = (
            "f3-intake-text", "f3-intake-as-help", "f3-intake-mode", "f3-intake-submit",
            "f3-help-resolve-btn", "f3-approve-once", "f3-approve-session",
            "f3-approve-deny", "f3-grant-revoke-btn",
        )
        for testid in test_ids:
            controls = page.locator(f'[data-testid="{testid}"]')
            for index in range(controls.count()):
                self.assertTrue(
                    controls.nth(index).is_disabled(),
                    f"{testid} must stay disabled or absent during delayed snapshot")

    def _hold_project_a_snapshot_window(self, page) -> dict:
        state = {
            "released": False, "snapshots": [], "events": [], "held_at": 0.0,
        }

        def handler(route) -> None:
            request = route.request
            path = _path_of(request.url)
            same_project = _url_query_first(request.url, "project") == _PROJECT_A
            if same_project and not state["released"]:
                if path == "/api/v1/snapshot" and request.method == "GET":
                    if not state["snapshots"]:
                        state["held_at"] = time.monotonic()
                    state["snapshots"].append(route)
                    return
                if path == "/api/v1/events":
                    state["events"].append(route)
                    return
            route.continue_()

        page.route(self.base + "/**", handler)
        return state

    def _wait_project_b_sensitive_ready(self, page) -> None:
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f3-help-section\"]')"
            "?.textContent || '').includes('当前筛选条件下暂无求助')")
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f3-intake-history\"]')"
            "?.textContent || '').includes('暂无需求录入记录')")

    def _release_delayed_project_a_snapshot(self, page, state: dict) -> None:
        state["released"] = True
        snapshots = state["snapshots"]
        with page.expect_response(
            lambda r: _path_of(r.url) == "/api/v1/snapshot"
            and _url_query_first(r.url, "project") == _PROJECT_A
            and r.status == 200
        ):
            snapshots[0].continue_()
        for route in snapshots[1:]:
            route.continue_()
        while state["events"]:
            state["events"].pop(0).continue_()

    def _exercise_owner_project_switch_a_b_a_delayed(self) -> None:
        self._create_help(_STALE_HELP_TITLE, "项目甲待答复问题")
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_app(page, _PROJECT_A)
        self._open_tasks(page, tab="inbox")
        page.wait_for_selector('[data-testid="f3-help-card"]', state="visible")
        self._wait_enabled(page, '[data-testid="f3-intake-text"]')
        self._switch_project(page, _PROJECT_B)
        self._wait_project_b_sensitive_ready(page)
        state = self._hold_project_a_snapshot_window(page)
        mark = len(mon["requests"])
        page.select_option("#f0-project-switcher", _PROJECT_A)
        self.assertTrue(self._wait_until(page, lambda: bool(state["snapshots"]), 8.0))
        page.wait_for_function(
            "() => { const el = document.querySelector('[data-testid=\"f3-intake-text\"]');"
            " return !el || el.disabled; }")
        page.wait_for_function(
            "() => (document.querySelector('main')?.textContent || '')"
            ".includes('正在加载实时快照')")
        self._assert_no_enabled_tasks_write_controls(page)
        self._assert_zero_sensitive_since(mon, mark)
        elapsed = time.monotonic() - state["held_at"]
        page.wait_for_timeout(int(max(0.0, 0.6 - elapsed) * 1000) + 50)
        self._assert_zero_sensitive_since(mon, mark)
        self._assert_no_enabled_tasks_write_controls(page)
        baseline = len(self._sensitive_requests(mon))
        self._release_delayed_project_a_snapshot(page, state)
        page.wait_for_selector('[data-testid="f3-help-card"]', state="visible")
        self._wait_enabled(page, '[data-testid="f3-intake-text"]')
        self.assertTrue(self._wait_until(
            page, lambda: len(self._sensitive_requests(mon)) > baseline, 10.0))
        self._assert_clean(mon)

    def _hold_events_and_strip_snapshot_project_id(
        self, page, *, blank: bool = False,
    ) -> dict:
        state = {"events": []}

        def handler(route) -> None:
            request = route.request
            path = _path_of(request.url)
            if path == "/api/v1/events":
                state["events"].append(route)
                return
            if path == "/api/v1/snapshot" and request.method == "GET":
                fetched = route.fetch()
                payload = fetched.json()
                if isinstance(payload, dict):
                    if blank:
                        payload["project_id"] = ""
                    else:
                        payload.pop("project_id", None)
                route.fulfill(response=fetched, body=json.dumps(payload, ensure_ascii=False))
                return
            route.continue_()

        page.route(self.base + "/**", handler)
        return state

    def _exercise_snapshot_without_project_id_fail_closed(self) -> None:
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._hold_events_and_strip_snapshot_project_id(page)
        self._open_app(page, _PROJECT_A)
        page.click('[data-testid="f0-nav-tasks"]')
        page.wait_for_selector('[data-testid="f3-tasks-summary"]', state="visible")
        self.assertTrue(self._wait_until(page, lambda: any(
            item["path"] == "/api/v1/snapshot" and item["status"] == 200
            for item in mon["responses"]), 10.0))
        page.wait_for_timeout(400)
        self.assertEqual(self._sensitive_requests(mon), [])
        self._assert_tasks_write_controls_disabled(page)
        self._assert_clean(mon)

    def _exercise_default_route_invalid_project_id_fail_closed(
        self, *, blank: bool,
    ) -> None:
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._hold_events_and_strip_snapshot_project_id(page, blank=blank)
        page.goto(self.base + "/", wait_until="domcontentloaded")
        page.wait_for_selector('[data-testid="f0-nav-workbench"]')
        page.click('[data-testid="f0-nav-tasks"]')
        page.wait_for_selector('[data-testid="f3-tasks-summary"]', state="visible")
        self.assertTrue(self._wait_until(page, lambda: any(
            item["path"] == "/api/v1/snapshot" and item["status"] == 200
            for item in mon["responses"]), 10.0))
        page.wait_for_timeout(400)
        self._assert_zero_sensitive_since(mon, 0)
        self._assert_tasks_write_controls_disabled(page)
        self._assert_no_enabled_tasks_write_controls(page)
        self._assert_clean(mon)

    def test_owner_project_switch_a_b_a_delayed_snapshot_zero_sensitive_get(self) -> None:
        self._exercise_owner_project_switch_a_b_a_delayed()
        self._exercise_snapshot_without_project_id_fail_closed()

    def test_default_route_missing_or_blank_snapshot_project_id_zero_sensitive_get(self) -> None:
        for blank in (False, True):
            with self.subTest(blank=blank):
                self._exercise_default_route_invalid_project_id_fail_closed(blank=blank)

    def _hold_routing_once(self, page) -> dict:
        state = {"armed": True, "held": []}

        def handler(route) -> None:
            request = route.request
            if (state["armed"] and request.method == "GET"
                    and _path_of(request.url) == "/api/v1/scheduler/routing"):
                state["armed"] = False
                state["held"].append(route)
                return
            route.continue_()

        page.route(self.base + "/**", handler)
        return state

    def _fail_routing_requests(self, page) -> dict:
        state = {"count": 0}

        def handler(route) -> None:
            request = route.request
            if (request.method == "GET"
                    and _path_of(request.url) == "/api/v1/scheduler/routing"):
                state["count"] += 1
                route.fulfill(status=500, body="")
                return
            route.continue_()

        page.route(self.base + "/**", handler)
        return state

    def _exercise_quick_dispatch_routing_delay(self) -> None:
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        state = self._hold_routing_once(page)
        self._open_app(page, _PROJECT_A)
        form = page.locator('[data-testid="f3-quick-dispatch-form"]')
        form.wait_for(state="visible")
        page.fill('[data-testid="f3-quick-prompt-input"]', "路由延迟期间不应提交")
        self.assertTrue(self._wait_until(page, lambda: bool(state["held"]), 10.0))
        page.wait_for_timeout(150)
        self.assertTrue(page.locator('[data-testid="f3-quick-dispatch-submit"]').is_disabled())
        self.assertIn("正在核验实时版本", form.inner_text())
        work_option = page.locator('[data-testid="f3-quick-mode-select"] option[value="work"]')
        self.assertTrue(work_option.is_disabled())
        self.assertEqual(self._requests_for(mon, "/api/v1/turns"), [])
        with page.expect_response(
            lambda r: r.request.method == "GET"
            and _path_of(r.url) == "/api/v1/scheduler/routing"
            and r.status == 200
        ):
            state["held"].pop(0).continue_()
        self._wait_enabled(page, '[data-testid="f3-quick-dispatch-submit"]')
        self.assertEqual(self._requests_for(mon, "/api/v1/turns"), [])
        self._assert_clean(mon)

    def _exercise_quick_dispatch_routing_error(self) -> None:
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        state = self._fail_routing_requests(page)
        self._open_app(page, _PROJECT_A)
        form = page.locator('[data-testid="f3-quick-dispatch-form"]')
        form.wait_for(state="visible")
        page.fill('[data-testid="f3-quick-prompt-input"]', "路由失败期间不应提交")
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f3-quick-dispatch-form\"]')"
            "?.textContent || '').includes('获取实时版本失败')")
        self.assertGreater(state["count"], 0)
        self.assertTrue(page.locator('[data-testid="f3-quick-dispatch-submit"]').is_disabled())
        work_option = page.locator('[data-testid="f3-quick-mode-select"] option[value="work"]')
        self.assertTrue(work_option.is_disabled())
        self.assertIn("实时版本核验失败", form.inner_text())
        self.assertEqual(self._requests_for(mon, "/api/v1/turns"), [])
        self._assert_clean(mon, allowed_console=("500", "Internal Server Error"))

    def _exercise_quick_dispatch_no_live_revision(self) -> None:
        git_dir = self.root_b / ".git"
        if git_dir.exists():
            git_dir.rename(self.root_b / ".git-disabled")
        from tests._owner_auth_helper import write_active_test_config
        non_git_cfg = self.root_b / ".synodx" / "project-config.json"
        write_active_test_config(self.root_b, {
            "schema": "project-coop-config/1", "project_id": _PROJECT_B,
        }, config_path=non_git_cfg, project_id=_PROJECT_B, key_path=self._owner_key_path)
        register_onboarded_project(
            _PROJECT_B, self.root_b, non_git_cfg, "active", 0,
            registry_path=self.registry_path)
        status, snapshot = self._http(f"/api/v1/snapshot?project={_PROJECT_B}")
        self.assertEqual(status, 200, snapshot)
        effective = (snapshot.get("config_view") or {}).get("effective") or {}
        self.assertEqual(effective.get("mode"), "active")
        status, routing = self._http(f"/api/v1/scheduler/routing?project={_PROJECT_B}")
        self.assertEqual(status, 200, routing)
        row_b = next((item for item in routing.get("projects") or []
                      if item.get("project_id") == _PROJECT_B), {})
        self.assertIsNone(row_b.get("live_revision"))
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_app(page, _PROJECT_B)
        form = page.locator('[data-testid="f3-quick-dispatch-form"]')
        form.wait_for(state="visible")
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f3-quick-dispatch-form\"]')"
            "?.textContent || '').includes('项目暂无有效提交版本')")
        work_option = page.locator('[data-testid="f3-quick-mode-select"] option[value="work"]')
        self.assertTrue(work_option.is_disabled())
        self.assertIn("项目暂无有效提交版本", work_option.inner_text())
        self.assertEqual(
            page.locator('[data-testid="f3-quick-mode-select"]').input_value(), "ask")
        page.fill('[data-testid="f3-quick-prompt-input"]', "无有效提交版本时仅允许只读分析")
        self._wait_enabled(page, '[data-testid="f3-quick-dispatch-submit"]')
        with page.expect_response(
            lambda r: _is_post_to(r, "/api/v1/turns")
        ) as info:
            page.click('[data-testid="f3-quick-dispatch-submit"]')
        response = info.value
        self.assertEqual(response.status, 200)
        body = json.loads(response.request.post_data or "{}")
        self.assertEqual(body.get("mode"), "ask")
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f3-quick-dispatch-status\"]')"
            "?.textContent || '').includes('已入队回合')")
        self.assertEqual(self._requests_for(mon, "/api/v1/scheduler/dispatch"), [])
        self._assert_clean(mon)

    def test_quick_dispatch_blocks_work_without_live_revision_and_blocks_loading_error(
        self,
    ) -> None:
        self._exercise_quick_dispatch_routing_delay()
        self._exercise_quick_dispatch_routing_error()
        self._exercise_quick_dispatch_no_live_revision()

    def _seed_sessions_beyond_first_page(self) -> str:
        rows = [
            _session_record(
                f"sess-active-{index:02d}", _PROJECT_A, "active", 1700000000 + index)
            for index in range(1, 51)
        ]
        resumable_id = "sess-resumable-51"
        rows.append(_session_record(resumable_id, _PROJECT_A, "resumable", 1600000000))
        _seed_session_ledger(self.root_a, rows)
        return resumable_id

    def _assert_sessions_first_page_api(self, resumable_id: str) -> None:
        status, payload = self._http(
            f"/api/v1/sessions?project={_PROJECT_A}&limit=50&offset=0")
        self.assertEqual(status, 200, payload)
        rows = payload.get("sessions") or []
        self.assertEqual(len(rows), 50)
        self.assertEqual(payload.get("total"), 51)
        self.assertEqual((payload.get("bucket_counts") or {}).get("resumable"), 1)
        self.assertTrue(all(row.get("lifecycle_bucket") == "active" for row in rows))
        self.assertNotIn(resumable_id, [row.get("session_id") for row in rows])

    def test_sessions_pagination_beyond_50_exposes_51st_resumable_session(self) -> None:
        resumable_id = self._seed_sessions_beyond_first_page()
        self._assert_sessions_first_page_api(resumable_id)
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_app(page, _PROJECT_A)
        self._open_tasks(page, tab="sessions")
        self._wait_count(page, '[data-testid="f3-session-row"]', 50)
        resumable_bucket = page.locator('[data-testid="f3-bucket-resumable"]')
        self.assertIn("可续作 1", resumable_bucket.inner_text())
        self.assertIn(
            "已加载 50 / 共 51 条",
            page.locator('[data-testid="f3-sessions-loaded-count"]').inner_text())
        with page.expect_response(
            lambda r: r.request.method == "GET"
            and _path_of(r.url) == "/api/v1/sessions"
            and _url_query_first(r.url, "offset") == "50"
            and r.status == 200
        ):
            resumable_bucket.click()
        row = page.locator(
            f'[data-testid="f3-session-row"][data-session-id="{resumable_id}"]')
        row.wait_for(state="visible")
        self._wait_count(page, '[data-testid="f3-session-row"]', 1)
        self.assertIn(resumable_id, row.inner_text())
        self.assertTrue(any(
            rec["path"] == "/api/v1/sessions" and _query_first(rec, "offset") == "50"
            for rec in mon["requests"]))
        with page.expect_response(
            lambda r: r.request.method == "GET"
            and _path_of(r.url) == f"/api/v1/sessions/{resumable_id}"
            and r.status == 200
        ):
            row.locator('[data-testid="f3-session-open-btn"]').click()
        sheet = page.locator('[data-testid="f3-session-sheet"]')
        sheet.wait_for(state="visible")
        sheet_text = sheet.inner_text()
        self.assertIn(resumable_id, sheet_text)
        self.assertIn("生命周期与元数据", sheet_text)
        self._assert_clean(mon)


if __name__ == "__main__":
    unittest.main()
