"""Real-backend headless Playwright E2E acceptance for Slice F-1 Perfetto canvas."""

from __future__ import annotations

import http.client
import json
import os
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit
from urllib.request import ProxyHandler, Request, build_opener

from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.orchestration.projects.onboarded_project_registry import register_onboarded_project
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.orchestration.plan_review.plan_cross_review_engine import finalize_plan_review, freeze_plan_candidate, seal_r1_and_start_r2, start_blind_round1, submit_r1_review

_REQUIRE_PLAYWRIGHT = os.environ.get("COOP_REQUIRE_PLAYWRIGHT") == "1"
_PLAYWRIGHT_IMPORT_ERROR: Exception | None = None
try:
    from playwright.sync_api import sync_playwright
except (ImportError, ModuleNotFoundError) as exc:  # pragma: no cover - optional dependency
    sync_playwright = None
    _PLAYWRIGHT_IMPORT_ERROR = exc

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SESSION_TOKEN = "f1-perfetto-e2e-token"
_PROJECT_A, _PROJECT_B = "proj-alpha", "proj-beta"
_ENV_KEYS = (
    "SYNODX_NO_BROWSER",
    "SYNODX_WATCHDOG_TELEMETRY_PATH",
    "SYNODX_DASHBOARD_SERVICE_PATH",
    "SYNODX_DASHBOARD_UI",
)
_TASK_TIMED = "统一时间线 · 正向对照"
_TASK_UNTIMED = "统一时间线 · 无时间戳反例"
_TASK_LANES = "统一时间线 · 多阶段泳道验收"
_TASK_ZERO = "统一时间线 · 瞬时与无时间戳边界"
_WP_TITLE_A = "实现层 · 建立统一语义时间线基线"
_WP_TITLE_B = "验证层 · 全量隔离回归验证"
_REVIEW_TITLE = "评审层 · 核查统一语义时间线"
_SLICE_TITLE = "切片刻画"
_POLICY = "d" * 64
_SHA_1, _SHA_2 = "a" * 64, "b" * 64
_SHA_A, _SHA_B = "a" * 40, "b" * 40
_BASE_COMMIT, _GOAL_DIGEST = "e" * 40, "f" * 64
_TRACE_SECRETS = (
    "d-exec-slice-timed", "d-review-slice-timed", "slice-timed", "run-timed",
    "req-timed", "WP-A", "WP-B", "pool-secret", "model-secret",
    "group:WP-A", _WP_TITLE_A, _REVIEW_TITLE, _SLICE_TITLE,
)
_CANVAS_SECRETS = (
    "d-exec-wp-a", "d-exec-wp-b", "slice-lanes", "run-lanes", "req-lanes",
    "WP-A", "WP-B", "pool-secret", "model-secret", _WP_TITLE_A, _WP_TITLE_B,
    _TASK_LANES, _SLICE_TITLE,
)


def _opener():
    return build_opener(ProxyHandler({}))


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


def _request_record(request) -> dict:
    parsed = urlsplit(request.url)
    return {
        "url": request.url, "path": parsed.path, "query": parse_qs(parsed.query),
        "headers": {k.lower(): v for k, v in request.headers.items()},
        "method": request.method,
    }


def _query_first(rec: dict, key: str, default: str = "") -> str:
    return (rec["query"].get(key) or [default])[0]


def _limit_rewrite(path_suffix: str, limit: int):
    """Pass-through URL rewriter that only forces limit on real backend calls."""
    def rewrite(route) -> bool:
        parsed = urlsplit(route.request.url)
        if not parsed.path.endswith(path_suffix):
            return False
        qs = parse_qs(parsed.query, keep_blank_values=True)
        qs["limit"] = [str(limit)]
        route.continue_(url=urlunsplit(parsed._replace(query=urlencode(qs, doseq=True))))
        return True
    return rewrite


def _prepare_trace_root(root: Path) -> None:
    (root / ".git").mkdir(parents=True, exist_ok=True)
    _write_json(root / "coordination" / "project-workflow.json", {
        "schema": "project-business-workflow/1", "swimlanes": [], "workflow_stages": [],
    })
    runtime = resolve_project_runtime_dir(root)
    runtime.mkdir(parents=True, exist_ok=True)


def _write_telemetry(root: Path, records: list[dict]) -> None:
    runtime = resolve_project_runtime_dir(root)
    runtime.mkdir(parents=True, exist_ok=True)
    path = runtime / "dispatch-telemetry.jsonl"
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if existing and not existing.endswith("\n"):
        existing += "\n"
    lines = [json.dumps(record, ensure_ascii=False) for record in records]
    path.write_text(existing + "\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _exec_record(dispatch_id: str, *, wp_id: str, slice_id: str, run_id: str,
                 ts_ms: int, wp_title: str, duration_ms: int = 50,
                 role: str = "EXEC-E2", attempt_index: int = 1) -> dict:
    return {
        "ts_ms": ts_ms, "duration_ms": duration_ms, "dispatch_id": dispatch_id,
        "attempt_index": attempt_index, "pool": "pool-secret", "model": "model-secret",
        "role": role, "ok": True, "project_id": _PROJECT_A, "slice_id": slice_id,
        "wp_id": wp_id, "run_id": run_id, "wp_title": wp_title, "slice_title": _SLICE_TITLE,
    }


def _audit_receipt(slice_id: str, wp_id: str, anchor: str, *,
                   dispatch_id: str | None = None, role: str = "REVIEW-1",
                   verdict: str = "PASS") -> dict:
    receipt = {
        "schema": "wp-audit-receipt/1", "slice_id": slice_id, "wp_id": wp_id,
        "effective_policy_digest": _POLICY, "code_anchor_commit": anchor,
        "verdict": verdict,
        "seat": {"role": role, "pool": "pool-secret", "model": "model-secret"},
    }
    if dispatch_id:
        receipt["dispatch_id"] = dispatch_id
    return receipt


def _seed_manifest_task(root: Path, req_name: str, *, slice_id: str, run_id: str,
                        title: str, commits: list[dict], records: list[dict],
                        work_packages: dict | None = None,
                        result: dict | None = None) -> Path:
    req_dir = root / "coordination" / "requests" / req_name
    req_dir.mkdir(parents=True, exist_ok=True)
    manifest_commits = []
    for idx, item in enumerate(commits):
        receipt_rel = f"receipt-{idx}.json"
        _write_json(req_dir / receipt_rel, {"dispatch_id": item["dispatch_id"]})
        manifest_commits.append({
            "wp_id": item["wp_id"], "commit": item["sha"], "receipt_path": receipt_rel,
        })
    manifest = {
        "schema": "dispatch-governance-manifest/1", "project_id": _PROJECT_A,
        "slice_id": slice_id, "run_id": run_id, "title": title,
        "effective_policy_digest": _POLICY, "commits": manifest_commits,
    }
    if work_packages:
        manifest["work_packages"] = work_packages
    _write_json(req_dir / "dispatch-manifest.json", manifest)
    if result is not None:
        payload = {"request_id": req_name, "project_id": _PROJECT_A, "run_id": run_id}
        payload.update(result)
        _write_json(req_dir / "result.json", payload)
    _write_telemetry(root, records)
    return req_dir


def _seed_timed_task(root: Path, *, req_name: str = "req-timed",
                     slice_id: str = "slice-timed", run_id: str = "run-timed",
                     title: str = _TASK_TIMED, timed_review: bool = True) -> Path:
    exec_did, review_did = "d-exec-" + slice_id, "d-review-" + slice_id
    records = [_exec_record(
        exec_did, wp_id="WP-A", slice_id=slice_id, run_id=run_id,
        ts_ms=100000, wp_title=_WP_TITLE_A,
    )]
    if timed_review:
        records.append(_exec_record(
            review_did, wp_id="WP-A", slice_id=slice_id, run_id=run_id,
            ts_ms=105000, duration_ms=10, role="REVIEW-1", wp_title=_REVIEW_TITLE,
        ))
    req_dir = _seed_manifest_task(
        root, req_name, slice_id=slice_id, run_id=run_id, title=title,
        commits=[{"wp_id": "WP-A", "sha": _SHA_A, "dispatch_id": exec_did}],
        records=records,
        work_packages={"WP-A": {"audit_seats": [{
            "role": "REVIEW-1", "blind": False, "audit_receipt_path": "audit-a.json",
        }]}},
    )
    _write_json(req_dir / "audit-a.json", _audit_receipt(
        slice_id, "WP-A", _SHA_A, dispatch_id=review_did if timed_review else None,
    ))
    return req_dir


def _seed_two_wp_task(root: Path) -> None:
    records = [
        _exec_record("d-exec-wp-a", wp_id="WP-A", slice_id="slice-lanes",
                     run_id="run-lanes", ts_ms=100000, wp_title=_WP_TITLE_A),
        _exec_record("d-exec-wp-b", wp_id="WP-B", slice_id="slice-lanes",
                     run_id="run-lanes", ts_ms=102000, duration_ms=60,
                     wp_title=_WP_TITLE_B),
    ]
    _seed_manifest_task(
        root, "req-lanes", slice_id="slice-lanes", run_id="run-lanes",
        title=_TASK_LANES,
        commits=[
            {"wp_id": "WP-A", "sha": _SHA_A, "dispatch_id": "d-exec-wp-a"},
            {"wp_id": "WP-B", "sha": _SHA_B, "dispatch_id": "d-exec-wp-b"},
        ],
        records=records,
    )


def _seed_simple_task(root: Path, idx: int, *, title: str,
                      status: str | None = None) -> tuple[str, str]:
    slice_id, run_id = f"slice-simple-{idx}", f"run-simple-{idx}"
    req_name = f"req-simple-{idx}"
    record = _exec_record(
        f"d-simple-{idx}", wp_id="WP-A", slice_id=slice_id, run_id=run_id,
        ts_ms=100000 + idx * 1000, wp_title=title,
    )
    result = None
    if status in ("succeeded", "failed"):
        raw = "completed" if status == "succeeded" else "failed"
        result = {"status": raw, "terminal_at": 200 + idx}
    elif status == "blocked":
        result = {"status": "blocked", "terminal_at": None}
    _seed_manifest_task(
        root, req_name, slice_id=slice_id, run_id=run_id, title=title,
        commits=[{"wp_id": "WP-A", "sha": f"{idx + 1:040x}", "dispatch_id": f"d-simple-{idx}"}],
        records=[record], result=result,
    )
    return f"{req_name}:{slice_id}", run_id


def _submission(seat: str, family: str, sha: str, *,
                verdict: str = "PASS", findings: list[dict] | None = None) -> dict:
    return {
        "seat": seat, "origin_family": family, "actor_id": "actor-" + seat.lower(),
        "capability_tier": "tier_s1", "plan_sha256": sha, "verdict": verdict,
        "findings": findings or [],
    }


def _seed_real_plan(root: Path, req_name: str, *, plan_id: str, sha: str,
                    state: str, now_ts: int = 1_800_000_000,
                    findings: list[dict] | None = None) -> Path:
    directory = root / "coordination" / "requests" / req_name
    directory.mkdir(parents=True, exist_ok=True)
    ledger = directory / "plan-review-ledger.json"
    seats = ["REVIEW-1", "REVIEW-2", "SUP-1"]
    families = ["family-a", "family-b", "family-c"]
    freeze_plan_candidate(
        ledger, plan_id=plan_id, plan_sha256=sha, base_commit=_BASE_COMMIT,
        goal_digest=_GOAL_DIGEST, acceptance_criteria=["all required gates pass"],
        required_seats=seats, tainted_families=["author-family"],
        non_goals=["unrelated refactor"], cross_review_mode="on_disagreement",
        now_ts=now_ts,
    )
    start_blind_round1(ledger, plan_id=plan_id, now_ts=now_ts + 1)
    if state == "r1_blind":
        verdict = "CHANGES_REQUESTED" if findings else "PASS"
        submit_r1_review(
            ledger, plan_id=plan_id,
            submission=_submission(seats[0], families[0], sha, verdict=verdict, findings=findings),
            now_ts=now_ts + 2,
        )
    elif state == "approved":
        for idx, seat in enumerate(seats):
            submit_r1_review(
                ledger, plan_id=plan_id,
                submission=_submission(seat, families[idx], sha, verdict="PASS"),
                now_ts=now_ts + 2 + idx,
            )
        seal_r1_and_start_r2(ledger, plan_id=plan_id, now_ts=now_ts + 6)
        finalize_plan_review(
            ledger, plan_id=plan_id,
            receipt_path=directory / "plan-approval-receipt.json",
            now_ts=now_ts + 10,
        )
    else:
        raise ValueError(f"unsupported plan state: {state}")
    return directory


def _syn_task(key: str, run: str, title: str) -> dict:
    return {
        "task_id": key, "task_key": key, "run_version": run, "project_id": _PROJECT_A,
        "semantic_title": title, "status": "succeeded",
        "status_badge": {"code": "succeeded", "label": "已完成", "tone": "success"},
        "stage_progress": None, "started_at_ms": 1000, "duration_ms": 1000,
        "usage_summary": {"total_tokens": 1, "cost_state": "priced"},
        "projection_revision": "rev-syn-1", "raw_ids": {},
    }


def _syn_span(span_id: str, title: str, ts_ms: int = 100,
              duration_ms: int = 50) -> dict:
    return {
        "span_id": span_id, "stage_id": "execute", "lane_id": "lane-exec",
        "semantic_title": title, "subtitle": "VERDICT: PASS", "status": "ok",
        "status_badge": {"code": "ok", "label": "通过", "tone": "success"},
        "role_label": "开发实现", "role_badge": {"role": "executor", "label": "开发实现"},
        "ts_ms": ts_ms, "duration_ms": duration_ms,
        "cost": {"state": "priced", "usd": 0.08, "reason": None},
        "scheduling_evidence": None, "token_usage": None,
        "model_attribution": None, "evidence_refs": None, "raw_ids": {},
    }


def _syn_timeline(spans: list[dict], *, cursor: str | None = None,
                  has_more: bool = False, total: int | None = None,
                  task: dict | None = None) -> dict:
    return {
        "schema": "synodx-trace-unified/2", "task": task,
        "projection_revision": "rev-syn-1",
        "time_bounds": {"start_ms": 0, "end_ms": 1000, "duration_ms": 1000},
        "stage_tracks": [{
            "stage_id": "execute", "stage_label": "开发执行", "order": 1,
            "lanes": [{"lane_id": "lane-exec", "lane_label": "开发实现"}],
        }],
        "spans": spans, "flows": [], "cross_page_flows": [],
        "pagination": {
            "limit": 1, "offset": 0, "total": total or len(spans),
            "next_cursor": cursor, "has_more": has_more,
            "drifted": False, "drift_reason": None,
        },
        "empty_state": None,
    }


def _syn_tasks() -> dict:
    tasks = [
        _syn_task("task-alpha", "run-1", _WP_TITLE_A),
        _syn_task("task-beta", "run-1", _TASK_ZERO),
        _syn_task("task-gamma", "run-2", _WP_TITLE_B),
    ]
    return {
        "schema": "synodx-trace-tasks-unified/2", "tasks": tasks, "total": len(tasks),
        "projection_revision": "rev-syn-1",
        "pagination": {
            "limit": 20, "offset": 0, "total": len(tasks), "next_cursor": None,
            "has_more": False, "drifted": False, "drift_reason": None,
        },
        "empty_state": None,
    }


class _SynFixture:
    """Narrow synthetic API fixture used only for the stale-pagination race test."""

    def __init__(self, timeline_fn):
        self.timeline_fn = timeline_fn
        self.tasks = _syn_tasks()
        self.held = []
        self.hold_predicate = None

    def install(self, page) -> None:
        page.route("**/api/v1/**", self._route)

    def _route(self, route) -> None:
        rec = _request_record(route.request)
        if rec["path"] == "/api/v1/events":
            route.fulfill(status=200, content_type="text/event-stream; charset=utf-8",
                          body=": ok\n\n")
            return
        if rec["path"] == "/api/v1/trace/tasks":
            body = json.dumps(self.tasks, ensure_ascii=False)
            route.fulfill(status=200, content_type="application/json; charset=utf-8", body=body)
            return
        if rec["path"] == "/api/v1/trace/timeline":
            if self.hold_predicate and self.hold_predicate(rec):
                self.held.append(route)
                return
            status, payload = self.timeline_fn(rec)
            route.fulfill(status=status, content_type="application/json; charset=utf-8",
                          body=json.dumps(payload, ensure_ascii=False))
            return
        route.continue_()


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


class FrontendF1PerfettoTraceE2ETests(unittest.TestCase, _SandboxServerMixin):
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

    def _http(self, path: str, body: dict | None = None, *, token: str | None = _SESSION_TOKEN):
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

    def _pair_device(self, role: str) -> str:
        status, challenge = self._http("/api/v1/pair/challenge", {"role": role, "ttl_sec": 60})
        self.assertEqual(status, 200, challenge)
        status, paired = self._http("/api/v1/pair/complete", {
            "challenge_id": challenge["challenge_id"],
            "one_time_code": challenge["one_time_code"],
            "device_label": role + "-e2e",
        }, token=None)
        self.assertEqual(status, 200, paired)
        return paired["device_token"]

    def _monitors(self, page) -> dict:
        mon = {"console": [], "pageerror": [], "external": [], "requests": [],
               "responses": [], "downloads": []}
        page.on("console", lambda m: mon["console"].append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: mon["pageerror"].append(str(e)))
        page.on("request", lambda r: self._note_request(mon, r))
        page.on("response", lambda r: mon["responses"].append({
            "path": urlsplit(r.url).path, "status": r.status, "response": r,
        }) if "/api/v1/" in r.url else None)
        page.on("download", lambda d: mon["downloads"].append(d))
        return mon

    def _note_request(self, mon: dict, request) -> None:
        mon["requests"].append(_request_record(request))
        url = request.url
        if url.startswith(("http://", "https://")) and not url.startswith(self.base) \
                and not url.startswith("http://proxy.test"):
            mon["external"].append(url)

    def _assert_clean(self, mon: dict) -> None:
        self.assertEqual(mon["external"], [], f"external requests: {mon['external']}")
        self.assertEqual(mon["console"], [], f"console errors: {mon['console']}")
        self.assertEqual(mon["pageerror"], [], f"page errors: {mon['pageerror']}")

    def _response_blob(self, mon: dict) -> str:
        chunks = []
        for item in mon["responses"]:
            if item["status"] != 200:
                continue
            if "/trace/" not in item["path"] and "plan-reviews" not in item["path"]:
                continue
            try:
                chunks.append(item["response"].text())
            except Exception as exc:  # pragma: no cover - diagnostic only
                if item["response"].request.failure is not None:
                    continue
                if (
                    "No data found for resource with given identifier" in str(exc)
                    and any(
                        other is not item
                        and other["path"] == item["path"]
                        and other["status"] == 200
                        for other in mon["responses"]
                    )
                ):
                    continue
                chunks.append(f"__UNREADABLE__:{type(exc).__name__}:{exc}")
        return "\n".join(chunks)

    def _assert_no_leaks(self, mon: dict, page, secrets: tuple[str, ...],
                         *, require_api: bool = True) -> None:
        api_blob = self._response_blob(mon)
        if require_api:
            self.assertTrue(api_blob.strip(), "no captured API response body")
            self.assertNotIn("__UNREADABLE__", api_blob)
        blob = page.content() + "\n" + api_blob
        for secret in secrets:
            self.assertNotIn(secret, blob, f"viewer leaked {secret}")

    def _open_flow(self, page, *, role: str = "owner", project: str | None = None,
                   query: str = "", tab: str = "f1-tab-trace", rewrite=None) -> None:
        if role != "owner":
            token = self._pair_device(role)
            page.add_init_script(
                "try { localStorage.setItem('synodx_device_token', "
                + json.dumps(token) + "); } catch (err) {}")
            page.context.add_cookies([{
                "name": "synodx_device_token", "value": token, "url": self.base,
            }])
            no_meta_html = re.sub(
                r'<meta name="coop-session-token"[^>]*>', "",
                _opener().open(self.base + "/", timeout=20).read().decode("utf-8"), count=1)
            page.route(
                self.base + "/**",
                lambda route: self._viewer_route(route, no_meta_html, rewrite))
        elif rewrite is not None:
            page.route(self.base + "/**", lambda route: self._rewrite_route(route, rewrite))
        params = ([f"project={project}"] if project else []) + ([query] if query else [])
        target = self.base + "/" + ("?" + "&".join(params) if params else "")
        page.goto(target, wait_until="domcontentloaded")
        page.click('[data-testid="f0-nav-flow"]')
        page.wait_for_selector('[data-testid="f1-tab-trace"]')
        if tab == "f1-tab-plan":
            page.click('[data-testid="f1-tab-plan"]')
            page.wait_for_selector('[data-testid="f1-plan-list"]')
        else:
            page.wait_for_selector('[data-testid="f1-trace-canvas"]')

    @staticmethod
    def _viewer_route(route, no_meta_html: str, rewrite) -> None:
        if route.request.resource_type == "document":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=no_meta_html)
            return
        if rewrite is not None and rewrite(route):
            return
        route.continue_()

    @staticmethod
    def _rewrite_route(route, rewrite) -> None:
        if not rewrite(route):
            route.continue_()

    @staticmethod
    def _wait_until(page, predicate, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            page.wait_for_timeout(50)
        return bool(predicate())

    @staticmethod
    def _wait_item_count(page, selector: str, count: int,
                         timeout: int = 10000, *, exact: bool = False) -> None:
        page.wait_for_function(
            "(arg) => arg.exact"
            " ? document.querySelectorAll(arg.selector).length === arg.count"
            " : document.querySelectorAll(arg.selector).length >= arg.count",
            arg={"selector": selector, "count": count, "exact": exact}, timeout=timeout)

    def _select_hit(self, page, *, index: int = 0, span_id: str | None = None) -> str:
        if span_id is not None:
            hit = page.locator(f'[data-testid="f1-span-hit"][data-span-id="{span_id}"]')
        else:
            hit = page.locator('[data-testid="f1-span-hit"]').nth(index)
        hit.click()
        page.wait_for_selector('[data-testid="f1-span-inspector"]', state="visible")
        return hit.get_attribute("data-span-id") or ""

    def _click_task(self, page, *, index: int = 0) -> dict:
        item = page.locator('[data-testid="f1-task-item"]').nth(index)
        data = {
            "task_key": item.get_attribute("data-task-key") or "",
            "run_version": item.get_attribute("data-run-version") or "",
        }
        with page.expect_response(
            lambda r: "/api/v1/trace/timeline" in r.url
            and "task_key=" in r.url and r.status == 200
        ):
            item.click()
        page.wait_for_function(
            "(arg) => new URLSearchParams(window.location.search).get('trace_task') === arg.key",
            arg={"key": data["task_key"]})
        return data

    @staticmethod
    def _requests_for(mon: dict, suffix: str) -> list[dict]:
        return [rec for rec in mon["requests"] if rec["path"].endswith(suffix)]

    def _assert_inspector_unresolved(self, page) -> None:
        flows = page.locator('[data-testid="f1-inspector-flows"]')
        self.assertIn("跨页或未载入端点", flows.inner_text())
        self.assertEqual(page.locator('[data-testid="f1-flow-jump"]').count(), 0)

    def _assert_canvas_role(self, role: str) -> None:
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_flow(page, role=role)
        self._wait_item_count(page, '[data-testid="f1-task-item"]', 1)
        task = self._click_task(page)
        self._wait_item_count(page, '[data-testid="f1-span-hit"]', 2)
        page.wait_for_selector('[data-testid="f1-stage-toggle"]')
        self._assert_clean(mon)
        self.assertEqual(page.locator('[data-testid="f1-trace-canvas"]').count(), 1)
        box = page.locator('[data-testid="f1-trace-canvas"]').bounding_box()
        self.assertIsNotNone(box)
        self.assertGreater(box["width"], 100)
        self.assertGreater(box["height"], 20)
        self.assertEqual(page.locator('[data-testid*="dag"]').count(), 0)
        self.assertTrue(page.locator('[data-testid="f1-track-tree"]').is_visible())
        toggles = page.locator('[data-testid="f1-stage-toggle"]')
        self.assertEqual(toggles.count(), 2)
        hits = page.locator('[data-testid="f1-span-hit"]').all_inner_texts()
        task_titles = page.locator('[data-testid="f1-task-item"]').all_inner_texts()
        if role == "owner":
            self.assertIn(_TASK_LANES, " ".join(task_titles))
            self.assertTrue(any(_WP_TITLE_A in text for text in hits))
            self.assertTrue(any(_WP_TITLE_B in text for text in hits))
            tree = page.locator('[data-testid="f1-track-tree"]').inner_text()
            self.assertIn(_WP_TITLE_A, tree)
            self.assertIn(_WP_TITLE_B, tree)
            self.assertNotIn("cli_dispatch", " ".join(hits + task_titles))
            self.assertNotIn("exec-", " ".join(hits + task_titles))
        else:
            self.assertEqual(len(hits), 2)
            self.assertIn("执行时间线", page.locator('[data-testid="f1-track-tree"]').inner_text())
            self._assert_no_leaks(mon, page, _CANVAS_SECRETS, require_api=True)
            self.assertTrue(self._requests_for(mon, "/api/v1/trace/timeline"))
            self.assertEqual(
                _query_first(self._requests_for(mon, "/api/v1/trace/timeline")[-1], "task_key"),
                task["task_key"])
        toggles.first.click()
        self.assertEqual(toggles.first.get_attribute("aria-expanded"), "false")
        toggles.first.click()
        self.assertEqual(toggles.first.get_attribute("aria-expanded"), "true")
        page.click('[data-testid="f1-zoom-in"]')
        page.click('[data-testid="f1-zoom-out"]')
        page.click('[data-testid="f1-zoom-fit"]')
        flow_toggle = page.locator('[data-testid="f1-toggle-flows"]')
        self.assertEqual(flow_toggle.get_attribute("aria-pressed"), "true")
        flow_toggle.click()
        self.assertEqual(flow_toggle.get_attribute("aria-pressed"), "false")

    def test_real_backend_unified_canvas_multi_stage_split_owner_and_viewer(self) -> None:
        _prepare_trace_root(self.root_a)
        _seed_two_wp_task(self.root_a)
        for role in ("owner", "viewer"):
            with self.subTest(role=role):
                self._assert_canvas_role(role)

    def _run_project_cross_page(self, role: str) -> None:
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        rewriter = _limit_rewrite("/api/v1/trace/timeline", 1)
        self._open_flow(page, role=role, rewrite=rewriter)
        self._wait_item_count(page, '[data-testid="f1-span-hit"]', 1)
        span_id = self._select_hit(page, index=0)
        self._assert_inspector_unresolved(page)
        self.assertTrue(page.locator('[data-testid="f1-load-more"]').is_visible())
        page.click('[data-testid="f1-load-more"]')
        self._wait_item_count(page, '[data-testid="f1-span-hit"]', 2)
        span_id = self._select_hit(page, index=0, span_id=span_id)
        self.assertEqual(page.locator('[data-testid="f1-flow-jump"]').count(), 1)
        page.click('[data-testid="f1-flow-jump"]')
        expected = _REVIEW_TITLE if role == "owner" else "REVIEW"
        page.wait_for_function(
            "(text) => document.querySelector('[data-testid=\"f1-span-inspector\"]')"
            ".textContent.includes(text)", arg=expected)
        self._assert_clean(mon)
        timeline_reqs = self._requests_for(mon, "/api/v1/trace/timeline")
        self.assertTrue(any("cursor" in rec["query"] for rec in timeline_reqs))
        if role == "viewer":
            self.assertTrue(timeline_reqs[0]["headers"].get("authorization", "").startswith("Bearer "))
            self.assertNotIn("x-synodx-session-token", timeline_reqs[0]["headers"])
            self._assert_no_leaks(mon, page, _TRACE_SECRETS, require_api=True)

    def test_real_backend_project_level_cross_page_flows_owner_and_viewer(self) -> None:
        _prepare_trace_root(self.root_a)
        _seed_timed_task(self.root_a)
        for role in ("owner", "viewer"):
            with self.subTest(role=role):
                self._run_project_cross_page(role)

    def _run_task_cross_page(self, role: str) -> None:
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        rewriter = _limit_rewrite("/api/v1/trace/timeline", 1)
        self._open_flow(page, role=role, rewrite=rewriter)
        self._wait_item_count(page, '[data-testid="f1-task-item"]', 1)
        task = self._click_task(page)
        page.wait_for_selector('[data-testid="f1-load-more"]')
        self._wait_item_count(page, '[data-testid="f1-span-hit"]', 1)
        span_id = self._select_hit(page, index=0)
        self._assert_inspector_unresolved(page)
        page.click('[data-testid="f1-load-more"]')
        self._wait_item_count(page, '[data-testid="f1-span-hit"]', 2)
        self._select_hit(page, index=0, span_id=span_id)
        self.assertEqual(page.locator('[data-testid="f1-flow-jump"]').count(), 1)
        page.click('[data-testid="f1-flow-jump"]')
        expected = _REVIEW_TITLE if role == "owner" else "Item 2"
        page.wait_for_function(
            "(text) => document.querySelector('[data-testid=\"f1-span-inspector\"]')"
            ".textContent.includes(text)", arg=expected)
        self._assert_clean(mon)
        timeline_reqs = self._requests_for(mon, "/api/v1/trace/timeline")
        task_reqs = [rec for rec in timeline_reqs if "task_key" in rec["query"]]
        self.assertTrue(task_reqs)
        self.assertTrue(any("cursor" in rec["query"] for rec in task_reqs))
        for rec in task_reqs:
            self.assertEqual(_query_first(rec, "task_key"), task["task_key"])
            self.assertEqual(_query_first(rec, "run_version"), task["run_version"])
        if role == "owner":
            self.assertEqual(task["task_key"], "req-timed:slice-timed")
            self.assertEqual(task["run_version"], "run-timed")
        else:
            self.assertTrue(task["task_key"] and task["run_version"])
            self.assertEqual(timeline_reqs[0]["headers"].get("authorization", "").startswith("Bearer "), True)
            self.assertNotIn("x-synodx-session-token", timeline_reqs[0]["headers"])
            self._assert_no_leaks(mon, page, _TRACE_SECRETS, require_api=True)

    def test_real_backend_task_level_cross_page_flows_owner_and_viewer(self) -> None:
        _prepare_trace_root(self.root_a)
        _seed_timed_task(self.root_a)
        for role in ("owner", "viewer"):
            with self.subTest(role=role):
                self._run_task_cross_page(role)

    def _run_untimed_negative(self, role: str) -> None:
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        rewriter = _limit_rewrite("/api/v1/trace/timeline", 1)
        self._open_flow(page, role=role, rewrite=rewriter)
        self._wait_item_count(page, '[data-testid="f1-task-item"]', 1)
        self._click_task(page)
        page.wait_for_selector('[data-testid="f1-load-more"]')
        self._wait_item_count(page, '[data-testid="f1-span-hit"]', 1)
        span_id = self._select_hit(page, index=0)
        self._assert_inspector_unresolved(page)
        self.assertEqual(page.locator('[data-testid="f1-untimed-strip"]').count(), 0)
        page.click('[data-testid="f1-load-more"]')
        strip = page.locator('[data-testid="f1-untimed-strip"]')
        strip.wait_for(state="visible")
        self.assertIn("无时间戳节点", strip.inner_text())
        expected = "Audit REVIEW-1" if role == "owner" else "Item 2"
        self.assertIn(expected, strip.inner_text())
        self.assertEqual(page.locator('[data-testid="f1-flow-jump"]').count(), 0)
        self._select_hit(page, index=0, span_id=span_id)
        self._assert_inspector_unresolved(page)
        self.assertNotIn("NaN", page.content())
        self._assert_clean(mon)
        timeline_reqs = self._requests_for(mon, "/api/v1/trace/timeline")
        self.assertTrue(any("cursor" in rec["query"] for rec in timeline_reqs))
        if role == "viewer":
            self._assert_no_leaks(mon, page, _TRACE_SECRETS, require_api=True)

    def test_real_backend_untimed_review_negative_control_owner_and_viewer(self) -> None:
        _prepare_trace_root(self.root_a)
        _seed_timed_task(self.root_a, req_name="req-untimed", slice_id="slice-untimed",
                         run_id="run-untimed", title=_TASK_UNTIMED, timed_review=False)
        for role in ("owner", "viewer"):
            with self.subTest(role=role):
                self._run_untimed_negative(role)

    def test_ondemand_inspector_drawer_and_causal_flow_jump(self) -> None:
        _prepare_trace_root(self.root_a)
        _seed_timed_task(self.root_a)
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_flow(page)
        self._wait_item_count(page, '[data-testid="f1-task-item"]', 1)
        self._click_task(page)
        self._wait_item_count(page, '[data-testid="f1-span-hit"]', 2)
        self.assertEqual(page.locator('[data-testid="f1-span-inspector"]').count(), 0)
        hits = page.locator('[data-testid="f1-span-hit"]')
        target = next(i for i in range(hits.count())
                      if _WP_TITLE_A in hits.nth(i).inner_text())
        self._select_hit(page, index=target)
        inspector = page.locator('[data-testid="f1-span-inspector"]')
        self.assertIn(_WP_TITLE_A, inspector.inner_text())
        self.assertEqual(page.locator('[data-testid="f1-flow-jump"]').count(), 1)
        page.click('[data-testid="f1-flow-jump"]')
        page.wait_for_function(
            "(text) => document.querySelector('[data-testid=\"f1-span-inspector\"]')"
            ".textContent.includes(text)", arg=_REVIEW_TITLE)
        page.keyboard.press("Escape")
        page.wait_for_selector('[data-testid="f1-span-inspector"]', state="detached")
        self._assert_clean(mon)

    def test_real_backend_zero_timestamp_and_instant_span_safety(self) -> None:
        _prepare_trace_root(self.root_a)
        _seed_timed_task(self.root_a, req_name="req-zero", slice_id="slice-zero",
                         run_id="run-zero", title=_TASK_ZERO, timed_review=False)
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_flow(page)
        self._wait_item_count(page, '[data-testid="f1-task-item"]', 1)
        self._click_task(page)
        self._wait_item_count(page, '[data-testid="f1-span-hit"]', 1)
        strip = page.locator('[data-testid="f1-untimed-strip"]')
        strip.wait_for(state="visible")
        self.assertIn("Audit REVIEW-1", strip.inner_text())
        self.assertNotIn("NaN", page.content())
        self._select_hit(page, index=0)
        self.assertIn(_WP_TITLE_A, page.locator('[data-testid="f1-span-inspector"]').inner_text())
        self.assertEqual(page.locator('[data-testid="f1-flow-jump"]').count(), 0)
        box = page.locator('[data-testid="f1-trace-canvas"]').bounding_box()
        self.assertIsNotNone(box)
        self.assertGreater(box["width"], 100)
        self._assert_clean(mon)

    def test_task_selector_pagination_search_status_and_url_sync_real_backend(self) -> None:
        _prepare_trace_root(self.root_a)
        titles = [
            "实现层 · 建立统一语义时间线基线", "性能剖析 · 无时间戳节点归档",
            "跨家族终审 · 核查门禁规则", "方案冻结与交叉评审收口",
            "验证层 · 全量隔离回归验证",
        ]
        statuses = ["succeeded", "failed", "blocked", "succeeded", "unknown"]
        for idx, (title, status) in enumerate(zip(titles, statuses)):
            _seed_simple_task(self.root_a, idx, title=title, status=status)
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        rewriter = _limit_rewrite("/api/v1/trace/tasks", 2)
        self._open_flow(page, project=_PROJECT_A, rewrite=rewriter)
        self._wait_item_count(page, '[data-testid="f1-task-item"]', 2)
        self.assertTrue(page.locator('[data-testid="f1-tasks-load-more"]').is_visible())
        page.click('[data-testid="f1-tasks-load-more"]')
        self._wait_item_count(page, '[data-testid="f1-task-item"]', 4)
        page2_item = page.locator('[data-testid="f1-task-item"]').nth(2)
        semantic_title = page2_item.inner_text().splitlines()[0].strip()
        self._click_task(page, index=2)
        self.assertEqual(page.evaluate(
            "new URLSearchParams(window.location.search).get('project')"), _PROJECT_A)
        page.wait_for_selector('[data-testid="f1-span-hit"]')
        self.assertTrue(any(semantic_title in hit
                            for hit in page.locator('[data-testid="f1-span-hit"]').all_inner_texts()))
        page.click('[data-testid="f1-tasks-load-more"]')
        self._wait_item_count(page, '[data-testid="f1-task-item"]', 5)
        page.fill('[data-testid="f1-task-search"]', "终审")
        self._wait_item_count(page, '[data-testid="f1-task-item"]', 1, exact=True)
        last = self._requests_for(mon, "/api/v1/trace/tasks")[-1]
        self.assertNotIn("cursor", last["query"])
        self.assertIn("终审", page.locator('[data-testid="f1-task-item"]').first.inner_text())
        page.fill('[data-testid="f1-task-search"]', "")
        self._wait_item_count(page, '[data-testid="f1-task-item"]', 2, exact=True)
        page.get_by_role("button", name="已完成", exact=True).click()
        self.assertTrue(self._wait_until(page, lambda: any(
            _query_first(rec, "status") == "succeeded"
            for rec in self._requests_for(mon, "/api/v1/trace/tasks"))))
        self._wait_item_count(page, '[data-testid="f1-task-item"]', 2, exact=True)
        filtered = self._requests_for(mon, "/api/v1/trace/tasks")[-1]
        self.assertNotIn("cursor", filtered["query"])
        self._assert_clean(mon)

    def test_stale_pagination_cancellation_on_task_switch(self) -> None:
        def timeline_fn(rec: dict):
            task_key = _query_first(rec, "task_key")
            cursor = _query_first(rec, "cursor")
            if task_key == "task-beta":
                return 200, _syn_timeline([_syn_span("span-beta", _TASK_ZERO, 400, 20)])
            if cursor == "p2":
                return 200, _syn_timeline([_syn_span("span-stale", _WP_TITLE_B, 300, 10)])
            return 200, _syn_timeline(
                [_syn_span("span-a", _WP_TITLE_A, 100, 50)],
                cursor="p2", has_more=True, total=2)
        fixture = _SynFixture(timeline_fn)
        fixture.hold_predicate = lambda rec: (
            _query_first(rec, "task_key") == "task-alpha"
            and _query_first(rec, "cursor") == "p2")
        _ctx, page = self._new_page()
        fixture.install(page)
        self._open_flow(page)
        page.locator('[data-testid="f1-task-item"][data-task-key="task-alpha"]').click()
        page.wait_for_selector('[data-testid="f1-load-more"]')
        page.click('[data-testid="f1-load-more"]')
        self.assertTrue(self._wait_until(page, lambda: bool(fixture.held)))
        page.locator('[data-testid="f1-task-item"][data-task-key="task-beta"]').click()
        page.wait_for_function(
            "(text) => (document.querySelector('[data-testid=\"f1-span-hitlist\"]')"
            "?.textContent || '').includes(text)", arg=_TASK_ZERO)
        stale = _syn_timeline([_syn_span("span-stale", _WP_TITLE_B, 300, 10)])
        for route in fixture.held:
            try:
                route.fulfill(status=200, content_type="application/json; charset=utf-8",
                              body=json.dumps(stale, ensure_ascii=False))
            except Exception:
                pass
        fixture.held.clear()
        page.wait_for_timeout(150)
        self.assertNotIn(_WP_TITLE_B,
                         page.locator('[data-testid="f1-span-hitlist"]').inner_text())

    def _assert_export_request(self, rec: dict, *, forbidden: tuple[str, ...]) -> None:
        self.assertEqual(rec["headers"].get("x-synodx-session-token"), _SESSION_TOKEN)
        for key in forbidden:
            self.assertNotIn(key, rec["query"])

    def test_real_backend_export_project_and_task_matrix(self) -> None:
        _prepare_trace_root(self.root_a)
        _seed_timed_task(self.root_a)
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_flow(page)
        with page.expect_download() as info:
            page.click('[data-testid="f1-export-json"]')
        project_req = self._requests_for(mon, "/api/v1/trace/export")[-1]
        self._assert_export_request(project_req, forbidden=("scope", "format", "limit", "cursor"))
        self.assertEqual(_query_first(project_req, "project"), _PROJECT_A)
        project_payload = json.loads(Path(info.value.path()).read_text(encoding="utf-8"))
        self.assertEqual(project_payload["schema"], "chrome-trace-event/1")
        self.assertGreater(len(project_payload["traceEvents"]), 0)
        self.assertIn("项目级", page.locator('[data-testid="f1-export-status"]').inner_text())
        self._wait_item_count(page, '[data-testid="f1-task-item"]', 1)
        task = self._click_task(page)
        self._wait_item_count(page, '[data-testid="f1-span-hit"]', 2)
        status, timeline = self._http(
            f"/api/v1/trace/timeline?format=unified&project={quote(_PROJECT_A)}"
            f"&task_key={quote(task['task_key'], safe='')}"
            f"&run_version={quote(task['run_version'], safe='')}")
        self.assertEqual(status, 200, timeline)
        revision = timeline["projection_revision"]
        self.assertTrue(revision)
        with page.expect_download() as info2:
            page.click('[data-testid="f1-export-json"]')
        task_req = self._requests_for(mon, "/api/v1/trace/export")[-1]
        self._assert_export_request(task_req, forbidden=("format", "limit", "cursor"))
        self.assertEqual(_query_first(task_req, "scope"), "task")
        self.assertEqual(_query_first(task_req, "task_key"), task["task_key"])
        self.assertEqual(_query_first(task_req, "run_version"), task["run_version"])
        self.assertEqual(_query_first(task_req, "projection_revision"), revision)
        self.assertEqual(task["task_key"], "req-timed:slice-timed")
        task_payload = json.loads(Path(info2.value.path()).read_text(encoding="utf-8"))
        self.assertEqual(task_payload["task_scope"]["task_key"], task["task_key"])
        self.assertEqual(task_payload["task_scope"]["run_version"], task["run_version"])
        self.assertEqual(task_payload["task_scope"]["projection_revision"], revision)
        self.assertIn("任务级", page.locator('[data-testid="f1-export-status"]').inner_text())
        self._assert_clean(mon)

    def test_real_backend_export_projection_drift_409_no_fallback(self) -> None:
        _prepare_trace_root(self.root_a)
        _seed_timed_task(self.root_a)
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_flow(page)
        self._wait_item_count(page, '[data-testid="f1-task-item"]', 1)
        task = self._click_task(page)
        self._wait_item_count(page, '[data-testid="f1-span-hit"]', 2)
        query = (f"/api/v1/trace/timeline?format=unified&project={quote(_PROJECT_A)}"
                 f"&task_key={quote(task['task_key'], safe='')}"
                 f"&run_version={quote(task['run_version'], safe='')}")
        status, before = self._http(query)
        self.assertEqual(status, 200, before)
        new_record = _exec_record(
            "d-exec-slice-timed", wp_id="WP-A", slice_id="slice-timed",
            run_id="run-timed", ts_ms=100060, duration_ms=5,
            wp_title=_WP_TITLE_A, attempt_index=2)
        _write_telemetry(self.root_a, [new_record])
        status, after = self._http(query)
        self.assertEqual(status, 200, after)
        self.assertNotEqual(before["projection_revision"], after["projection_revision"])
        page.click('[data-testid="f1-export-json"]')
        page.wait_for_selector('[data-testid="f1-export-status"]', state="visible")
        self.assertIn("轨迹版本已更新，请刷新后重试导出",
                      page.locator('[data-testid="f1-export-status"]').inner_text())
        exports = self._requests_for(mon, "/api/v1/trace/export")
        self.assertEqual(len(exports), 1)
        self.assertEqual(_query_first(exports[0], "scope"), "task")
        self.assertEqual(mon["downloads"], [])
        statuses = [item["status"] for item in mon["responses"]
                    if item["path"].endswith("/api/v1/trace/export")]
        self.assertIn(409, statuses)

    def _proxy_handler(self, captured: list[dict]):
        def handler(route) -> None:
            parsed = urlsplit(route.request.url)
            rel = parsed.path[len("/coop"):] or "/"
            if rel == "/api/v1/events":
                route.fulfill(status=200, content_type="text/event-stream; charset=utf-8",
                              body=": ok\n\n")
                return
            rec = _request_record(route.request)
            rec["path"] = parsed.path
            captured.append(rec)
            target = f"{self.base}{rel}" + (f"?{parsed.query}" if parsed.query else "")
            headers = {k: v for k, v in route.request.headers.items()
                       if k.lower() not in ("host", "connection", "content-length")}
            req = Request(target, headers=headers)
            try:
                with _opener().open(req, timeout=20) as resp:
                    hdrs = {k: v for k, v in resp.headers.items()
                            if k.lower() not in ("content-length", "transfer-encoding", "connection")}
                    route.fulfill(status=resp.status, headers=hdrs, body=resp.read())
            except HTTPError as err:
                route.fulfill(status=err.code, body=err.read())
        return handler

    def test_real_backend_export_coop_subpath_proxy(self) -> None:
        _prepare_trace_root(self.root_a)
        _seed_timed_task(self.root_a)
        proxy_origin = "http://proxy.test"
        _ctx, page = self._new_page()
        captured: list[dict] = []
        page.route(f"{proxy_origin}/**", self._proxy_handler(captured))
        page.goto(f"{proxy_origin}/coop/?project={_PROJECT_A}", wait_until="domcontentloaded")
        page.click('[data-testid="f0-nav-flow"]')
        page.wait_for_selector('[data-testid="f1-export-json"]')
        with page.expect_download() as info:
            page.click('[data-testid="f1-export-json"]')
        exports = [rec for rec in captured if rec["path"] == "/coop/api/v1/trace/export"]
        self.assertEqual(len(exports), 1)
        self.assertEqual(exports[0]["headers"].get("x-synodx-session-token"), _SESSION_TOKEN)
        self.assertEqual(_query_first(exports[0], "project"), _PROJECT_A)
        payload = json.loads(Path(info.value.path()).read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], "chrome-trace-event/1")
        self.assertGreater(len(payload["traceEvents"]), 0)
        self.assertIn("项目级", page.locator('[data-testid="f1-export-status"]').inner_text())

    def _run_blind_role(self, role: str) -> None:
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_flow(page, role=role, tab="f1-tab-plan")
        panel = page.locator('[data-testid="f1-plan-detail"]')
        panel.wait_for(state="visible")
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f1-plan-detail\"]')?.textContent || '')"
            ".includes('盲审 R1 隔离中')")
        self.assertEqual(page.locator('[data-testid="f1-plan-item"]').count(), 1)
        dom = page.content()
        for field in ("finding_id", "claim", "evidence", "suggested_fix",
                      "F-1-SECRET-FINDING-ID", "SECRET-CLAIM-TEXT-7788",
                      "SECRET-EVIDENCE-TEXT-9900", "SECRET-SUGGESTED-FIX-1122"):
            self.assertNotIn(field, dom, f"blind R1 leaked {field} for {role}")
        if role == "viewer":
            self._assert_no_leaks(mon, page, (), require_api=True)
        self._assert_clean(mon)

    def test_real_backend_plan_blind_r1_isolation_owner_operator_viewer(self) -> None:
        findings = [{
            "finding_id": "F-1-SECRET-FINDING-ID", "severity": "Blocker",
            "category": "contract", "claim": "SECRET-CLAIM-TEXT-7788",
            "evidence": "SECRET-EVIDENCE-TEXT-9900",
            "suggested_fix": "SECRET-SUGGESTED-FIX-1122",
        }]
        _seed_real_plan(self.root_a, "req-blind", plan_id="plan-blind-r1",
                        sha=_SHA_1, state="r1_blind", findings=findings)
        for role in ("owner", "operator", "viewer"):
            with self.subTest(role=role):
                self._run_blind_role(role)

    def _run_conflict_owner(self) -> None:
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_flow(page, tab="f1-tab-plan")
        panel = page.locator('[data-testid="f1-plan-detail"]')
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f1-plan-detail\"]')?.textContent || '')"
            ".includes('冲突版本数 2')")
        buttons = page.locator('[data-testid="f1-plan-sha-select"]')
        self.assertEqual(buttons.count(), 2)
        buttons.first.click()
        self.assertTrue(self._wait_until(page, lambda: any(
            rec["path"].endswith("/api/v1/plan-reviews/plan-conflict")
            and rec["query"].get("plan_sha256") == [_SHA_1]
            for rec in mon["requests"])))
        panel.locator("text=盲审 R1 隔离中").wait_for(state="visible")
        self.assertEqual(page.locator('[data-testid="f1-plan-sha-select"]').count(), 0)
        self._assert_clean(mon)

    def _run_conflict_viewer(self) -> None:
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_flow(page, role="viewer", tab="f1-tab-plan")
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f1-plan-detail\"]')?.textContent || '')"
            ".includes('冲突版本数 2')")
        self.assertIn("只读脱敏", page.locator('[data-testid="f1-plan-list"]').inner_text())
        self.assertIn("冲突版本数 2", page.locator('[data-testid="f1-plan-detail"]').inner_text())
        self.assertEqual(page.locator('[data-testid="f1-plan-sha-select"]').count(), 0)
        dom = page.content()
        self.assertNotIn(_SHA_1, dom)
        self.assertNotIn(_SHA_2, dom)
        self._assert_clean(mon)

    def test_real_backend_plan_conflict_sha_switch_and_viewer_redaction(self) -> None:
        _seed_real_plan(self.root_a, "req-conflict-a", plan_id="plan-conflict",
                        sha=_SHA_1, state="r1_blind", now_ts=1_800_000_000)
        _seed_real_plan(self.root_a, "req-conflict-b", plan_id="plan-conflict",
                        sha=_SHA_2, state="r1_blind", now_ts=1_800_000_100)
        with self.subTest(role="owner"):
            self._run_conflict_owner()
        with self.subTest(role="viewer"):
            self._run_conflict_viewer()

    def test_real_backend_plan_approved_receipt_and_empty_project(self) -> None:
        _seed_real_plan(self.root_a, "req-approved", plan_id="plan-approved-real",
                        sha=_SHA_1, state="approved")
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_flow(page, tab="f1-tab-plan")
        panel = page.locator('[data-testid="f1-plan-detail"]')
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f1-plan-detail\"]')?.textContent || '')"
            ".includes('已签发批准回执')")
        self.assertIn(_SHA_1, panel.inner_text())
        self.assertIn("状态：approved", panel.inner_text())
        self.assertIn("批准回执", page.locator('[data-testid="f1-plan-list"]').inner_text())
        self._assert_clean(mon)
        _ctx2, page2 = self._new_page()
        mon2 = self._monitors(page2)
        self._open_flow(page2, project=_PROJECT_B, tab="f1-tab-plan")
        page2.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f1-plan-list\"]')?.textContent || '')"
            ".includes('当前项目暂无方案交叉评审记录')")
        self.assertIn("当前项目暂无方案交叉评审记录",
                      page2.locator('[data-testid="f1-plan-detail"]').inner_text())
        self._assert_clean(mon2)

    def _plan_scan_route(self, page) -> None:
        """Simulate a truncated ledger scan without breaking /api/v1/snapshot."""
        def handler(route) -> None:
            parsed = urlsplit(route.request.url)
            if not parsed.path.startswith("/api/v1/plan-reviews"):
                route.continue_()
                return
            target = self.base + parsed.path + (f"?{parsed.query}" if parsed.query else "")
            headers = {k: v for k, v in route.request.headers.items()
                       if k.lower() not in ("host", "connection", "content-length")}
            req = Request(target, headers=headers)
            try:
                with _opener().open(req, timeout=20) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
            except HTTPError as err:
                route.fulfill(status=err.code, body=err.read())
                return
            payload["complete_scan"] = False
            if payload.get("schema") == "plan-cross-review-detail/1":
                payload["plan"] = None
                payload["unverified_plan_id_uniqueness"] = True
                payload.setdefault("diagnostics", {})["warnings"] = [
                    "plan_ledger_scan_truncated",
                    "plan_ledger_scan_incomplete",
                    "unverified_plan_id_uniqueness",
                ]
            route.fulfill(status=200, content_type="application/json; charset=utf-8",
                          body=json.dumps(payload, ensure_ascii=False))
        page.route(self.base + "/**", handler)

    def test_real_backend_plan_scan_incomplete_diagnostic_banner(self) -> None:
        plan_dir = _seed_real_plan(
            self.root_a, "req-plan-scan", plan_id="plan-scan", sha=_SHA_1, state="approved")
        other = self.root_a / "coordination" / "requests" / "req-plan-empty"
        other.mkdir(parents=True, exist_ok=True)
        now = time.time_ns()
        os.utime(plan_dir, ns=(now, now))
        os.utime(other, ns=(now - 2_000_000_000, now - 2_000_000_000))
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._plan_scan_route(page)
        self._open_flow(page, tab="f1-tab-plan")
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f1-plan-list\"]')?.textContent || '')"
            ".includes('账本扫描未完成')")
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f1-plan-detail\"]')?.textContent || '')"
            ".includes('计划账本扫描未完成，暂无法验证唯一性')")
        self._assert_clean(mon)

    def test_canvas_drag_pan_incremental_smooth_no_overshoot(self) -> None:
        """F1-SUP-PAN-01: incremental drag-pan must not accumulate into a fling."""
        _prepare_trace_root(self.root_a)
        _seed_two_wp_task(self.root_a)
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_flow(page)
        self._wait_item_count(page, '[data-testid="f1-task-item"]', 1)
        self._click_task(page)
        self._wait_item_count(page, '[data-testid="f1-span-hit"]', 2)
        read_view = (
            "() => { const el = document.querySelector("
            "\"div[title='点击定位时间窗口'] > div\");"
            " return el ? {left: parseFloat(el.style.left), "
            "width: parseFloat(el.style.width)} : null; }")
        pixel_hash = (
            "() => { const s = document.querySelector("
            "'[data-testid=\"f1-trace-canvas\"]').toDataURL();"
            " let h = 0; for (let i = 0; i < s.length; i += 16)"
            " h = (h * 31 + s.charCodeAt(i)) | 0; return [s.length, h]; }")
        fit_view = page.evaluate(read_view)
        self.assertIsNotNone(fit_view)
        self.assertGreater(fit_view["width"], 90)
        page.click('[data-testid="f1-zoom-in"]')
        zoom_view = page.evaluate(read_view)
        self.assertTrue(50 < zoom_view["width"] < 90, zoom_view)
        box = page.locator('[data-testid="f1-trace-canvas"]').bounding_box()
        self.assertIsNotNone(box)
        cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        zoom_pixels = page.evaluate(pixel_hash)
        self.assertGreater(zoom_pixels[0], 5000)
        page.mouse.move(cx, cy)
        page.mouse.down()
        for step in range(1, 6):
            page.mouse.move(cx - 20 * step, cy)
        page.mouse.up()
        panned = page.evaluate(read_view)
        self.assertIsNotNone(panned)
        self.assertTrue(all(0 <= panned[k] <= 100 for k in ("left", "width")), panned)
        self.assertAlmostEqual(panned["width"], zoom_view["width"], delta=1.0)
        self.assertGreaterEqual(panned["left"], zoom_view["left"])
        self.assertLess(panned["left"], 30, panned)
        panned_pixels = page.evaluate(pixel_hash)
        self.assertGreater(panned_pixels[0], 5000)
        self.assertNotEqual(panned_pixels, zoom_pixels)
        self.assertEqual(page.locator('[data-testid="f1-span-hit"]').count(), 2)
        self.assertNotIn("NaN", page.content())
        self._assert_clean(mon)
        page.click('[data-testid="f1-zoom-fit"]')
        restored = page.evaluate(read_view)
        self.assertAlmostEqual(restored["left"], fit_view["left"], delta=1.0)
        self.assertAlmostEqual(restored["width"], fit_view["width"], delta=1.0)

    def test_task_and_project_switch_failure_clears_stale_canvas_and_tasks(self) -> None:
        """F1-2-R2-01 / F1-INT-001: 503 on switch must clear stale canvas/tasks."""
        _prepare_trace_root(self.root_a)
        _prepare_trace_root(self.root_b)
        title_a, title_b = "任务 A · 语义标题", "任务 B · 语义标题"
        key_a, _ = _seed_simple_task(self.root_a, 1, title=title_a, status="succeeded")
        key_b, _ = _seed_simple_task(self.root_a, 2, title=title_b, status="succeeded")
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_flow(page, project=_PROJECT_A)
        self._wait_item_count(page, '[data-testid="f1-task-item"]', 2)
        page.locator(f'[data-testid="f1-task-item"][data-task-key="{key_a}"]').click()
        page.wait_for_function(
            "(text) => (document.querySelector('[data-testid=\"f1-span-hitlist\"]')"
            "?.textContent || '').includes(text)", arg=title_a)
        self.assertEqual(page.locator('[data-testid="f1-span-hit"]').count(), 1)

        def fail_timeline(route) -> None:
            rec = _request_record(route.request)
            if _query_first(rec, "task_key") == key_b:
                route.fulfill(status=503, content_type="application/json", body=json.dumps(
                    {"code": "service_unavailable", "message": "模拟时间线服务不可用"}))
            else:
                route.continue_()

        page.route("**/api/v1/trace/timeline*", fail_timeline)
        page.locator(f'[data-testid="f1-task-item"][data-task-key="{key_b}"]').click()
        page.wait_for_selector('[data-testid="f1-drift-notice"]', state="visible")
        self.assertIn("模拟时间线服务不可用",
                      page.locator('[data-testid="f1-drift-notice"]').inner_text())
        self.assertIn("模拟时间线服务不可用", page.locator('[role="alert"]').inner_text())
        self.assertEqual(page.locator('[data-testid="f1-span-hit"]').count(), 0)
        self.assertEqual(page.locator('[data-testid="f1-span-hitlist"]').count(), 0)
        self.assertEqual(page.locator('[data-testid="f1-trace-canvas"]').count(), 0)
        page.unroute("**/api/v1/trace/timeline*", fail_timeline)

        def fail_tasks(route) -> None:
            rec = _request_record(route.request)
            if _query_first(rec, "project") == _PROJECT_B:
                route.fulfill(status=503, content_type="application/json", body=json.dumps(
                    {"code": "service_unavailable", "message": "模拟任务服务不可用"}))
            else:
                route.continue_()

        page.route("**/api/v1/trace/tasks*", fail_tasks)
        page.select_option('[data-testid="f0-project-switcher"]', _PROJECT_B)
        page.wait_for_function(
            "() => (document.body.textContent || '').includes('任务加载失败：模拟任务服务不可用')")
        self.assertEqual(page.locator('[data-testid="f1-task-item"]').count(), 0)
        self.assertEqual(page.locator('[data-testid="f1-span-hit"]').count(), 0)
        self.assertEqual(mon["pageerror"], [])

    def test_plan_and_sha_switch_failure_clears_stale_plan_detail(self) -> None:
        """F1-2-R2-02 / F1-INT-002: 503 on plan switch must clear stale detail."""
        _prepare_trace_root(self.root_a)
        _seed_real_plan(self.root_a, "req-plan-a", plan_id="plan-approved-a",
                        sha=_SHA_1, state="approved")
        _seed_real_plan(self.root_a, "req-plan-b", plan_id="plan-r1-b",
                        sha=_SHA_2, state="r1_blind")
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_flow(page, tab="f1-tab-plan")
        panel = page.locator('[data-testid="f1-plan-detail"]')
        page.click('[data-testid="f1-plan-item"][data-plan-id="plan-approved-a"]')
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f1-plan-detail\"]')"
            "?.textContent || '').includes('已签发批准回执')")
        self.assertIn("状态：approved", panel.inner_text())
        self.assertIn(_SHA_1, panel.inner_text())

        def fail_plan_b(route) -> None:
            rec = _request_record(route.request)
            if rec["path"].endswith("/api/v1/plan-reviews/plan-r1-b"):
                route.fulfill(status=503, content_type="application/json", body=json.dumps(
                    {"code": "service_unavailable", "message": "模拟计划详情服务不可用"}))
            else:
                route.continue_()

        page.route("**/api/v1/plan-reviews/**", fail_plan_b)
        page.click('[data-testid="f1-plan-item"][data-plan-id="plan-r1-b"]')
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f1-plan-detail\"]')"
            "?.textContent || '').includes('模拟计划详情服务不可用')")
        detail = panel.inner_text()
        self.assertNotIn("已签发批准回执", detail)
        self.assertNotIn("状态：approved", detail)
        self.assertNotIn(_SHA_1, detail)
        self.assertEqual(page.locator('[data-testid="f1-plan-sha-select"]').count(), 0)
        self.assertEqual(mon["pageerror"], [])

    def test_sse_refresh_preserves_closed_drawer_and_updates_selected_span(self) -> None:
        """F1-2-R2-03: refresh must not replay a closed focus nor show stale span metrics."""
        _prepare_trace_root(self.root_a)
        _seed_timed_task(self.root_a)
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_flow(page)
        self._wait_item_count(page, '[data-testid="f1-task-item"]', 1)
        self._click_task(page)
        self._wait_item_count(page, '[data-testid="f1-span-hit"]', 2)
        hits = page.locator('[data-testid="f1-span-hit"]')
        first = next(i for i in range(hits.count()) if _WP_TITLE_A in hits.nth(i).inner_text())
        self._select_hit(page, index=first)
        self.assertEqual(page.locator('[data-testid="f1-flow-jump"]').count(), 1)
        page.click('[data-testid="f1-flow-jump"]')
        page.wait_for_function(
            "(text) => document.querySelector('[data-testid=\"f1-span-inspector\"]')"
            ".textContent.includes(text)", arg=_REVIEW_TITLE)
        page.keyboard.press("Escape")
        page.wait_for_selector('[data-testid="f1-span-inspector"]', state="detached")
        # Part A: real SSE refresh remounts the canvas; closed drawer must stay closed.
        page.wait_for_function("() => window.__coopSseState?.status === 'connected'")
        page.evaluate("() => { document.querySelector("
                      "'[data-testid=\"f1-trace-canvas\"]').dataset.probe = 'old'; }")
        page.click('[data-testid="f1-refresh"]')
        _write_telemetry(self.root_a, [_exec_record(
            "d-exec-wp-sse", wp_id="WP-A", slice_id="slice-lanes",
            run_id="run-lanes", ts_ms=100000, wp_title=_WP_TITLE_A)])
        page.wait_for_function(
            "() => { const c = document.querySelector('[data-testid=\"f1-trace-canvas\"]');"
            " return c && c.dataset.probe !== 'old'; }")
        self._wait_item_count(page, '[data-testid="f1-span-hit"]', 2)
        self.assertEqual(page.locator('[data-testid="f1-span-inspector"]').count(), 0)
        # Part B: open drawer resolves live metrics and closes when its span disappears.
        target_id = self._select_hit(page, index=0)
        inspector = page.locator('[data-testid="f1-span-inspector"]')
        mutate = {"update": False, "remove": False}

        def rewrite_timeline(route) -> None:
            resp = route.fetch()
            payload = resp.json()
            if mutate["update"]:
                for span in payload.get("spans", []):
                    if span.get("span_id") == target_id:
                        span["duration_ms"] = 9876
                        span["token_usage"] = {"total_tokens": 43210}
            if mutate["remove"]:
                payload["spans"] = [s for s in payload.get("spans", [])
                                    if s.get("span_id") != target_id]
            route.fulfill(response=resp, body=json.dumps(payload, ensure_ascii=False))

        page.route("**/api/v1/trace/timeline*", rewrite_timeline)
        mutate["update"] = True
        page.click('[data-testid="f1-refresh"]')
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f1-span-inspector\"]')"
            "?.textContent || '').includes('总计 43210')")
        text = inspector.inner_text()
        self.assertIn("9.9s", text)  # formatDuration(9876)
        self.assertNotIn("50ms", text)
        mutate["remove"] = True
        page.click('[data-testid="f1-refresh"]')
        page.wait_for_selector('[data-testid="f1-span-inspector"]', state="detached")
        self.assertEqual(page.locator('[data-testid="f1-span-inspector"]').count(), 0)
        self._assert_clean(mon)

    def test_consecutive_bidirectional_causal_jump_recenters_zoomed_canvas(self) -> None:
        """F1-2-R3-01 / F1-3-R3-01: consecutive A->B->A jumps must re-center zoom."""
        _prepare_trace_root(self.root_a)
        _seed_timed_task(self.root_a)
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_flow(page)
        self._wait_item_count(page, '[data-testid="f1-task-item"]', 1)
        self._click_task(page)
        self._wait_item_count(page, '[data-testid="f1-span-hit"]', 2)
        read_view = (
            "() => { const el = document.querySelector("
            "\"div[title='点击定位时间窗口'] > div\");"
            " return el ? {left: parseFloat(el.style.left), "
            "width: parseFloat(el.style.width)} : null; }")
        wait_moved = (
            "(prev) => { const el = document.querySelector("
            "\"div[title='点击定位时间窗口'] > div\");"
            " return el && Math.abs(parseFloat(el.style.left) - prev) > 5.0; }")
        for _ in range(3):
            page.click('[data-testid="f1-zoom-in"]')
        view_zoom = page.evaluate(read_view)
        self.assertIsNotNone(view_zoom)
        self.assertLess(view_zoom["width"], 50.0, view_zoom)
        page.evaluate("() => { document.querySelector("
                      "'[data-testid=\"f1-trace-canvas\"]').dataset.probe = 'jump'; }")
        self._select_hit(page, index=0)
        self.assertEqual(page.locator('[data-testid="f1-flow-jump"]').count(), 1)
        page.click('[data-testid="f1-flow-jump"]')
        page.wait_for_function(
            "(text) => document.querySelector('[data-testid=\"f1-span-inspector\"]')"
            ".textContent.includes(text)", arg=_REVIEW_TITLE)
        page.wait_for_function(wait_moved, arg=view_zoom["left"])
        view_b = page.evaluate(read_view)
        self.assertIsNotNone(view_b)
        page.click('[data-testid="f1-flow-jump"]')
        page.wait_for_function(
            "(text) => document.querySelector('[data-testid=\"f1-span-inspector\"]')"
            ".textContent.includes(text)", arg=_WP_TITLE_A)
        page.wait_for_function(wait_moved, arg=view_b["left"])
        view_a = page.evaluate(read_view)
        self.assertIsNotNone(view_a)
        self.assertLess(view_a["left"], view_b["left"] - 5.0, (view_a, view_b))
        self.assertEqual(page.evaluate(
            "() => document.querySelector('[data-testid=\"f1-trace-canvas\"]').dataset.probe"),
            "jump")
        page.keyboard.press("Escape")
        page.wait_for_selector('[data-testid="f1-span-inspector"]', state="detached")
        page.click('[data-testid="f1-refresh"]')
        page.wait_for_selector('[data-testid="f1-trace-canvas"]')
        self.assertEqual(page.locator('[data-testid="f1-span-inspector"]').count(), 0)
        self._assert_clean(mon)


if __name__ == "__main__":
    unittest.main()
