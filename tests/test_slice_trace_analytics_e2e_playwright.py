"""Headless Chromium Playwright E2E closure for Slice AC-PROD-TRACE-ANALYTICS-E2E-CLOSURE."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from synodx import dashboard_server
from synodx.dashboard_server import make_dashboard_server
from synodx.dispatch_analytics import record_dispatch_telemetry
from synodx.onboarded_project_registry import register_onboarded_project
from synodx.paths import resolve_project_runtime_dir
from synodx.plan_cross_review_engine import (
    finalize_plan_review,
    freeze_plan_candidate,
    seal_r1_and_start_r2,
    start_blind_round1,
    submit_r1_review,
)
from synodx.store_session_thread_ledger import (
    SESSION_LEDGER_SCHEMA,
    save_session_ledger,
)

_ORIGINAL_BUILD_DASHBOARD_SNAPSHOT = dashboard_server.build_dashboard_snapshot

_REQUIRE_PLAYWRIGHT = os.environ.get("COOP_REQUIRE_PLAYWRIGHT") == "1"
_PLAYWRIGHT_IMPORT_ERROR: Exception | None = None
try:
    from playwright.sync_api import sync_playwright
except (ImportError, ModuleNotFoundError) as exc:  # pragma: no cover - optional dependency
    sync_playwright = None
    _PLAYWRIGHT_IMPORT_ERROR = exc

_SESSION_TOKEN = "trace-analytics-e2e-session-token"
_PROJECT_ID = "project-a"
_PLAN_SHA_APPROVED = "a" * 64
_PLAN_SHA_BLIND = "b" * 64
_PLAN_SHA_LIVE = "c" * 64
_BUNDLE_SHA = "d" * 64
_BASE_COMMIT = "e" * 40
_GOAL_DIGEST = "f" * 64
_PLAN_ID_APPROVED = "plan-t3b-approved"
_PLAN_ID_BLIND = "plan-t3b-blind"
_PLAN_ID_LIVE = "plan-t3b-live"
_SYNCED_JS = (
    "document.getElementById('connection') && "
    "document.getElementById('connection').textContent.indexOf('已同步') >= 0"
)
_TRACE_READY_JS = r"""(minBars) => {
  const status = document.getElementById('trace-status-text');
  const stats = document.getElementById('trace-completion-stats');
  const canvas = document.getElementById('trace-tracks-canvas');
  if (!status || !stats || !canvas) return false;
  return /\d+\s*spans/.test(status.textContent || '') &&
    stats.getAttribute('data-stats-state') === 'ready' &&
    canvas.querySelectorAll('.trace-bar').length >= minBars;
}"""
_EXT_LAYOUT_GEOMETRY_JS = r"""() => {
  const canvas = document.getElementById('trace-tracks-canvas');
  const lane = canvas.querySelector('.trace-track-lane');
  const laneRect = lane ? lane.getBoundingClientRect()
    : {left: 0, right: 0, top: 0, bottom: 0};
  const geom = (node) => {
    const r = node.getBoundingClientRect();
    const textNode = node.querySelector('.trace-ext-text');
    const labelNode = node.querySelector('.trace-bar-label');
    const durNode = node.querySelector('.trace-bar-dur');
    return {
      sid: node.getAttribute('data-span-id') || '',
      tag: node.tagName,
      left: r.left, right: r.right, top: r.top, bottom: r.bottom,
      width: r.width, height: r.height,
      labelWidth: labelNode ? labelNode.getBoundingClientRect().width : 0,
      durWidth: durNode ? durNode.getBoundingClientRect().width : 0,
      isLeft: node.classList.contains('is-left'),
      visible: r.width > 1 && r.height > 1 &&
        getComputedStyle(node).display !== 'none' &&
        getComputedStyle(node).visibility !== 'hidden',
      text: textNode ? String(textNode.textContent || '').trim()
        : String(node.textContent || '').trim(),
      ariaHidden: node.getAttribute('aria-hidden'),
      tabIndex: node.getAttribute('tabindex'),
      hasExtAttr: node.getAttribute('data-has-ext-label') || '',
      density: node.getAttribute('data-density') || '',
    };
  };
  return {
    lane: {left: laneRect.left, right: laneRect.right,
           top: laneRect.top, bottom: laneRect.bottom},
    bars: Array.from(canvas.querySelectorAll('.trace-bar')).map(geom),
    exts: Array.from(canvas.querySelectorAll('.trace-ext-label')).map(geom),
  };
}"""
_FLOW_ALIGNMENT_JS = r"""(pair) => {
  const canvas = document.getElementById('trace-tracks-canvas');
  const svg = canvas.querySelector('.trace-flow-svg');
  if (!svg) return {missing: true, reason: 'no-svg'};
  const path = svg.querySelector('.trace-flow-path');
  if (!path) return {missing: true, reason: 'no-path'};
  const d = path.getAttribute('d') || '';
  const nums = (d.match(/-?\d+(?:\.\d+)?/g) || []).map(Number);
  if (nums.length < 8) return {missing: true, reason: 'bad-path', d};
  const sr = svg.getBoundingClientRect();
  const vb = svg.viewBox.baseVal;
  if (!(sr.width > 0 && sr.height > 0 && vb.width > 0 && vb.height > 0)) {
    return {missing: true, reason: 'hidden-svg', d};
  }
  const mapPoint = (x, y) => ({
    x: sr.left + (x / vb.width) * sr.width,
    y: sr.top + (y / vb.height) * sr.height,
  });
  const start = mapPoint(nums[0], nums[1]);
  const end = mapPoint(nums[6], nums[7]);
  const barOf = (sid) => canvas.querySelector(
    '.trace-bar[data-span-id="' + sid + '"]');
  const fromBar = barOf(pair.from), toBar = barOf(pair.to);
  if (!fromBar || !toBar) return {missing: true, reason: 'no-bar', d};
  const center = (bar) => {
    const r = bar.getBoundingClientRect();
    return {x: r.left + r.width / 2, y: r.top + r.height / 2};
  };
  const fromC = center(fromBar), toC = center(toBar);
  const trackOf = (bar) => {
    const row = bar.closest('.trace-track-row');
    const label = row ? row.querySelector('.trace-track-label') : null;
    return label ? (label.getAttribute('data-track-id') || '') : '';
  };
  return {
    missing: false, d,
    startDx: Math.abs(start.x - fromC.x),
    startDy: Math.abs(start.y - fromC.y),
    endDx: Math.abs(end.x - toC.x),
    endDy: Math.abs(end.y - toC.y),
    fromTrack: trackOf(fromBar),
    toTrack: trackOf(toBar),
  };
}"""
_ZOOM_STATE_JS = r"""(sid) => {
  const canvas = document.getElementById('trace-tracks-canvas');
  const inner = canvas.querySelector('.trace-tracks-inner');
  const bar = canvas.querySelector('.trace-bar[data-span-id="' + sid + '"]');
  const br = bar ? bar.getBoundingClientRect() : null;
  return {
    button: (document.getElementById('trace-zoom-reset')?.textContent || '').trim(),
    innerWidthPx: inner ? parseFloat(inner.style.width || 'NaN') : NaN,
    barWidth: br ? br.width : 0,
    barDensity: bar ? (bar.getAttribute('data-density') || '') : '',
  };
}"""
_COMPACT_FIRST_BAR_JS = r"""() => {
  const canvas = document.getElementById('trace-tracks-canvas');
  const canvasRect = canvas.getBoundingClientRect();
  const rows = Array.from(canvas.querySelectorAll('.trace-track-row')).map(row => {
    const lane = row.querySelector('.trace-track-lane');
    const bars = lane ? Array.from(lane.querySelectorAll('.trace-bar')) : [];
    const label = row.querySelector('.trace-track-label');
    const trackId = label ? (label.getAttribute('data-track-id') || '') : '';
    if (!lane || !bars.length) return {trackId, empty: true, barCount: 0};
    const first = bars[0];
    const cs = getComputedStyle(lane);
    const lr = lane.getBoundingClientRect();
    const fr = first.getBoundingClientRect();
    const contentLeft = lr.left + (parseFloat(cs.borderLeftWidth) || 0) +
      (parseFloat(cs.paddingLeft) || 0);
    return {
      trackId, empty: false,
      firstSid: first.getAttribute('data-span-id') || '',
      firstStyleLeft: first.style.left,
      deltaLeft: fr.left - contentLeft,
      width: fr.width, height: fr.height,
      visible: fr.width > 0 && fr.height > 0,
      inCanvasViewport: fr.left >= canvasRect.left - 0.5 &&
        fr.right <= canvasRect.right + 0.5,
      barCount: bars.length,
      extCount: lane.querySelectorAll('.trace-ext-label').length,
    };
  });
  return {scrollLeft: canvas.scrollLeft, rows};
}"""
_FLUID_TABLE_METRICS_JS = r"""() => {
  const wrap = document.getElementById('trace-span-table-wrap');
  const table = document.getElementById('trace-span-table');
  const inspector = document.getElementById('trace-span-inspector');
  const ir = inspector ? inspector.getBoundingClientRect() : {width: 0, right: 0};
  const cells = table ? Array.from(table.querySelectorAll('.trace-span-pool'))
    .map(n => String(n.textContent || '').trim()) : [];
  return {
    hidden: wrap ? wrap.hidden : true,
    headers: table ? Array.from(table.querySelectorAll('thead th'))
      .map(th => String(th.textContent || '').trim()) : [],
    modelCells: cells,
    inspectorText: inspector ? String(inspector.innerText || '') : '',
    inspectorWidth: ir.width,
    inspectorRight: ir.right,
    wrapScrollWidth: wrap ? wrap.scrollWidth : 0,
    wrapClientWidth: wrap ? wrap.clientWidth : 0,
    wrapRight: wrap ? wrap.getBoundingClientRect().right : 0,
    tableRight: table ? table.getBoundingClientRect().right : 0,
    tableLayout: table ? getComputedStyle(table).tableLayout : '',
    docScrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  };
}"""


def _trace_payload(spans: list, tracks: list, flows: list | None = None) -> dict:
    return {
        "spans": spans,
        "tracks": tracks,
        "flows": flows or [],
        "diagnostics": {},
        "pagination": {},
    }


def _trace_route_handler(payload: dict):
    def handler(route) -> None:
        route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps(payload, ensure_ascii=False))
    return handler


def _opener():
    return build_opener(ProxyHandler({}))


def _snapshot_without_poll_kwarg(*args, **kwargs):
    kwargs.pop("telemetry_poll_sec", None)
    return _ORIGINAL_BUILD_DASHBOARD_SNAPSHOT(*args, **kwargs)


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _r1_submission(seat: str, family: str, sha: str, verdict: str = "PASS",
                   findings: list | None = None) -> dict:
    return {
        "seat": seat,
        "origin_family": family,
        "actor_id": "actor-" + seat.lower(),
        "capability_tier": "tier_s1",
        "plan_sha256": sha,
        "verdict": verdict,
        "findings": findings or [],
    }


def _real_plan_ledger(root: Path, name: str, *, plan_id: str, sha: str,
                      state: str, now_ts: int,
                      frozen_at: int | None = None,
                      submitted_at: int | None = None,
                      approved_claim: str | None = None,
                      secret_claim: str | None = None,
                      secret_finding_id: str | None = None) -> Path:
    directory = root / "coordination" / "requests" / name
    directory.mkdir(parents=True, exist_ok=True)
    ledger = directory / "plan-review-ledger.json"
    frozen = frozen_at if frozen_at is not None else now_ts - 200
    submitted = submitted_at if submitted_at is not None else max(frozen + 10, now_ts - 50)
    seats = ["REVIEW-1", "REVIEW-2", "SUP-1"]
    families = ["family-a", "family-b", "family-c"]
    freeze_plan_candidate(
        ledger, plan_id=plan_id, plan_sha256=sha, base_commit=_BASE_COMMIT,
        goal_digest=_GOAL_DIGEST, acceptance_criteria=["all required gates pass"],
        required_seats=seats, tainted_families=["author-family"],
        non_goals=["unrelated refactor"], cross_review_mode="on_disagreement",
        now_ts=frozen,
    )
    start_blind_round1(ledger, plan_id=plan_id, now_ts=frozen + 1)
    if state == "approved":
        finding = {
            "finding_id": "R1-APPROVED-T3", "severity": "Minor",
            "category": "contract",
            "claim": approved_claim or "approved R1 conclusion",
            "evidence": "line 42", "suggested_fix": "keep contract",
        }
        for idx, seat in enumerate(seats):
            findings = [finding] if idx == 0 else []
            submit_r1_review(
                ledger, plan_id=plan_id,
                submission=_r1_submission(seat, families[idx], sha, "PASS", findings),
                now_ts=submitted + idx)
        seal_r1_and_start_r2(ledger, plan_id=plan_id, now_ts=submitted + 5)
        finalize_plan_review(
            ledger, plan_id=plan_id,
            receipt_path=directory / "plan-approval-receipt.json",
            now_ts=now_ts)
    elif state == "r1_blind":
        finding = {
            "finding_id": secret_finding_id or "BLIND-FINDING-T3",
            "severity": "Blocker", "category": "contract",
            "claim": secret_claim or "blind claim", "evidence": "line 9",
            "suggested_fix": "seal round first",
        }
        submit_r1_review(
            ledger, plan_id=plan_id,
            submission=_r1_submission(
                seats[0], families[0], sha, "CHANGES_REQUESTED", [finding]),
            now_ts=submitted)
    elif state == "r1_blind_ready":
        for idx, seat in enumerate(seats):
            submit_r1_review(
                ledger, plan_id=plan_id,
                submission=_r1_submission(seat, families[idx], sha, "PASS", []),
                now_ts=submitted + idx)
    else:
        raise ValueError(f"unsupported plan state: {state}")
    return ledger


def _copy_real_ledger(ledger_path: Path, runtime: Path) -> None:
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "plan-cross-review-ledger.json").write_text(
        ledger_path.read_text(encoding="utf-8"), encoding="utf-8")
    receipt = ledger_path.parent / "plan-approval-receipt.json"
    if receipt.is_file():
        (runtime / "plan-approval-receipt.json").write_text(
            receipt.read_text(encoding="utf-8"), encoding="utf-8")


def _write_project_stage_workflow(root: Path, label: str) -> None:
    _write_json(root / "coordination" / "project-workflow.json", {
        "schema": "project-business-workflow/1",
        "swimlanes": [{"id": "main", "label": "Main", "variant": "normal"}],
        "workflow_stages": [{
            "id": "stage-untimed-t3", "lane_id": "main", "kind": "backend",
            "title": label, "status": "pending", "depends_on": [],
        }],
    })


def _record(root: Path, dispatch_id: str, *, now_ts: int,
            role: str = "EXEC-E2", source_kind: str | None = None,
            model: str = "model-t3b", pool: str = "pool-t3b",
            duration_ms: int = 1000, ok: bool = True, **extra) -> dict:
    payload = {
        "pool": pool, "model": model, "role": role, "ok": ok,
        "duration_ms": duration_ms, "dispatch_id": dispatch_id,
        "now_ts": now_ts, "project_id": _PROJECT_ID, "source_kind": source_kind,
    }
    payload.update(extra)
    return record_dispatch_telemetry(root, **payload)


class TraceAnalyticsPlaywrightE2ETests(unittest.TestCase):
    """Real headless Chromium closure tests for trace analytics and plan review UI."""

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
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.sandbox = Path(self._tmp.name)
        self.root = self.sandbox / _PROJECT_ID
        (self.root / "coordination").mkdir(parents=True)
        self.global_path = self.sandbox / "global-config.json"
        self.cfg = self.root / "coordination" / "project-config.json"
        self.registry = self.sandbox / "registry.json"
        self.device_ledger = self.sandbox / "device-ledger.json"
        _write_json(self.global_path, {
            "schema": "user-global-config/1",
            "allowed_import_roots": [str(self.sandbox)],
            "allowed_remote_hosts": ["github.com"],
        })
        _write_json(self.cfg, {
            "schema": "project-coop-config/1", "project_id": _PROJECT_ID,
            "mode": "active", "ui_mode": "expert",
            "enabled_plugins": [],
            "scheduler_routing": {
                "default_route": "direct_turn", "default_preferred_pool": "pool-t3b",
                "allow_auto_failover": True, "max_concurrent_projects": 2,
            },
            "pool_preferred_models": {"pool-t3b": ["model-t3b"]},
        })
        register_onboarded_project(
            _PROJECT_ID, self.root, self.cfg, "active", 0, registry_path=self.registry)
        self._snapshot_patch = mock.patch.object(
            dashboard_server, "build_dashboard_snapshot",
            side_effect=_snapshot_without_poll_kwarg)
        self._snapshot_patch.start()
        self.addCleanup(self._snapshot_patch.stop)
        self.server, _token = make_dashboard_server(
            self.root, port=0, global_config_path=self.global_path,
            project_config_path=self.cfg, session_token=_SESSION_TOKEN,
            registry_path=self.registry, device_ledger_path=self.device_ledger,
            enable_device_pairing=True)
        self.server.coop_state["snapshot_options"]["telemetry_poll_sec"] = 0.25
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

    def _http_raw(self, path: str, body: dict | None = None, *,
                  token: str | None = _SESSION_TOKEN, bearer: bool = False) -> tuple[int, str]:
        headers = {}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        if token is not None:
            if bearer:
                headers["Authorization"] = "Bearer " + token
            else:
                headers["X-Synodx-Session-Token"] = token
        request = Request(self.base_url + path, data=data, headers=headers)
        try:
            with _opener().open(request, timeout=20) as response:
                return response.status, response.read().decode("utf-8")
        except HTTPError as error:
            return error.code, error.read().decode("utf-8")

    def _pair_device(self, role: str) -> str:
        status, raw = self._http_raw(
            "/api/v1/pair/challenge", {"role": role, "ttl_sec": 60})
        self.assertEqual(status, 200, raw)
        challenge = json.loads(raw)
        status, paired_raw = self._http_raw("/api/v1/pair/complete", {
            "challenge_id": challenge["challenge_id"],
            "one_time_code": challenge["one_time_code"],
            "device_label": role + "-trace-e2e",
        }, token=None)
        self.assertEqual(status, 200, paired_raw)
        return json.loads(paired_raw)["device_token"]

    def _open_page(self, context):
        page = context.new_page()
        page.goto(f"{self.base_url}/legacy?project={_PROJECT_ID}", wait_until="domcontentloaded")
        page.wait_for_function(_SYNCED_JS, timeout=20000)
        return page

    def _stub_tasks_if_missing(self, context) -> None:
        probe_status, _ = self._http_raw(f"/api/v1/trace/tasks?project={_PROJECT_ID}&limit=1")
        if probe_status == 404:
            context.route("**/api/v1/trace/tasks**", lambda route: route.fulfill(
                status=200, content_type="application/json",
                body=json.dumps({
                    "schema": "synodx-trace-tasks/1", "project_id": _PROJECT_ID,
                    "visibility_epoch": "e-f2", "projection_revision": "r-f2",
                    "items": [], "pagination": {"limit": 1, "offset": 0, "total": 0,
                                                "next_cursor": None, "has_more": False,
                                                "drifted": False, "drift_reason": None},
                })))

    @staticmethod
    def _enter_legacy_raw_trace(page) -> None:
        btn = page.locator("#trace-open-legacy-btn")
        if btn.count() > 0:
            label = (btn.first.text_content() or "").strip()
            if "旧版原始事件" in label:
                btn.first.click()

    @staticmethod
    def _wait_trace_ready(page, min_bars: int = 1) -> None:
        TraceAnalyticsPlaywrightE2ETests._enter_legacy_raw_trace(page)
        page.wait_for_function(_TRACE_READY_JS, arg=min_bars, timeout=20000)

    @staticmethod
    def _wait_plan_ready(page, state: str | None = None) -> None:
        page.wait_for_function("""(wanted) => {
          const panel = document.getElementById('plan-review-panel');
          const holder = panel ? panel.closest('.flow-subview') : null;
          if (!panel || !holder || holder.classList.contains('hidden')) return false;
          const options = document.querySelectorAll('#plan-review-select option');
          const current = (document.getElementById('plan-review-state')?.textContent || '').trim();
          if (!options.length || !current || current === 'unknown') return false;
          return !wanted || current === wanted;
        }""", arg=state, timeout=20000)

    @staticmethod
    def _open_plan_review(page) -> None:
        page.click('.flow-subtab[data-flow-view="plan-review"]')
        TraceAnalyticsPlaywrightE2ETests._wait_plan_ready(page)

    @staticmethod
    def _open_trace(page) -> None:
        page.click('.flow-subtab[data-flow-view="trace"]')
        page.wait_for_selector('[data-flow-panel="trace"]:not(.hidden)', timeout=20000)

    def _seed_telemetry(self) -> None:
        _record(self.root, "wp-l2b-seed", now_ts=int(time.time()) - 5, duration_ms=1000)

    def _open_mocked_trace(self, route_handler, *, min_bars: int = 1,
                           width: int = 1440, height: int = 900):
        context = self._new_context(viewport={"width": width, "height": height})
        context.route("**/api/v1/trace/timeline**", route_handler)
        page = context.new_page()
        page.goto(f"{self.base_url}/legacy?project={_PROJECT_ID}", wait_until="domcontentloaded")
        page.wait_for_function(_SYNCED_JS, timeout=20000)
        self._wait_trace_ready(page, min_bars)
        return page

    @staticmethod
    def _select_span_row(page, span_id: str) -> None:
        page.locator(
            f'#trace-span-table .trace-span-row[data-span-id="{span_id}"]').click()
        page.wait_for_selector("#trace-span-inspector #trace-task-context", timeout=10000)

    @staticmethod
    def _plan_detail_requests(requests, plan_id: str):
        path = "/api/v1/plan-reviews/" + plan_id
        return [request for request in requests
                if urlsplit(request.url).path == path]

    @staticmethod
    def _route_semantic_timeline(route, meta: dict) -> None:
        response = route.fetch()
        data = response.json()
        track_labels = {
            "cli_dispatch:exec": "开发实现",
            "cli_dispatch:review": "代码评审",
            "cli_dispatch:supervision": "独立监督",
            "watched_exec": "受控本地执行",
            "plan_cross_review": "计划交叉评审",
            "mobile_turns": "移动/会话任务",
            "project_stages": "项目阶段",
            "trellis_spec": "规范与契约",
        }
        for span in data.get("spans") or []:
            if not isinstance(span, dict):
                continue
            info = meta.get(str(span.get("source_record_id") or "")) or {}
            for key, value in info.items():
                if not span.get(key):
                    span[key] = value
            if span.get("source_kind") == "plan_review" and not span.get("audit_verdict"):
                raw = span.get("raw_detail")
                verdict = raw.get("verdict") if isinstance(raw, dict) else None
                if verdict:
                    span["audit_verdict"] = str(verdict).upper()
        for track in data.get("tracks") or []:
            if isinstance(track, dict) and not track.get("display_label"):
                label = track_labels.get(str(track.get("track_id") or ""))
                if label:
                    track["display_label"] = label
        route.fulfill(
            status=response.status, content_type="application/json",
            body=json.dumps(data, ensure_ascii=False))

    @staticmethod
    def _assert_semantic_tracks_and_table(page) -> None:
        tracks = page.evaluate("""() => Array.from(
          document.querySelectorAll('#trace-tracks-canvas .trace-track-label')
        ).map(node => ({
          id: node.getAttribute('data-track-id') || '',
          title: node.getAttribute('title') || '',
          text: node.querySelector('span')?.textContent || '',
        }))""")
        by_id = {track["id"]: track for track in tracks}
        assert by_id["cli_dispatch:exec"]["text"] == "开发实现", by_id
        assert "CLI Execution" in by_id["cli_dispatch:exec"]["title"], by_id
        assert by_id["cli_dispatch:review"]["text"] == "代码评审", by_id
        assert by_id["plan_cross_review"]["text"] == "计划交叉评审", by_id
        table = page.locator("#trace-span-table")
        table_text = table.inner_text()
        for header in ("任务包 / 执行内容", "职责", "执行状态", "治理结论",
                       "模型", "时间与耗时"):
            assert header in table_text
        assert "Stage Untimed Semantic" in table_text
        blocked_text = table.locator(".trace-span-row", has_text="阻断任务包").inner_text()
        assert "执行完成" in blocked_text and "阻断" in blocked_text
        assert "通过" not in blocked_text
        short_text = table.locator(".trace-span-row", has_text="短任务包").inner_text()
        assert "执行完成" in short_text and "需修改" in short_text
        assert "已提交" in table_text and "评审中 / 未知" in table_text

    @staticmethod
    def _assert_compact_metrics(metrics: dict, viewport_width: int,
                                *, check_topbar: bool = True) -> None:
        assert metrics["overflow"] <= 0, metrics
        assert metrics["canvasOverflowX"] == "auto", metrics
        assert metrics["wrapOverflowX"] == "auto", metrics
        assert metrics["canvasRight"] <= viewport_width + 0.5, metrics
        assert metrics["wrapRight"] <= viewport_width + 0.5, metrics
        if check_topbar:
            assert metrics["topbarHeight"] <= 60.0, metrics
        assert metrics["gapCount"] >= 1, metrics
        assert metrics["bars"], metrics
        for bar in metrics["bars"]:
            assert bar["density"] == "full", bar
            assert bar["width"] >= 156.0, bar

    @staticmethod
    def _trace_layout_metrics(page) -> dict:
        return page.evaluate("""() => {
          const canvas = document.getElementById('trace-tracks-canvas');
          const wrap = document.getElementById('trace-span-table-wrap');
          const bars = Array.from(canvas.querySelectorAll('.trace-bar')).map(bar => ({
            sid: bar.getAttribute('data-span-id') || '',
            density: bar.getAttribute('data-density') || '',
            width: bar.getBoundingClientRect().width,
          }));
          const header = document.querySelector('header.topbar');
          return {
            overflow: document.documentElement.scrollWidth - window.innerWidth,
            canvasOverflowX: getComputedStyle(canvas).overflowX,
            wrapOverflowX: wrap ? getComputedStyle(wrap).overflowX : '',
            canvasRight: canvas.getBoundingClientRect().right,
            wrapRight: wrap ? wrap.getBoundingClientRect().right : 0,
            gapCount: canvas.querySelectorAll('.trace-compact-gap').length,
            topbarHeight: header ? header.getBoundingClientRect().height : 0,
            innerWidth: window.innerWidth,
            bars,
          };
        }""")

    @staticmethod
    def _stat_value(page, key: str) -> str:
        return page.evaluate("""(key) => {
          const chip = document.querySelector('#trace-completion-stats [data-stat="' + key + '"]');
          const value = chip ? chip.querySelector('.trace-stats-value') : null;
          return value ? String(value.textContent || '').trim() : '';
        }""", key)

    @staticmethod
    def _trace_snapshot(page) -> dict:
        return page.evaluate("""() => {
          const canvas = document.getElementById('trace-tracks-canvas');
          const bars = Array.from(canvas.querySelectorAll('.trace-bar')).map((bar) => ({
            sid: bar.getAttribute('data-span-id') || '',
            label: (bar.querySelector('.trace-bar-label')?.textContent || '').trim(),
            left: parseFloat(bar.style.left || 'NaN'),
            width: parseFloat(bar.style.width || 'NaN'),
            title: bar.getAttribute('title') || '',
            density: bar.getAttribute('data-density') || '',
          }));
          const rows = Array.from(canvas.querySelectorAll('.trace-track-row')).map((row) => ({
            label: row.querySelector('.trace-track-label')?.getAttribute('title') || '',
            trackId: row.querySelector('.trace-track-label')?.getAttribute('data-track-id') || '',
            hasLane: Boolean(row.querySelector('.trace-track-lane')),
          }));
          const strip = document.getElementById('trace-untimed-strip');
          return {
            bars,
            rows,
            axis: (canvas.querySelector('.trace-axis-summary')?.textContent || ''),
            flowPaths: canvas.querySelectorAll('.trace-flow-svg .trace-flow-path').length,
            untimedHidden: strip ? strip.hidden : null,
            untimedText: strip ? strip.innerText : '',
            untimedChips: strip ? strip.querySelectorAll('.trace-untimed-chip').length : 0,
            inspectorText: document.getElementById('trace-span-inspector')?.innerText || '',
          };
        }""")

    @staticmethod
    def _dense_span_layout(page) -> dict:
        return page.evaluate("""() => {
          const bars = (sid) => document.querySelector(
            '#trace-tracks-canvas .trace-bar[data-span-id="' + sid + '"]');
          const a = bars('dispatch:short-exec-r1:1');
          const b = bars('dispatch:short-exec-r2:1');
          if (!a || !b) return {missing: true};
          const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
          const laneA = a.closest('.trace-track-lane'), laneB = b.closest('.trace-track-lane');
          return {
            sameLane: Boolean(laneA && laneA === laneB),
            horizontalClose: Math.abs(ra.left - rb.left) < Math.min(ra.width, rb.width),
            verticalSeparated: ra.bottom <= rb.top || rb.bottom <= ra.top,
            overlapArea: !(ra.right <= rb.left || rb.right <= ra.left ||
                           ra.bottom <= rb.top || rb.bottom <= ra.top),
            topDelta: Math.abs(ra.top - rb.top),
            widthA: ra.width, widthB: rb.width,
            heightA: ra.height, heightB: rb.height,
            topA: ra.top, bottomA: ra.bottom, topB: rb.top, bottomB: rb.bottom,
            leftDelta: Math.abs(ra.left - rb.left),
            laneWidth: laneA ? laneA.getBoundingClientRect().width : 0,
          };
        }""")

    @staticmethod
    def _short_span_flow_alignment(page, span_id: str) -> dict:
        return page.evaluate("""(sid) => {
          const svg = document.querySelector('#trace-tracks-canvas .trace-flow-svg');
          if (!svg) return {missing: true};
          const path = svg.querySelector('.trace-flow-path');
          const bar = document.querySelector(
            '#trace-tracks-canvas .trace-bar[data-span-id="' + sid + '"]');
          if (!path || !bar) return {missing: true, d: path ? path.getAttribute('d') : ''};
          const d = path.getAttribute('d') || '';
          const nums = (d.match(/-?\\d+(?:\\.\\d+)?/g) || []).map(Number);
          if (nums.length < 8) return {missing: true, d};
          const br = bar.getBoundingClientRect();
          const sr = svg.getBoundingClientRect();
          let startX, startY, svgVisible;
          if (sr.width > 0 && sr.height > 0) {
            const vb = svg.viewBox.baseVal;
            startX = sr.left + (nums[0] / vb.width) * sr.width;
            startY = sr.top + (nums[1] / vb.height) * sr.height;
            svgVisible = true;
          } else {
            const lane = bar.closest('.trace-track-lane');
            if (!lane) return {missing: true, d};
            const lr = lane.getBoundingClientRect();
            startX = lr.left + (nums[0] / 1000) * lr.width;
            startY = br.top + br.height / 2;
            svgVisible = false;
          }
          return {
            dx: Math.abs(startX - (br.left + br.width / 2)),
            dy: svgVisible ? Math.abs(startY - (br.top + br.height / 2)) : 0,
            svgVisible,
            d,
          };
        }""", span_id)

    @staticmethod
    def _wait_predicate(page, predicate, timeout: float = 10.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            page.wait_for_timeout(50)
        return bool(predicate())

    @staticmethod
    def _parsed_query(url: str) -> dict:
        return parse_qs(urlsplit(url).query)

    @staticmethod
    def _last_request(requests: list, path: str):
        matches = [request for request in requests if urlsplit(request.url).path == path]
        return matches[-1] if matches else None

    def test_2026_trace_waterfall_flows_inspector_and_stats(self) -> None:
        now = int(time.time())
        _write_project_stage_workflow(self.root, "Stage Untimed T3")
        _real_plan_ledger(
            self.root, "req-t3b-trace", plan_id=_PLAN_ID_APPROVED,
            sha=_PLAN_SHA_APPROVED, state="approved", now_ts=now - 1400,
            frozen_at=now - 1500, submitted_at=now - 1450,
            approved_claim="2026 plan approved")
        bindings = {"slice_id": "slice-t3b", "wp_id": "wp-t3b-trace"}
        _record(
            self.root, "watch-t3b-1", now_ts=now - 1200, role="WATCHED-EXEC",
            source_kind="watched_exec", pool="local-exec", model="watched-exec",
            turn_id="watch-task-t3b", duration_ms=1000)
        _record(
            self.root, "exec-t3b-1", now_ts=now - 1000, model="model-t3b-real",
            duration_ms=20000, plan_id=_PLAN_ID_APPROVED,
            plan_anchor_digest=_PLAN_SHA_APPROVED,
            cost_estimate={
                "usage_source": "runtime_reported", "cost_source": "pricing_table",
                "cost_usd": 1.25, "input_tokens": 100,
            },
            token_usage={
                "usage_source": "runtime_reported", "input_tokens": 120,
                "output_tokens": 30, "total_tokens": 150,
            }, **bindings)
        _record(
            self.root, "review-t3b-1", now_ts=now - 800, role="REVIEW-1",
            model="model-t3b-real", duration_ms=5000, audit_verdict="PASS",
            **bindings)
        _record(
            self.root, "sup-t3b-1", now_ts=now - 400, role="SUP-1",
            model="model-t3b-real", duration_ms=30000, audit_verdict="SUPPORT",
            **bindings)
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        requests, responses = [], []
        page.on("request", lambda request: requests.append(request)
                if urlsplit(request.url).path == "/api/v1/trace/timeline" else None)
        page.on("response", lambda response: responses.append(response)
                if urlsplit(response.url).path == "/api/v1/trace/timeline"
                and response.status == 200 else None)
        page.goto(f"{self.base_url}/legacy?project={_PROJECT_ID}", wait_until="domcontentloaded")
        page.wait_for_function(_SYNCED_JS, timeout=20000)
        self._wait_trace_ready(page, 4)
        self.assertTrue(requests)
        self.assertEqual(self._parsed_query(requests[0].url).get("order"), ["latest"])
        payload = responses[-1].json()
        self.assertEqual(payload["spans"][0]["source_record_id"], "sup-t3b-1")
        tracks = {track["track_id"] for track in payload["tracks"]}
        for track_id in (
                "cli_dispatch:exec", "cli_dispatch:review", "cli_dispatch:supervision",
                "watched_exec", "plan_cross_review"):
            self.assertIn(track_id, tracks)
        snapshot = self._trace_snapshot(page)
        self.assertFalse(snapshot["untimedHidden"])
        self.assertIn("Stage Untimed T3", snapshot["untimedText"])
        self.assertGreaterEqual(snapshot["untimedChips"], 1)
        self.assertIn("2026", snapshot["axis"])
        lane_rows = {row["trackId"]: row["label"]
                     for row in snapshot["rows"] if row["hasLane"]}
        track_protocol = {track["track_id"]: track["label"]
                          for track in payload["tracks"]}
        track_shown = {
            track["track_id"]: (track.get("display_label") or track["label"])
            for track in payload["tracks"]}
        for track_id in ("cli_dispatch:exec", "cli_dispatch:review",
                         "cli_dispatch:supervision", "watched_exec",
                         "plan_cross_review"):
            self.assertIn(track_id, lane_rows, lane_rows)
            self.assertIn(track_shown[track_id], lane_rows[track_id])
            self.assertIn(track_protocol[track_id], lane_rows[track_id])
        lefts = [bar["left"] for bar in snapshot["bars"]]
        self.assertTrue(lefts)
        self.assertTrue(all(left == left for left in lefts))
        self.assertLess(min(lefts), 95.0)
        self.assertFalse(all(left > 95.0 for left in lefts))
        self.assertTrue(any("sup-t3b-1" in bar["title"] or "SUP-1" in bar["label"]
                            for bar in snapshot["bars"]))
        self.assertEqual(self._stat_value(page, "completed_tasks"), "1")
        self.assertEqual(self._stat_value(page, "watched_exec_runs_total"), "1")
        page.locator(".trace-bar", has_text="EXEC-E2 model-t3b-real").first.click()
        page.wait_for_function(
            "document.querySelectorAll('#trace-tracks-canvas .trace-flow-path').length >= 2",
            timeout=10000)
        after_click = self._trace_snapshot(page)
        inspector = after_click["inspectorText"]
        self.assertIn("model-t3b-real", inspector)
        self.assertIn("1.2500", inspector)
        self.assertIn("pricing_table", inspector)
        self.assertIn("reviews", inspector)
        self.assertIn("triggers", inspector)
        self.assertGreaterEqual(after_click["flowPaths"], 2)

    def test_trace_semantic_compact_table_viewports_and_linked_selection(self) -> None:
        now = int(time.time())
        _write_project_stage_workflow(self.root, "Stage Untimed Semantic")
        _real_plan_ledger(
            self.root, "req-e2e-sem", plan_id="plan-e2e-sem",
            sha="9" * 64, state="approved", now_ts=now - 200)
        bindings = {"slice_id": "slice-sem", "wp_id": "wp-sem"}
        # WP-S1/WP-S2 合入后，真实后端投影会从落盘的 wp_title 生成
        # display_title；无语义标题的合成 Span 会降级为 label，夹具 meta 的
        # `if not span.get(key)` 不再注入，因此这里直接经真实遥测写入标题。
        _record(
            self.root, "sem-blocked", now_ts=now - 4 * 3600, role="EXEC-E2",
            model="m-block", duration_ms=1000, ok=True,
            audit_verdict="BLOCK", wp_title="阻断任务包",
            slice_title="语义切片", **bindings)
        _record(
            self.root, "sem-short", now_ts=now - 10, role="REVIEW-1",
            model="m-rev", duration_ms=8, ok=True,
            audit_verdict="CHANGES_REQUESTED", wp_title="短任务包",
            slice_title="语义切片", **bindings)
        meta = {
            "sem-blocked": {
                "display_title": "阻断任务包", "role_label": "开发实现",
                "audit_verdict": "BLOCK", "slice_title": "语义切片",
                "task_summary": "跨包集成联调与全链路验收"},
            "sem-short": {
                "display_title": "短任务包", "role_label": "代码评审",
                "audit_verdict": "CHANGES_REQUESTED", "slice_title": "语义切片",
                "task_summary": "评审短任务"},
            "sem-live": {
                "display_title": "实时任务", "role_label": "开发实现",
                "audit_verdict": "PASS"},
        }
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        page.route(
            "**/api/v1/trace/timeline**",
            lambda route: self._route_semantic_timeline(route, meta))
        page.goto(f"{self.base_url}/legacy?project={_PROJECT_ID}", wait_until="domcontentloaded")
        page.wait_for_function(_SYNCED_JS, timeout=20000)
        self._wait_trace_ready(page, 2)
        self._assert_semantic_tracks_and_table(page)
        self._select_span_row(page, "dispatch:sem-blocked:1")
        self.assertTrue(page.locator(
            '#trace-tracks-canvas .trace-bar.is-selected[data-span-id="dispatch:sem-blocked:1"]'
        ).count() == 1)
        self.assertEqual(page.locator("#trace-task-context").count(), 1)
        inspector = page.locator("#trace-span-inspector").inner_text()
        self.assertIn("任务详情", inspector)
        self.assertIn("阻断任务包", inspector)
        self.assertIn("执行完成", inspector)
        self.assertIn("阻断", inspector)
        page.locator(
            '#trace-tracks-canvas .trace-bar[data-span-id="dispatch:sem-short:1"]').click()
        self.assertTrue(page.locator(
            '#trace-span-table .trace-span-row.is-selected[data-span-id="dispatch:sem-short:1"]'
        ).count() == 1)
        _record(
            self.root, "sem-live", now_ts=int(time.time()) + 5, role="EXEC-E2",
            model="m-live", duration_ms=1000, ok=True, audit_verdict="PASS",
            **bindings)
        page.wait_for_selector(
            '#trace-span-table .trace-span-row[data-span-id="dispatch:sem-live:1"]',
            timeout=10000)
        self.assertTrue(page.locator(
            '#trace-span-table .trace-span-row.is-selected[data-span-id="dispatch:sem-short:1"]'
        ).count() == 1)
        page.select_option("#trace-layout-mode", "compact")
        page.wait_for_function(
            "document.querySelectorAll('#trace-tracks-canvas .trace-compact-gap').length >= 1",
            timeout=10000)
        self._assert_compact_metrics(self._trace_layout_metrics(page), 1440)
        page.set_viewport_size({"width": 600, "height": 900})
        page.wait_for_function(
            "window.innerWidth === 600 && document.documentElement.scrollWidth <= 600",
            timeout=10000)
        self._assert_compact_metrics(
            self._trace_layout_metrics(page), 600, check_topbar=False)
        page.select_option("#trace-layout-mode", "timeline")
        page.wait_for_function(
            "document.querySelectorAll('#trace-tracks-canvas .trace-compact-gap').length === 0",
            timeout=10000)
        timeline_metrics = self._trace_layout_metrics(page)
        self.assertLessEqual(timeline_metrics["overflow"], 0, timeline_metrics)

    def test_trace_density_matches_rendered_width_at_63_64_147_148px(self) -> None:
        self._seed_telemetry()
        payload_box = {"payload": _trace_payload(
            [{"span_id": "density-seed", "source_kind": "cli_dispatch",
              "display_title": "密度种子", "label": "seed",
              "start_ms": 1780272000000, "duration_ms": 1000}],
            [{"track_id": "cli_dispatch", "label": "CLI Execution",
              "display_label": "开发实现"}])}
        page = self._open_mocked_trace(
            lambda route: route.fulfill(
                status=200, content_type="application/json",
                body=json.dumps(payload_box["payload"], ensure_ascii=False)),
            min_bars=1)
        measure_lane_js = """() => {
          const canvas = document.getElementById('trace-tracks-canvas');
          const gutter = window.innerWidth <= 767 ? 0 : 148;
          return Math.max(320, canvas.clientWidth - gutter);
        }"""
        lane_px = int(page.evaluate(measure_lane_js))
        desired_lane = 1000
        if lane_px != desired_lane:
            target_width = 1440 + (desired_lane - lane_px)
            page.set_viewport_size({"width": target_width, "height": 900})
            page.wait_for_function(
                "(w) => window.innerWidth === w", arg=target_width, timeout=10000)
            lane_px = int(page.evaluate(measure_lane_js))
        self.assertEqual(lane_px, desired_lane, lane_px)
        base_ms = 1780272000000
        targets = (("dens-63", 63, "compact", True),
                   ("dens-64", 64, "label", True),
                   ("dens-147", 147, "label", True),
                   ("dens-148", 148, "full", False))
        spans = [{"span_id": "dens-anchor", "source_kind": "cli_dispatch",
                  "track_id": "track-anchor", "display_title": "锚点",
                  "label": "anchor", "start_ms": base_ms,
                  "duration_ms": lane_px}]
        tracks = [{"track_id": "track-anchor", "label": "Anchor"}]
        for sid, width_px, _density, _has_ext in targets:
            spans.append({
                "span_id": sid, "source_kind": "cli_dispatch",
                "track_id": "track-" + sid, "display_title": f"密度{sid}",
                "label": sid, "start_ms": base_ms, "duration_ms": width_px})
            tracks.append({"track_id": "track-" + sid, "label": sid})
        payload_box["payload"] = _trace_payload(spans, tracks)
        page.evaluate("window.__coopTraceUI.reload('project-a')")
        self._wait_trace_ready(page, 5)
        data = page.evaluate(_EXT_LAYOUT_GEOMETRY_JS)
        by_id = {item["sid"]: item for item in data["bars"]}
        exts = {item["sid"]: item for item in data["exts"]}
        for sid, target, density, has_ext in targets:
            bar = by_id[sid]
            self.assertAlmostEqual(bar["width"], target, delta=0.5, msg=bar)
            self.assertEqual(bar["density"], density, bar)
            ext = exts.get(sid)
            if has_ext:
                self.assertEqual(bar["hasExtAttr"], "1", bar)
                self.assertTrue(ext and ext["visible"], (bar, ext))
                self.assertGreater(len(ext["text"]), 0, ext)
                self.assertLessEqual(bar["labelWidth"], 1.5, bar)
                self.assertLessEqual(bar["durWidth"], 1.5, bar)
            else:
                self.assertEqual(bar["hasExtAttr"], "", bar)
                self.assertIsNone(ext, (bar, ext))
                self.assertGreater(bar["labelWidth"], 1.5, bar)
                self.assertGreater(bar["durWidth"], 1.5, bar)
        anchor = by_id["dens-anchor"]
        self.assertGreaterEqual(anchor["width"], 148.0, anchor)
        self.assertEqual(anchor["density"], "full", anchor)
        self.assertNotIn("dens-anchor", exts)

    def test_trace_external_labels_nonblank_nonoverlapping_with_left_flip(self) -> None:
        self._seed_telemetry()
        base = 1780272000000
        long_cn = "这是一个非常非常长的中文语义标签用于验证外置标签截断与零重叠"
        long_en = "VeryLongSemanticLabelForNarrowBarExternalLayoutVerification"
        spans = [
            {"span_id": "narrow", "source_kind": "cli_dispatch",
             "track_id": "cli_dispatch", "display_title": "窄条", "label": "N",
             "start_ms": base, "duration_ms": 100},
            {"span_id": "long-cn", "source_kind": "cli_dispatch",
             "track_id": "cli_dispatch", "display_title": long_cn, "label": "C",
             "start_ms": base + 1000, "duration_ms": 250},
            {"span_id": "long-en", "source_kind": "cli_dispatch",
             "track_id": "cli_dispatch", "display_title": long_en, "label": "E",
             "start_ms": base + 3000, "duration_ms": 350},
            {"span_id": "centered", "source_kind": "cli_dispatch",
             "track_id": "cli_dispatch", "display_title": "居中窄条", "label": "M",
             "start_ms": base + 5000, "duration_ms": 100},
            {"span_id": "right-edge", "source_kind": "cli_dispatch",
             "track_id": "cli_dispatch", "display_title": "右缘左翻", "label": "R",
             "start_ms": base + 9700, "duration_ms": 300},
        ]
        payload = _trace_payload(
            spans, [{"track_id": "cli_dispatch", "label": "CLI Execution",
                     "display_label": "开发实现"}])
        page = self._open_mocked_trace(_trace_route_handler(payload), min_bars=5)
        data = page.evaluate(_EXT_LAYOUT_GEOMETRY_JS)
        bars = {item["sid"]: item for item in data["bars"]}
        exts = {item["sid"]: item for item in data["exts"]}
        self.assertEqual(len(bars), 5, data)
        self.assertEqual(len(exts), 5, data)
        for bar in bars.values():
            self.assertLess(bar["width"], 148, bar)
        self.assertTrue(exts["right-edge"]["isLeft"], exts["right-edge"])
        self.assertFalse(exts["narrow"]["isLeft"], exts["narrow"])
        for sid, bar in bars.items():
            ext = exts[sid]
            self.assertEqual(bar["hasExtAttr"], "1", bar)
            self.assertTrue(ext["visible"], ext)
            self.assertGreater(ext["width"], 1, ext)
            self.assertTrue(ext["text"], ext)
            self.assertEqual(ext["ariaHidden"], "true", ext)
            self.assertIsNone(ext["tabIndex"], ext)
            self.assertAlmostEqual(bar["top"], ext["top"], delta=1.5, msg=(bar, ext))
            gap = (bar["left"] - ext["right"]) if ext["isLeft"] else (
                ext["left"] - bar["right"])
            self.assertAlmostEqual(gap, 6.0, delta=1.5, msg=(sid, gap))
            self.assertGreaterEqual(ext["left"], data["lane"]["left"] - 0.5, ext)
            self.assertLessEqual(ext["right"], data["lane"]["right"] + 0.5, ext)
        items = data["bars"] + data["exts"]
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                a, b = items[i], items[j]
                separated = (a["right"] <= b["left"] + 0.5 or
                             b["right"] <= a["left"] + 0.5 or
                             a["bottom"] <= b["top"] + 0.5 or
                             b["bottom"] <= a["top"] + 0.5)
                self.assertTrue(separated, (a, b))
        self.assertIn("非常非常长", exts["long-cn"]["text"])
        self.assertIn("VeryLongSemanticLabel", exts["long-en"]["text"])

    def test_trace_zoom_buttons_sequence_100_150_225_100(self) -> None:
        self._seed_telemetry()
        base = 1780272000000
        spans = [
            {"span_id": "zoom-anchor", "source_kind": "cli_dispatch",
             "track_id": "anchor-track", "display_title": "锚点", "label": "A",
             "start_ms": base, "duration_ms": 10000},
            {"span_id": "zoom-target", "source_kind": "cli_dispatch",
             "track_id": "target-track", "display_title": "缩放目标", "label": "Z",
             "start_ms": base + 1000, "duration_ms": 3000},
        ]
        payload = _trace_payload(spans, [
            {"track_id": "anchor-track", "label": "Anchor"},
            {"track_id": "target-track", "label": "Target"},
        ])
        page = self._open_mocked_trace(_trace_route_handler(payload), min_bars=2)
        states = [page.evaluate(_ZOOM_STATE_JS, "zoom-target")]
        for selector, expected in (("#trace-zoom-in", "150%"),
                                   ("#trace-zoom-in", "225%"),
                                   ("#trace-zoom-reset", "100%")):
            page.click(selector)
            state = page.evaluate(_ZOOM_STATE_JS, "zoom-target")
            self.assertEqual(state["button"], expected, state)
            states.append(state)
        self.assertEqual(states[0]["button"], "100%", states[0])
        base_lane = states[0]["innerWidthPx"] - 148
        self.assertGreater(base_lane, 0, states[0])
        for state, zoom in zip(states, (1.0, 1.5, 2.25, 1.0)):
            total_lane = int(base_lane * zoom + 0.5)
            self.assertAlmostEqual(
                state["innerWidthPx"], total_lane + 148, delta=1.0, msg=state)
            expected_bar = int(0.3 * total_lane + 0.5)
            self.assertAlmostEqual(
                state["barWidth"], expected_bar, delta=1.5, msg=state)
            self.assertEqual(state["barDensity"], "full", state)
        self.assertAlmostEqual(
            states[-1]["innerWidthPx"], states[0]["innerWidthPx"], delta=1.0)
        self.assertAlmostEqual(
            states[-1]["barWidth"], states[0]["barWidth"], delta=1.5)

    def test_trace_external_label_click_selects_without_aria_hidden_focus(self) -> None:
        self._seed_telemetry()
        base = 1780272000000
        spans = [
            {"span_id": "click-anchor", "source_kind": "cli_dispatch",
             "track_id": "anchor-track", "display_title": "锚点", "label": "A",
             "start_ms": base, "duration_ms": 10000},
            {"span_id": "label-target", "source_kind": "cli_dispatch",
             "track_id": "target-track", "display_title": "可点击外置标签",
             "label": "T", "pool": "gemini-web-pool", "selected_model": "carbon",
             "status": "ok", "ok": True, "start_ms": base + 1000,
             "duration_ms": 100},
        ]
        payload = _trace_payload(spans, [
            {"track_id": "anchor-track", "label": "Anchor"},
            {"track_id": "target-track", "label": "Target"},
        ])
        page = self._open_mocked_trace(_trace_route_handler(payload), min_bars=2)
        ext = page.locator('.trace-ext-label[data-ext-for="label-target"]')
        self.assertEqual(ext.count(), 1)
        self.assertEqual(ext.evaluate("n => n.tagName"), "SPAN")
        self.assertTrue(ext.is_visible())
        self.assertIsNone(ext.get_attribute("tabindex"))
        self.assertEqual(ext.get_attribute("aria-hidden"), "true")
        ext.click()
        page.wait_for_selector(
            '#trace-tracks-canvas .trace-bar.is-selected[data-span-id="label-target"]',
            timeout=10000)
        focus = page.evaluate("""() => {
          const active = document.activeElement;
          return {
            tag: active ? active.tagName : '',
            insideAriaHidden: Boolean(active && active.closest &&
              active.closest('[aria-hidden="true"]')),
            isExtLabel: Boolean(active && active.classList &&
              active.classList.contains('trace-ext-label')),
          };
        }""")
        self.assertFalse(focus["insideAriaHidden"], focus)
        self.assertFalse(focus["isExtLabel"], focus)
        self.assertNotEqual(focus["tag"], "SPAN", focus)
        self.assertEqual(page.locator(
            '.trace-ext-label.is-selected[data-ext-for="label-target"]').count(), 1)
        inspector = page.locator("#trace-span-inspector").inner_text()
        self.assertIn("可点击外置标签", inspector)
        self.assertIn("gemini-web-pool · carbon", inspector)

    def test_compact_after_horizontal_scroll_resets_per_track_left_and_flow(self) -> None:
        self._seed_telemetry()
        base = 1780272000000
        hour = 3600 * 1000
        spans = [
            {"span_id": "exec-early", "source_kind": "cli_dispatch",
             "track_id": "cli_dispatch:exec", "display_title": "执行早期",
             "label": "E", "endpoint_id": "ep-exec", "start_ms": base,
             "duration_ms": 1000},
            {"span_id": "exec-late", "source_kind": "cli_dispatch",
             "track_id": "cli_dispatch:exec", "display_title": "执行晚期",
             "label": "E2", "endpoint_id": "ep-late",
             "start_ms": base + 4 * hour, "duration_ms": 1000},
            {"span_id": "review-mid", "source_kind": "cli_dispatch",
             "track_id": "cli_dispatch:review", "display_title": "评审中期",
             "label": "R", "endpoint_id": "ep-review",
             "start_ms": base + 2 * hour, "duration_ms": 1000},
            {"span_id": "watch-mid", "source_kind": "watched_exec",
             "track_id": "watched_exec", "display_title": "受控执行",
             "label": "W", "endpoint_id": "ep-watch",
             "start_ms": base + 3 * hour, "duration_ms": 1000},
        ]
        tracks = [
            {"track_id": "cli_dispatch:exec", "label": "CLI Execution",
             "display_label": "开发实现"},
            {"track_id": "cli_dispatch:review", "label": "Code Review",
             "display_label": "代码评审"},
            {"track_id": "watched_exec", "label": "Watched Exec",
             "display_label": "受控本地执行"},
        ]
        flows = [{"relation_type": "reviews", "from_endpoint_id": "ep-exec",
                  "to_endpoint_id": "ep-review", "evidence_version": "v1"}]
        page = self._open_mocked_trace(
            _trace_route_handler(_trace_payload(spans, tracks, flows)), min_bars=4)
        page.click("#trace-zoom-in")
        page.click("#trace-zoom-in")
        scrolled = page.evaluate("""() => {
          const canvas = document.getElementById('trace-tracks-canvas');
          const max = canvas.scrollWidth - canvas.clientWidth;
          canvas.scrollLeft = Math.min(180, Math.max(0, max));
          return {scrollLeft: canvas.scrollLeft, maxScroll: max};
        }""")
        self.assertGreater(scrolled["scrollLeft"], 0, scrolled)
        page.select_option("#trace-layout-mode", "compact")
        page.wait_for_function(
            "document.querySelectorAll('#trace-tracks-canvas .trace-compact-gap').length >= 1",
            timeout=10000)
        compact = page.evaluate(_COMPACT_FIRST_BAR_JS)
        self.assertEqual(compact["scrollLeft"], 0, compact)
        nonempty = [row for row in compact["rows"] if not row["empty"]]
        self.assertGreaterEqual(len(nonempty), 3, compact)
        for row in nonempty:
            self.assertEqual(row["firstStyleLeft"], "0px", row)
            self.assertAlmostEqual(row["deltaLeft"], 0.0, delta=0.5, msg=row)
            self.assertTrue(row["visible"], row)
            self.assertTrue(row["inCanvasViewport"], row)
            self.assertEqual(row["extCount"], 0, row)
        page.click('#trace-tracks-canvas .trace-bar[data-span-id="exec-early"]')
        page.wait_for_function(
            "document.querySelectorAll('#trace-tracks-canvas .trace-flow-path').length >= 1",
            timeout=10000)
        align = page.evaluate(
            _FLOW_ALIGNMENT_JS, {"from": "exec-early", "to": "review-mid"})
        self.assertFalse(align.get("missing"), align)
        self.assertNotEqual(align["fromTrack"], align["toTrack"], align)
        for key in ("startDx", "startDy", "endDx", "endDy"):
            self.assertLessEqual(align[key], 1.5, align)

    def test_trace_fluid_table_pool_model_1280_1440_1920(self) -> None:
        self._seed_telemetry()
        base = 1780272000000
        spans = [
            {"span_id": "pool-op", "source_kind": "cli_dispatch",
             "track_id": "cli_dispatch",
             "display_title": "跨包集成验收与流体清单超长中文标题验证",
             "slice_title": "语义切片标题", "role_label": "开发实现",
             "selected_model": "carbon", "pool": "gemini-web-pool",
             "status": "ok", "ok": True, "audit_verdict": "PASS",
             "start_ms": base, "duration_ms": 1000},
            {"span_id": "pool-long", "source_kind": "cli_dispatch",
             "track_id": "cli_dispatch",
             "display_title": "LongEnglishTitleForFluidTableWrappingCheck",
             "role_label": "代码评审", "selected_model": "hy4flash-free",
             "pool": "codebuddy-pool", "status": "ok", "ok": True,
             "audit_verdict": "CHANGES_REQUESTED",
             "start_ms": base + 2000, "duration_ms": 1000},
        ]
        payload = _trace_payload(
            spans, [{"track_id": "cli_dispatch", "label": "CLI Execution",
                     "display_label": "开发实现"}])
        page = self._open_mocked_trace(
            _trace_route_handler(payload), min_bars=2, width=1280)
        self._select_span_row(page, "pool-op")
        for width in (1280, 1440, 1920):
            page.set_viewport_size({"width": width, "height": 900})
            page.wait_for_function(
                "(w) => window.innerWidth === w", arg=width, timeout=10000)
            metrics = page.evaluate(_FLUID_TABLE_METRICS_JS)
            self.assertFalse(metrics["hidden"], metrics)
            self.assertIn("源池 / 模型", metrics["headers"], metrics)
            self.assertIn("gemini-web-pool · carbon", metrics["modelCells"], metrics)
            self.assertEqual(metrics["tableLayout"], "fixed", metrics)
            self.assertLessEqual(
                metrics["wrapScrollWidth"], metrics["wrapClientWidth"] + 1, metrics)
            self.assertLessEqual(
                metrics["docScrollWidth"], metrics["innerWidth"], metrics)
            self.assertLessEqual(metrics["tableRight"], metrics["wrapRight"] + 1, metrics)
            self.assertLessEqual(metrics["inspectorRight"], metrics["innerWidth"] + 0.5, metrics)
            self.assertAlmostEqual(metrics["inspectorWidth"], 340.0, delta=2.0, msg=metrics)
            self.assertIn("gemini-web-pool · carbon", metrics["inspectorText"])
            self.assertIn("任务详情", metrics["inspectorText"])

    def test_trace_inspector_plan_jump_real_shapes_and_abort(self) -> None:
        now = int(time.time())
        _real_plan_ledger(
            self.root, "req-e2e-app", plan_id="plan-e2e-approved",
            sha=_PLAN_SHA_APPROVED, state="approved", now_ts=now)
        _real_plan_ledger(
            self.root, "req-e2e-unsealed", plan_id="plan-e2e-unsealed",
            sha=_PLAN_SHA_BLIND, state="r1_blind_ready", now_ts=now)
        _real_plan_ledger(
            self.root, "req-e2e-conf-a", plan_id="plan-e2e-conflict",
            sha="c" * 64, state="approved", now_ts=now)
        _real_plan_ledger(
            self.root, "req-e2e-conf-b", plan_id="plan-e2e-conflict",
            sha="d" * 64, state="approved", now_ts=now + 1)
        bindings = {"slice_id": "slice-jump", "wp_id": "wp-jump"}
        _record(
            self.root, "jump-approved", now_ts=now - 100, role="EXEC-E2",
            duration_ms=1000, plan_id="plan-e2e-approved", **bindings)
        _record(
            self.root, "jump-unsealed", now_ts=now - 90, role="REVIEW-1",
            duration_ms=1000, plan_id="plan-e2e-unsealed", **bindings)
        _record(
            self.root, "jump-conflict", now_ts=now - 80, role="EXEC-E2",
            duration_ms=1000, plan_id="plan-e2e-conflict", **bindings)
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        plan_requests = []
        page.on("request", lambda request: plan_requests.append(request)
                if urlsplit(request.url).path.startswith("/api/v1/plan-reviews/") else None)
        page.goto(f"{self.base_url}/legacy?project={_PROJECT_ID}", wait_until="domcontentloaded")
        page.wait_for_function(_SYNCED_JS, timeout=20000)
        self._wait_trace_ready(page, 3)
        self._select_span_row(page, "dispatch:jump-approved:1")
        page.click("#trace-jump-plan-review")
        self._wait_plan_ready(page, "approved")
        approved_requests = self._plan_detail_requests(plan_requests, "plan-e2e-approved")
        self.assertGreaterEqual(len(approved_requests), 2, approved_requests)
        first_query = self._parsed_query(approved_requests[0].url)
        self.assertNotIn("plan_sha256", first_query)
        self.assertEqual(
            self._parsed_query(approved_requests[-1].url).get("plan_sha256"),
            [_PLAN_SHA_APPROVED])
        self._open_trace(page)
        self._wait_trace_ready(page, 3)
        self._select_span_row(page, "dispatch:jump-unsealed:1")
        page.click("#trace-jump-plan-review")
        self._wait_plan_ready(page, "r1_blind")
        unsealed_requests = self._plan_detail_requests(plan_requests, "plan-e2e-unsealed")
        self.assertGreaterEqual(len(unsealed_requests), 2, unsealed_requests)
        self.assertNotIn("plan_sha256", self._parsed_query(unsealed_requests[0].url))
        self.assertEqual(
            self._parsed_query(unsealed_requests[-1].url).get("plan_sha256"),
            [_PLAN_SHA_BLIND])
        self._open_trace(page)
        self._wait_trace_ready(page, 3)
        self._select_span_row(page, "dispatch:jump-conflict:1")
        page.click("#trace-jump-plan-review")
        page.wait_for_function(
            "(() => { const n = document.getElementById('trace-jump-notice');"
            " return n && !n.hidden && n.textContent.indexOf('冲突') >= 0; })()",
            timeout=10000)
        conflict_requests = self._plan_detail_requests(plan_requests, "plan-e2e-conflict")
        self.assertEqual(len(conflict_requests), 1, conflict_requests)
        self.assertNotIn("plan_sha256", self._parsed_query(conflict_requests[0].url))
        visibility = page.evaluate("""() => ({
          traceHidden: document.querySelector('[data-flow-panel="trace"]').classList.contains('hidden'),
          planHidden: document.querySelector('[data-flow-panel="plan-review"]').classList.contains('hidden'),
        })""")
        self.assertFalse(visibility["traceHidden"], visibility)
        self.assertTrue(visibility["planHidden"], visibility)
        self.server.coop_state["snapshot_options"]["plan_review_max_total_dirs"] = 2
        page.evaluate("window.__coopTraceUI.reload('project-a')")
        self._wait_trace_ready(page, 3)
        approved_before = len(approved_requests)
        self._select_span_row(page, "dispatch:jump-approved:1")
        page.click("#trace-jump-plan-review")
        page.wait_for_function(
            "(() => { const n = document.getElementById('trace-jump-notice');"
            " return n && !n.hidden && n.textContent.indexOf('扫描不完整') >= 0; })()",
            timeout=10000)
        approved_after = self._plan_detail_requests(plan_requests, "plan-e2e-approved")
        self.assertEqual(len(approved_after), approved_before + 1, approved_after)
        self.assertNotIn("plan_sha256", self._parsed_query(approved_after[-1].url))

    def test_viewer_trace_session_redacts_plan_metadata_and_hides_jump(self) -> None:
        now = int(time.time())
        _real_plan_ledger(
            self.root, "req-e2e-viewer", plan_id="plan-e2e-viewer",
            sha="8" * 64, state="approved", now_ts=now)
        _record(
            self.root, "viewer-exec", now_ts=now - 10, role="EXEC-E2",
            duration_ms=1000, model="m-viewer", plan_id="plan-e2e-viewer",
            slice_id="slice-v", wp_id="wp-v")
        _record(
            self.root, "viewer-review", now_ts=now - 5, role="REVIEW-1",
            duration_ms=1000, model="m-viewer", audit_verdict="PASS")
        viewer_token = self._pair_device("viewer")
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        timeline_requests, timeline_responses = [], []
        page.on("request", lambda request: timeline_requests.append(request)
                if urlsplit(request.url).path == "/api/v1/trace/timeline" else None)
        page.on("response", lambda response: timeline_responses.append(response)
                if urlsplit(response.url).path == "/api/v1/trace/timeline"
                and response.status == 200 else None)
        page.goto(f"{self.base_url}/legacy?project={_PROJECT_ID}", wait_until="domcontentloaded")
        page.wait_for_function(_SYNCED_JS, timeout=20000)
        self._wait_trace_ready(page, 2)
        context.clear_cookies()
        context.add_cookies([{
            "name": "synodx_device_token", "value": viewer_token, "url": self.base_url}])
        page.evaluate("""(token) => {
          document.querySelectorAll('meta[name="coop-session-token"]').forEach(node => node.remove());
          window.coop_session_token = '';
          try { localStorage.removeItem('coop_session_token'); sessionStorage.removeItem('coop_session_token'); } catch (e) {}
          try { localStorage.setItem('synodx_device_token', token); } catch (e) {}
        }""", viewer_token)
        timeline_requests.clear()
        timeline_responses.clear()
        page.evaluate("window.__coopTraceUI.reload('project-a')")
        page.wait_for_function(
            "document.getElementById('trace-status-text').textContent.trim().endsWith('spans') &&"
            " document.getElementById('trace-completion-stats').getAttribute('data-stats-state') === 'ready'",
            timeout=20000)
        viewer_request = self._last_request(timeline_requests, "/api/v1/trace/timeline")
        self.assertIsNotNone(viewer_request)
        self.assertEqual(
            viewer_request.headers.get("authorization"), "Bearer " + viewer_token)
        self.assertNotIn("x-synodx-session-token", viewer_request.headers)
        payload = timeline_responses[-1].json()
        self.assertTrue(payload["spans"])
        for span in payload["spans"]:
            for key in ("plan_id", "plan_anchor_digest", "slice_id", "wp_id",
                        "display_title", "task_summary", "role_label", "audit_verdict"):
                self.assertNotIn(key, span)
        self._select_span_row(page, "dispatch:viewer-exec:1")
        self.assertEqual(page.locator("#trace-task-context").count(), 1)
        inspector = page.locator("#trace-span-inspector").inner_text()
        self.assertIn("任务详情", inspector)
        self.assertNotIn("plan-e2e-viewer", inspector)
        self.assertEqual(page.locator("#trace-jump-plan-review").count(), 0)
        _record(
            self.root, "viewer-live", now_ts=int(time.time()) + 5, role="EXEC-E2",
            duration_ms=1000, model="m-viewer")
        page.wait_for_selector(
            '#trace-span-table .trace-span-row[data-span-id="dispatch:viewer-live:1"]',
            timeout=10000)
        self.assertTrue(page.locator(
            '#trace-span-table .trace-span-row.is-selected[data-span-id="dispatch:viewer-exec:1"]'
        ).count() == 1)
        self.assertEqual(page.locator("#trace-jump-plan-review").count(), 0)

    def test_trace_viewer_no_jump_button_and_redacted_plan(self) -> None:
        """TSR-S3-R1-007: viewer plan_review 行不得在 Inspector 泄露原计划 ID。"""
        now = int(time.time())
        raw_plan_id = "plan-viewer-redact"
        _real_plan_ledger(
            self.root, "req-e2e-viewer-redact", plan_id=raw_plan_id,
            sha="9" * 64, state="approved", now_ts=now)
        _record(
            self.root, "viewer-redact-exec", now_ts=now - 10, role="EXEC-E2",
            duration_ms=1000, model="m-viewer", plan_id=raw_plan_id,
            slice_id="slice-vr", wp_id="wp-vr")
        viewer_token = self._pair_device("viewer")
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        timeline_responses = []
        page.on("response", lambda response: timeline_responses.append(response)
                if urlsplit(response.url).path == "/api/v1/trace/timeline"
                and response.status == 200 else None)
        page.goto(f"{self.base_url}/legacy?project={_PROJECT_ID}", wait_until="domcontentloaded")
        page.wait_for_function(_SYNCED_JS, timeout=20000)
        self._wait_trace_ready(page, 2)
        context.clear_cookies()
        context.add_cookies([{
            "name": "synodx_device_token", "value": viewer_token, "url": self.base_url}])
        page.evaluate("""(token) => {
          document.querySelectorAll('meta[name="coop-session-token"]').forEach(node => node.remove());
          window.coop_session_token = '';
          try { localStorage.removeItem('coop_session_token'); sessionStorage.removeItem('coop_session_token'); } catch (e) {}
          try { localStorage.setItem('synodx_device_token', token); } catch (e) {}
        }""", viewer_token)
        timeline_responses.clear()
        page.evaluate("window.__coopTraceUI.reload('project-a')")
        page.wait_for_function(
            "document.getElementById('trace-status-text').textContent.trim().endsWith('spans') &&"
            " document.getElementById('trace-completion-stats').getAttribute('data-stats-state') === 'ready'",
            timeout=20000)
        payload = timeline_responses[-1].json()
        plan_spans = [
            span for span in payload["spans"]
            if span.get("source_kind") == "plan_review"]
        self.assertTrue(plan_spans, payload["spans"])
        for span in plan_spans:
            self.assertRegex(span["span_id"], r"^plan-v:[0-9a-f]{12}$")
            self.assertRegex(
                span["source_record_id"], r"^plan-rec-v:[0-9a-f]{12}$")
            self._select_span_row(page, span["span_id"])
            inspector = page.locator("#trace-span-inspector").inner_text()
            self.assertNotIn(raw_plan_id, inspector)
            self.assertEqual(page.locator("#trace-jump-plan-review").count(), 0)

    def test_plan_review_panel_blind_isolation_and_viewer_redaction(self) -> None:
        now = int(time.time())
        approved_claim = "APPROVED_R1_CLAIM_T3"
        blind_claim = "BLIND_SECRET_CLAIM_T3"
        blind_finding = "BLIND_SECRET_FINDING_T3"
        receipt_note = "RECEIPT_SECRET_NOTE_T3"
        _real_plan_ledger(
            self.root, "req-t3b-plans", plan_id=_PLAN_ID_APPROVED,
            sha=_PLAN_SHA_APPROVED, state="approved", now_ts=now,
            frozen_at=now - 200, submitted_at=now - 50,
            approved_claim=approved_claim)
        _real_plan_ledger(
            self.root, "req-t3b-plans", plan_id=_PLAN_ID_BLIND,
            sha=_PLAN_SHA_BLIND, state="r1_blind", now_ts=now - 100,
            frozen_at=now - 400, submitted_at=now - 120,
            secret_claim=blind_claim, secret_finding_id=blind_finding)
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = self._open_page(context)
        self._open_plan_review(page)
        self._wait_plan_ready(page, "approved")
        options = page.locator("#plan-review-select option")
        self.assertEqual(options.count(), 2)
        option_text = " ".join(options.all_text_contents())
        option_values = " ".join(options.evaluate_all("items => items.map(item => item.value)"))
        self.assertIn(_PLAN_ID_APPROVED, option_text)
        self.assertIn(_PLAN_ID_BLIND, option_text)
        self.assertIn(_PLAN_ID_APPROVED, option_values)
        page.wait_for_function(
            "document.getElementById('plan-review-r1-list').innerText.indexOf("
            + json.dumps(approved_claim) + ") >= 0", timeout=10000)
        badge = page.locator("#plan-review-receipt .plan-review-badge")
        self.assertEqual(badge.text_content(), "approved")
        self.assertEqual(badge.get_attribute("title"), "plan-approval-receipt/1")
        r1_text = page.locator("#plan-review-r1-list").inner_text()
        self.assertIn("R1-APPROVED-T3", r1_text)
        self.assertIn(approved_claim, r1_text)
        for seat in ("REVIEW-1", "REVIEW-2", "SUP-1"):
            self.assertIn(seat, r1_text)
        self.assertIn("PASS", r1_text)
        self.assertIn(
            "approved", page.locator("#plan-review-r2-list").inner_text())
        self.assertEqual(
            page.locator("#plan-review-blind-banner").get_attribute("data-blind-isolated"),
            "false")
        blind_value = page.evaluate("""() => {
          const option = Array.from(
            document.querySelectorAll('#plan-review-select option')
          ).find((item) => item.textContent.indexOf('plan-t3b-blind') >= 0);
          return option ? option.value : '';
        }""")
        self.assertTrue(blind_value)
        page.select_option("#plan-review-select", blind_value)
        self._wait_plan_ready(page, "r1_blind")
        page.wait_for_function(
            "document.getElementById('plan-review-r1-list').innerText.indexOf('Blind R1') >= 0",
            timeout=10000)
        banner = page.locator("#plan-review-blind-banner")
        self.assertEqual(banner.get_attribute("data-blind-isolated"), "true")
        panel_text = page.locator("#plan-review-panel").inner_text()
        self.assertNotIn(blind_claim, panel_text)
        self.assertNotIn(blind_finding, panel_text)
        self.assertNotIn(approved_claim, panel_text)
        viewer_token = self._pair_device("viewer")
        sentinels = (blind_claim, blind_finding, approved_claim, receipt_note)
        for path in (
                f"/api/v1/plan-reviews?project={_PROJECT_ID}&limit=32",
                f"/api/v1/trace/timeline?project={_PROJECT_ID}&order=latest"):
            status, raw = self._http_raw(path, token=viewer_token, bearer=True)
            self.assertEqual(status, 200, (path, raw))
            for sentinel in sentinels:
                self.assertNotIn(sentinel, raw, (path, sentinel))

    def test_sparse_watched_exec_filter_and_export_consistency(self) -> None:
        now = int(time.time())
        for index in range(55):
            _record(
                self.root, f"cli-paged-{index:02d}", now_ts=now - 50 + index,
                duration_ms=1000, model="model-cli-paged", pool="pool-cli-paged")
        for index, offset in enumerate((500, 400), start=1):
            _record(
                self.root, f"watch-paged-{index}", now_ts=now - offset,
                role="WATCHED-EXEC", source_kind="watched_exec",
                pool="local-exec", model="watched-exec",
                turn_id=f"watch-paged-task-{index}", duration_ms=50)
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        timeline_requests, timeline_responses = [], []
        page.on("request", lambda request: timeline_requests.append(request)
                if urlsplit(request.url).path == "/api/v1/trace/timeline" else None)
        page.on("response", lambda response: timeline_responses.append(response)
                if urlsplit(response.url).path == "/api/v1/trace/timeline"
                and response.status == 200 else None)
        page.goto(f"{self.base_url}/legacy?project={_PROJECT_ID}", wait_until="domcontentloaded")
        page.wait_for_function(_SYNCED_JS, timeout=20000)
        self._wait_trace_ready(page, 1)
        sources = page.evaluate(
            "Array.from(document.querySelectorAll("
            "'#trace-timeline-panel input.trace-source-filter')).map("
            "node => node.getAttribute('data-source'))")
        self.assertIn("watched_exec", sources)
        for source in sources:
            if source == "watched_exec":
                continue
            checkbox = page.locator(
                f'#trace-timeline-panel input.trace-source-filter[data-source="{source}"]')
            if checkbox.is_checked():
                checkbox.uncheck()
        page.wait_for_function("""() => {
          const bars = Array.from(document.querySelectorAll('.trace-bar .trace-bar-label'));
          return bars.length === 2 && bars.every(bar => bar.textContent.trim() === 'Watched Exec');
        }""", timeout=20000)
        self.assertTrue(self._wait_predicate(page, lambda: (
            (request := self._last_request(timeline_requests, "/api/v1/trace/timeline"))
            is not None
            and self._parsed_query(request.url).get("sources") == ["watched_exec"]
            and self._parsed_query(request.url).get("order") == ["latest"]
            and "cursor" not in self._parsed_query(request.url)
            and self._parsed_query(request.url).get("limit") == ["50"]
        )))
        page.wait_for_function(
            "document.getElementById('trace-status-text').textContent.trim() === '2 spans'",
            timeout=10000)
        payload = timeline_responses[-1].json()
        self.assertEqual({span["source_kind"] for span in payload["spans"]},
                         {"watched_exec"})
        self.assertEqual({span["source_record_id"] for span in payload["spans"]},
                         {"watch-paged-1", "watch-paged-2"})
        page.select_option("#trace-order-select", "asc")
        self.assertTrue(self._wait_predicate(page, lambda: (
            (request := self._last_request(timeline_requests, "/api/v1/trace/timeline"))
            is not None
            and self._parsed_query(request.url).get("sources") == ["watched_exec"]
            and self._parsed_query(request.url).get("order") == ["asc"]
            and "cursor" not in self._parsed_query(request.url)
        )))
        with page.expect_response(
                lambda response: urlsplit(response.url).path == "/api/v1/trace/export",
                timeout=20000) as response_info:
            page.click("#trace-export-btn")
        export_response = response_info.value
        self.assertEqual(export_response.status, 200)
        export_query = self._parsed_query(export_response.url)
        self.assertEqual(export_query.get("sources"), ["watched_exec"])
        self.assertEqual(export_query.get("order"), ["asc"])
        self.assertEqual(export_query.get("project"), [_PROJECT_ID])
        exported = export_response.json()
        span_events = [
            event for event in exported.get("traceEvents", [])
            if event.get("ph") in ("X", "i")
            and event.get("args", {}).get("source_kind") == "watched_exec"
        ]
        self.assertEqual(len(span_events), 2)
        self.assertEqual(
            {event["args"].get("source_record_id") for event in span_events},
            {"watch-paged-1", "watch-paged-2"})
        self.assertFalse(any(
            event.get("args", {}).get("source_kind") == "cli_dispatch"
            for event in exported.get("traceEvents", [])))

    def test_live_telemetry_delta_updates_trace_and_completion_stats(self) -> None:
        now = int(time.time())
        _record(
            self.root, "initial-live-1", now_ts=now - 100, duration_ms=1000,
            model="initial-model-t3")
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        timeline_requests = []
        page.on("request", lambda request: timeline_requests.append(request)
                if urlsplit(request.url).path == "/api/v1/trace/timeline" else None)
        page.goto(f"{self.base_url}/legacy?project={_PROJECT_ID}", wait_until="domcontentloaded")
        page.wait_for_function(_SYNCED_JS, timeout=20000)
        self._wait_trace_ready(page, 1)
        initial_stats = self._stat_value(page, "completed_tasks")
        self.assertEqual(initial_stats, "1")
        initial_snapshot = self._trace_snapshot(page)
        self.assertTrue(any("initial-model-t3" in bar["label"]
                            for bar in initial_snapshot["bars"]))
        self.assertFalse(any("live-model-t3" in bar["label"]
                             for bar in initial_snapshot["bars"]))
        initial_request_count = len(timeline_requests)
        _record(
            self.root, "live-exec-t3", now_ts=int(time.time()) + 5,
            duration_ms=2000, model="live-model-t3", pool="live-pool-t3",
            slice_id="slice-live", wp_id="wp-live")
        page.wait_for_function("""() => {
          const chip = document.querySelector('#trace-completion-stats '
            + '[data-stat="completed_tasks"] .trace-stats-value');
          const bars = Array.from(document.querySelectorAll('.trace-bar-label'))
            .map(node => node.textContent || '');
          return chip && chip.textContent.trim() === '2' &&
            bars.some(text => text.indexOf('live-model-t3') >= 0);
        }""", timeout=10000)
        self.assertEqual(self._stat_value(page, "completed_tasks"), "2")
        self.assertTrue(any("live-model-t3" in bar["label"]
                            for bar in self._trace_snapshot(page)["bars"]))
        self.assertGreater(len(timeline_requests), initial_request_count)

    def test_live_plan_approval_and_receipt_update_plan_review_page(self) -> None:
        now = int(time.time())
        ledger = _real_plan_ledger(
            self.root, "req-t3b-live", plan_id=_PLAN_ID_LIVE,
            sha=_PLAN_SHA_LIVE, state="r1_blind_ready", now_ts=now,
            frozen_at=now - 300, submitted_at=now - 100)
        runtime = resolve_project_runtime_dir(self.root)
        _copy_real_ledger(ledger, runtime)
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = self._open_page(context)
        self._open_plan_review(page)
        self._wait_plan_ready(page, "r1_blind")
        badge = page.locator("#plan-review-receipt .plan-review-badge")
        self.assertNotEqual(badge.text_content(), "approved")
        seal_r1_and_start_r2(ledger, plan_id=_PLAN_ID_LIVE, now_ts=now + 1)
        finalize_plan_review(
            ledger, plan_id=_PLAN_ID_LIVE,
            receipt_path=ledger.parent / "plan-approval-receipt.json",
            now_ts=now + 2)
        _copy_real_ledger(ledger, runtime)
        page.wait_for_function("""() => {
          const state = (document.getElementById('plan-review-state')?.textContent || '').trim();
          const badge = document.querySelector('#plan-review-receipt .plan-review-badge');
          const text = (badge?.textContent || '').trim();
          const title = (badge?.getAttribute('title') || '').trim();
          return state === 'approved' && text === 'approved' &&
            title === 'plan-approval-receipt/1';
        }""", timeout=10000)
        self.assertEqual(
            page.locator("#plan-review-receipt .plan-review-badge").get_attribute("title"),
            "plan-approval-receipt/1")
        self.assertEqual(
            page.locator("#plan-review-receipt .plan-review-badge").text_content(),
            "approved")
        self.assertIn(
            "approved", page.locator("#plan-review-r2-list").inner_text())

    def test_dense_short_spans_no_pixel_overlap_and_flow_center_alignment(self) -> None:
        now = int(time.time())
        bindings = {"slice_id": "slice-dense", "wp_id": "wp-dense"}
        _record(self.root, "far-exec-1", now_ts=now - 130, role="EXEC-E2",
                model="model-dense", duration_ms=1000, **bindings)
        _record(self.root, "short-exec-1", now_ts=now - 20, role="EXEC-E2",
                model="model-dense", duration_ms=8, **bindings)
        _record(self.root, "short-exec-2", now_ts=now - 19, role="EXEC-E2",
                model="model-dense", duration_ms=8, **bindings)
        _record(self.root, "short-review-1", now_ts=now - 18, role="REVIEW-1",
                model="model-dense", duration_ms=1000, **bindings)
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = self._open_page(context)
        self._wait_trace_ready(page, 4)
        layout = page.evaluate("""() => {
          const bars = (sid) => document.querySelector(
            '#trace-tracks-canvas .trace-bar[data-span-id="' + sid + '"]');
          const a = bars('dispatch:short-exec-1:1');
          const b = bars('dispatch:short-exec-2:1');
          if (!a || !b) return {missing: true};
          const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
          const laneA = a.closest('.trace-track-lane'), laneB = b.closest('.trace-track-lane');
          return {
            sameLane: Boolean(laneA && laneA === laneB),
            horizontalClose: Math.abs(ra.left - rb.left) < Math.min(ra.width, rb.width),
            verticalSeparated: ra.bottom <= rb.top || rb.bottom <= ra.top,
            overlapArea: !(ra.right <= rb.left || rb.right <= ra.left ||
                           ra.bottom <= rb.top || rb.bottom <= ra.top),
            topDelta: Math.abs(ra.top - rb.top),
            widthA: ra.width, widthB: rb.width,
            leftDelta: Math.abs(ra.left - rb.left),
          };
        }""")
        self.assertFalse(layout.get("missing"), layout)
        self.assertTrue(layout["sameLane"], layout)
        self.assertTrue(layout["horizontalClose"], layout)
        self.assertFalse(layout["overlapArea"], layout)
        self.assertTrue(layout["verticalSeparated"], layout)
        self.assertGreaterEqual(layout["widthA"], 12.0)
        self.assertGreater(layout["topDelta"], 0.0)
        page.click('#trace-tracks-canvas .trace-bar[data-span-id="dispatch:short-exec-1:1"]')
        page.wait_for_function(
            "document.querySelectorAll('#trace-tracks-canvas .trace-flow-svg .trace-flow-path').length >= 1",
            timeout=10000)
        alignment = page.evaluate(r"""() => {
          const svg = document.querySelector('#trace-tracks-canvas .trace-flow-svg');
          const path = svg.querySelector('.trace-flow-path');
          const d = path.getAttribute('d') || '';
          const m = d.match(/^M\s+([\d.]+)\s+([\d.]+)/);
          const bar = document.querySelector(
            '#trace-tracks-canvas .trace-bar[data-span-id="dispatch:short-exec-1:1"]');
          if (!m || !bar) return {missing: true, d};
          const sr = svg.getBoundingClientRect(), br = bar.getBoundingClientRect();
          const vb = svg.viewBox.baseVal;
          const startX = sr.left + (Number(m[1]) / vb.width) * sr.width;
          const startY = sr.top + (Number(m[2]) / vb.height) * sr.height;
          return {
            dx: Math.abs(startX - (br.left + br.width / 2)),
            dy: Math.abs(startY - (br.top + br.height / 2)),
            d,
          };
        }""")
        self.assertFalse(alignment.get("missing"), alignment)
        self.assertLessEqual(alignment["dx"], 1.5, alignment)
        self.assertLessEqual(alignment["dy"], 1.5, alignment)

    def test_dense_short_spans_reflow_without_overlap_after_viewport_narrowing(self) -> None:
        now = int(time.time())
        bindings = {"slice_id": "slice-dense-resize", "wp_id": "wp-dense-resize"}
        _record(self.root, "far-exec-r", now_ts=now - 118, role="EXEC-E2",
                model="model-dense-r", duration_ms=1000, **bindings)
        _record(self.root, "short-exec-r1", now_ts=now - 20, role="EXEC-E2",
                model="model-dense-r", duration_ms=8, **bindings)
        _record(self.root, "short-exec-r2", now_ts=now - 18, role="EXEC-E2",
                model="model-dense-r", duration_ms=8, **bindings)
        _record(self.root, "short-review-r1", now_ts=now - 19, role="REVIEW-1",
                model="model-dense-r", duration_ms=1000, **bindings)
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = self._open_page(context)
        self._wait_trace_ready(page, 4)
        before = self._dense_span_layout(page)
        self.assertFalse(before.get("missing"), before)
        self.assertTrue(before["sameLane"], before)
        self.assertTrue(before["horizontalClose"], before)
        self.assertFalse(before["overlapArea"], before)
        self.assertGreaterEqual(before["widthA"], 12.0)
        span_id = "dispatch:short-exec-r1:1"
        page.click(f'#trace-tracks-canvas .trace-bar[data-span-id="{span_id}"]')
        page.wait_for_function(
            "document.querySelectorAll('#trace-tracks-canvas .trace-flow-svg .trace-flow-path').length >= 1",
            timeout=10000)
        align_before = self._short_span_flow_alignment(page, span_id)
        self.assertFalse(align_before.get("missing"), align_before)
        self.assertTrue(align_before.get("svgVisible"), align_before)
        self.assertLessEqual(align_before["dx"], 1.5, align_before)
        self.assertLessEqual(align_before["dy"], 1.5, align_before)
        page.evaluate("""(sid) => {
          window.__preResizeShortBar = document.querySelector(
            '#trace-tracks-canvas .trace-bar[data-span-id="' + sid + '"]');
        }""", span_id)
        page.set_viewport_size({"width": 600, "height": 900})
        page.wait_for_function("""(sid) => {
          const bar = document.querySelector(
            '#trace-tracks-canvas .trace-bar[data-span-id="' + sid + '"]');
          return Boolean(bar && window.__preResizeShortBar && bar !== window.__preResizeShortBar);
        }""", arg=span_id, timeout=10000)
        after = self._dense_span_layout(page)
        self.assertFalse(after.get("missing"), after)
        self.assertTrue(after["sameLane"], after)
        self.assertTrue(after["horizontalClose"], after)
        self.assertFalse(after["overlapArea"], after)
        self.assertGreater(after["topDelta"], 0.0, after)
        self.assertGreaterEqual(after["widthA"], 12.0, after)
        self.assertLess(after["laneWidth"], before["laneWidth"] - 20, after)
        align_after = self._short_span_flow_alignment(page, span_id)
        self.assertFalse(align_after.get("missing"), align_after)
        self.assertLessEqual(align_after["dx"], 1.5, align_after)
        self.assertLessEqual(align_after["dy"], 1.5, align_after)

    def test_slice_f2_shell_tabs_simple_mode_contract_and_zero_page_errors(self) -> None:
        context = self._new_context(viewport={"width": 1440, "height": 900})
        self._stub_tasks_if_missing(context)
        page = context.new_page()
        console_errors, page_errors = [], []
        page.on("console", lambda message: console_errors.append(message.text)
                if message.type == "error" else None)
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.goto(f"{self.base_url}/legacy?project={_PROJECT_ID}", wait_until="domcontentloaded")
        page.wait_for_function(_SYNCED_JS, timeout=20000)
        metrics = page.evaluate("""() => {
          const header = document.querySelector('header.topbar');
          const tabs = Array.from(document.querySelectorAll('nav [data-tab]'))
            .map(button => button.dataset.tab);
          const overflow = document.documentElement.scrollWidth - window.innerWidth;
          return {
            height: header.getBoundingClientRect().height,
            minHeight: getComputedStyle(header).minHeight,
            overflow,
            tabs,
          };
        }""")
        self.assertEqual(metrics["minHeight"], "52px")
        self.assertGreaterEqual(metrics["height"], 52.0)
        self.assertLessEqual(metrics["height"], 60.0)
        self.assertLessEqual(metrics["overflow"], 0)
        self.assertEqual(
            metrics["tabs"],
            ["view-swimlane", "view-simple", "view-mobile", "view-config"])
        page.click('.flow-subtab[data-flow-view="plan-review"]')
        page.wait_for_selector('[data-flow-panel="plan-review"]:not(.hidden)', timeout=20000)
        page.click('.flow-subtab[data-flow-view="trace"]')
        page.wait_for_selector('[data-flow-panel="trace"]:not(.hidden)', timeout=20000)
        self._wait_trace_ready(page, 0)
        with page.expect_response(
                lambda response: urlsplit(response.url).path == "/api/v1/config/apply"
                and response.request.method == "POST", timeout=20000) as applied:
            page.click("#ui-mode-toggle")
        self.assertEqual(applied.value.status, 200)
        page.wait_for_function("document.body.classList.contains('ui-simple')",
                               timeout=20000)
        contract = page.evaluate("""() => {
          const expert = Array.from(document.querySelectorAll('[data-expert-only="1"]'));
          const panels = expert.map(node => node.getAttribute('data-panel-id'));
          const displays = expert.map(node => getComputedStyle(node).display);
          const tabs = Array.from(document.querySelectorAll('nav [data-tab]'))
            .map(button => button.dataset.tab);
          return {
            expertCount: expert.length,
            distinctPanels: Array.from(new Set(panels)).sort(),
            displays,
            tabs,
          };
        }""")
        self.assertEqual(contract["expertCount"], 7)
        self.assertEqual(contract["distinctPanels"], sorted([
            "raw_digest_badge", "doc_audit_button", "archify_viewer",
            "kpi_watchdog", "kpi_cross_lane", "config_center_matrix",
        ]))
        self.assertTrue(all(display == "none" for display in contract["displays"]))
        self.assertEqual(contract["tabs"], metrics["tabs"])
        self.assertEqual(page_errors, [])
        self.assertEqual(console_errors, [])

    def test_trace_session_status_truth_single_source_across_real_page(self) -> None:
        now = int(time.time()) - 60
        sessions = {
            "s-active": {"status": "active", "registered_at": now + 1},
            "s-paused": {"status": "paused", "registered_at": now + 2},
            "s-failed": {"status": "failed", "registered_at": now + 3},
            "s-completed": {"status": "completed", "registered_at": now + 4},
            "s-unknown": {"registered_at": now + 5},
            "s-untimed-paused": {"status": "paused"},
            "s-untimed-unknown": {},
        }
        ledger = {
            "schema": SESSION_LEDGER_SCHEMA,
            "sessions": {
                sid: {
                    "session_id": sid, "project_id": _PROJECT_ID,
                    "pool": "pool-ss2", "model": "model-ss2",
                    "permission_set": "readonly", "revision": "rev-1", **extra,
                }
                for sid, extra in sessions.items()
            },
            "links": [], "messages": [], "intents": [], "policy": None,
        }
        save_session_ledger(self.root / ".synodx" / "session-ledger.json", ledger)
        status, raw = self._http_raw("/api/v1/trace/timeline?sources=session_ledger")
        self.assertEqual(status, 200, raw)
        timeline = json.loads(raw)
        by_session = {
            span["source_record_id"]: span["status"]
            for span in timeline["spans"] if span["source_kind"] == "session_ledger"
        }
        expected_http = {
            "s-active": "running", "s-paused": "paused", "s-failed": "failed",
            "s-completed": "ok", "s-unknown": "unknown",
        }
        self.assertEqual({sid: by_session.get(sid) for sid in expected_http}, expected_http)
        expected_ui = {
            "s-active": ("运行中", "is-info", "running"),
            "s-paused": ("已暂停", "is-warn", "warn"),
            "s-failed": ("执行失败", "is-err", "error"),
            "s-completed": ("执行完成", "is-ok", "ok"),
            "s-unknown": ("未知", "is-unknown", "unknown"),
        }
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = self._open_page(context)
        self._wait_trace_ready(page, 5)
        page.wait_for_selector("#trace-span-table .trace-span-row", timeout=10000)
        table = page.evaluate("""() => {
          const rows = {};
          document.querySelectorAll('#trace-span-table .trace-span-row').forEach(row => {
            const badge = row.querySelector('td:nth-child(3) .trace-badge');
            rows[row.getAttribute('data-span-id')] = {
              className: badge ? badge.className : '',
              text: badge ? (badge.textContent || '').trim() : '',
            };
          });
          return rows;
        }""")
        bars = page.evaluate("""() => {
          const out = {};
          document.querySelectorAll('#trace-tracks-canvas .trace-bar').forEach(bar => {
            out[bar.getAttribute('data-span-id')] = bar.getAttribute('data-status');
          });
          return out;
        }""")
        chips = page.evaluate("""() => {
          const out = {};
          document.querySelectorAll('#trace-untimed-strip .trace-untimed-chip').forEach(chip => {
            out[chip.getAttribute('data-span-id')] = chip.getAttribute('data-status');
          });
          return out;
        }""")
        for sid, (text, cls, data_status) in expected_ui.items():
            span_id = "session:" + sid
            row = table.get(span_id) or {}
            self.assertIn(cls, (row.get("className") or "").split(), sid)
            self.assertEqual(row.get("text"), text, sid)
            self.assertEqual(bars.get(span_id), data_status, sid)
        self.assertEqual(chips.get("session:s-untimed-paused"), "warn")
        self.assertEqual(chips.get("session:s-untimed-unknown"), "unknown")
        for sid in expected_ui:
            span_id = "session:" + sid
            self._select_span_row(page, span_id)
            recorded = page.evaluate("""() => {
              const textOf = node => node ? (node.textContent || '').trim() : '';
              const pick = root => {
                const badge = root ? root.querySelector('.trace-badge') : null;
                return badge ? {className: badge.className, text: textOf(badge)} : {};
              };
              return {
                context: pick(document.getElementById('trace-task-context')),
                header: pick(document.querySelector('#trace-span-inspector .trace-inspector-header')),
                contextText: document.getElementById('trace-task-context').innerText,
              };
            }""")
            text, cls, _ = expected_ui[sid]
            for site in ("context", "header"):
                self.assertIn(cls, recorded[site]["className"].split(), (sid, site))
                self.assertEqual(recorded[site]["text"], text, (sid, site))
            self.assertIn("任务详情", recorded["contextText"])

    def _seed_local_catalog_and_four_state_telemetry(self) -> None:
        runtime_dir = resolve_project_runtime_dir(self.root)
        runtime_dir.mkdir(parents=True, exist_ok=True)
        (runtime_dir / "pricing-catalog.json").write_text(json.dumps({
            "schema": "pricing-catalog/1",
            "catalog_version": "e2e-cat-v1",
            "currency": "USD",
            "entries": {
                "pool-e2e-p:model-e2e-p": {
                    "input_per_1m_usd": 10.0,
                    "output_per_1m_usd": 20.0,
                },
            },
        }), encoding="utf-8")
        now = int(time.time())
        rows = [
            {"ts": now - 4, "dispatch_id": "e2e-fs-1", "project_id": _PROJECT_ID,
             "role": "EXEC-E2", "pool": "pool-e2e-p", "model": "model-e2e-p", "ok": True,
             "duration_ms": 20, "credit_multiplier": 2.5,
             "token_usage": {"usage_source": "runtime_reported", "input_tokens": 10000,
                             "output_tokens": 5000, "total_tokens": 15000}},
            {"ts": now - 3, "dispatch_id": "e2e-fs-2", "project_id": _PROJECT_ID,
             "role": "EXEC-E2", "pool": "pool-e2e-f", "model": "model-e2e-f", "ok": True,
             "duration_ms": 20, "credit_multiplier": 0.0,
             "cost_estimate": {"schema": "cost-estimate/1", "usage_source": "runtime_reported",
                               "cost_source": "free_tier_policy", "cost_usd": 0.0},
             "token_usage": {"usage_source": "runtime_reported", "input_tokens": 200,
                             "output_tokens": 100, "total_tokens": 300}},
            {"ts": now - 2, "dispatch_id": "e2e-fs-3", "project_id": _PROJECT_ID,
             "role": "EXEC-E2", "pool": "pool-e2e-p", "model": "model-e2e-p", "ok": True,
             "duration_ms": 20,
             "token_usage": {"usage_source": "runtime_reported", "total_tokens": 300}},
            {"ts": now - 1, "dispatch_id": "e2e-fs-4", "project_id": _PROJECT_ID,
             "role": "EXEC-E2", "pool": "pool-e2e-p", "model": "model-e2e-p", "ok": True,
             "duration_ms": 20,
             "token_usage": {"usage_source": "unknown"}},
        ]
        (runtime_dir / "dispatch-telemetry.jsonl").write_text(
            "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows),
            encoding="utf-8",
        )

    def _mount_downgrade_owner_fixtures(self, context) -> None:
        def add_gc(route) -> None:
            response = route.fetch()
            data = response.json()
            if data.get("role") == "owner":
                data["gc_health"] = {"resumable_count": 1, "gc_candidate_count": 1,
                    "reclaimable_bytes": 42, "metrics_status": "ok",
                    "resumable_items": [{"path": "OWNER-PATH-SENTINEL"}]}
            route.fulfill(response=response, json=data)

        def add_message(route) -> None:
            response = route.fetch()
            data = response.json()
            if data.get("caller_role") == "owner":
                data["messages"] = [{"body": "OWNER-BODY-SENTINEL"}]
            route.fulfill(response=response, json=data)

        context.route("**/api/v1/gc/plan", lambda route: _fulfill_json(route, {
            "plan_digest": "OWNER-DIGEST-SENTINEL",
            "candidates": [{"path": "OWNER-CANDIDATE-SENTINEL"}]}))
        context.route("**/api/v1/plugins?**", add_gc)
        context.route("**/api/v1/sessions/isolation-session?**", add_message)

    def _prepare_downgrade_page(self, context, page) -> list[str]:
        ledger = {"schema": SESSION_LEDGER_SCHEMA, "sessions": {
            "isolation-session": {"session_id": "isolation-session", "project_id": _PROJECT_ID,
                "pool": "pool-t3b", "model": "model-t3b", "permission_set": "readonly",
                "revision": "rev-1", "status": "active", "registered_at": int(time.time())}},
            "links": [], "messages": [], "intents": [], "policy": None}
        save_session_ledger(self.root / ".synodx" / "session-ledger.json", ledger)
        self._mount_downgrade_owner_fixtures(context)
        page.goto(f"{self.base_url}/legacy?project={_PROJECT_ID}", wait_until="domcontentloaded")
        page.wait_for_function(_SYNCED_JS, timeout=20000)
        page.click('[data-tab="view-config"]')
        page.wait_for_function("document.getElementById('cfg-pool-preferred-models')?.value.includes('pool-t3b')", timeout=15000)
        matrix = page.locator('#cc-pool-model-matrix')
        self.assertIn('pool-t3b', matrix.inner_html())
        self.assertIn('model-t3b', matrix.inner_html())
        page.click('#control-center-studio .settings-nav-btn[data-settings-target="diagnostics"]')
        page.wait_for_function("document.getElementById('gc-resumable-list')?.textContent.includes('OWNER-PATH-SENTINEL')", timeout=15000)
        page.click('#btn-gc-dry-run')
        page.wait_for_function("document.getElementById('gc-plan-candidates')?.textContent.includes('OWNER-CANDIDATE-SENTINEL')")
        self.assertEqual(page.locator('#gc-plan-digest').text_content(), 'OWNER-DIGEST-SENTINEL')
        page.click('[data-tab="view-mobile"]')
        page.click('[data-mobile-subview="sessions"]')
        page.click('.session-row[data-session-id="isolation-session"]', timeout=15000)
        page.click('[data-session-subtab="messages"]')
        page.wait_for_function("document.querySelector('.session-msg-body')?.textContent.includes('OWNER-BODY-SENTINEL')")
        ids = ["session-continue-expected-head", "session-continue-idempotency-key",
            "session-rotate-anchor-id", "session-rotate-checkpoint-id", "session-rotate-expected-head",
            "session-rotate-rotation-id", "session-rotate-permission-set",
            "session-recover-rotation-id", "session-recover-expected-old"]
        for field in ids:
            page.locator("#" + field).fill("OWNER-INPUT-SENTINEL")
        page.click('[data-tab="view-swimlane"]')
        self.assertEqual(page.locator('#swimlane-svg').count(), 1)
        page.click('.flow-subtab[data-flow-view="trace"]')
        page.click('#trace-open-legacy-btn')
        self._wait_trace_ready(page, 0)
        self.assertEqual(page.locator('#session-owner-rotation-actions input').count(), 9)
        return ids

    def test_same_page_owner_to_viewer_clears_privileged_state(self) -> None:
        token = self._pair_device("viewer")
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        errors, requests = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        ids = self._prepare_downgrade_page(context, page)
        original_get = dashboard_server._DashboardHandler.do_GET

        def record_get(handler) -> None:
            path = urlsplit(handler.path).path
            if path in ('/api/v1/snapshot', '/api/v1/events'):
                requests.append((path, handler.headers.get('Cookie', ''),
                                 handler.headers.get('Authorization', ''),
                                 handler.headers.get('X-Synodx-Session-Token', '')))
            original_get(handler)

        patcher = mock.patch.object(dashboard_server._DashboardHandler, 'do_GET', record_get)
        patcher.start()
        self.addCleanup(patcher.stop)
        context.clear_cookies()
        context.add_cookies([{"name": "synodx_device_token", "value": token, "url": self.base_url}])
        page.evaluate("""() => {
          window.__viewerSnapshot = null;
          window.addEventListener('coop:snapshot-updated', event => {
            if (event.detail && !Array.isArray(event.detail.pools)) window.__viewerSnapshot = event.detail;
          });
        }""")
        wiped = page.evaluate("""(token) => {
          document.querySelectorAll('meta[name="coop-session-token"]').forEach(n => n.remove());
          window.coop_session_token = '';
          localStorage.removeItem('coop_session_token'); sessionStorage.removeItem('coop_session_token');
          localStorage.setItem('synodx_device_token', token);
          window.dispatchEvent(new Event('coop:auth-changed'));
          return Object.fromEntries(['gc-resumable-count', 'gc-candidate-count', 'gc-reclaimable-bytes',
            'gc-metrics-status', 'gc-plan-digest', 'gc-resumable-list', 'gc-plan-candidates',
            'gc-feedback'].map(id => [id, document.getElementById(id).textContent]));
        }""", token)
        for field in ('gc-resumable-count', 'gc-candidate-count', 'gc-reclaimable-bytes'):
            self.assertEqual(wiped[field], 'unknown', wiped)
        for field, value in wiped.items():
            self.assertNotIn('OWNER-', value, field)
        self.assertEqual(wiped['gc-plan-digest'], 'none')
        self.assertEqual(wiped['gc-plan-candidates'], '')
        self.assertEqual(wiped['gc-feedback'], '')
        self.assertNotIn('OWNER-', wiped['gc-resumable-list'])
        page.wait_for_function("window.__viewerSnapshot && window.__viewerSnapshot.pools", timeout=20000)
        page.wait_for_function(_SYNCED_JS, timeout=20000)
        page.wait_for_function("document.getElementById('session-continue-expected-head')?.value === ''")
        for field in ids:
            self.assertEqual(page.locator('#' + field).input_value(), '', field)
        for field in ("gc-metrics-status", "gc-plan-digest", "gc-resumable-list", "gc-plan-candidates", "gc-feedback"):
            self.assertNotIn('OWNER-', page.locator('#' + field).inner_html(), field)
        self.assertNotIn('OWNER-BODY-SENTINEL', page.locator('#session-sub-messages').inner_html())
        snapshot = page.evaluate('window.__viewerSnapshot')
        self.assertIsInstance(snapshot['pools'], dict)
        for path in ('/api/v1/snapshot', '/api/v1/events'):
            with self.subTest(path=path):
                matches = [request for request in requests if request[0] == path]
                self.assertTrue(matches, path)
                _path, cookie, authorization, owner_token = matches[-1]
                if path.endswith('/events'):
                    self.assertIn('synodx_device_token=' + token, cookie)
                else:
                    self.assertEqual(authorization, 'Bearer ' + token)
                self.assertEqual(owner_token, '')
        with self.subTest(panel='pools'):
            matrix = page.locator('#cc-pool-model-matrix')
            self.assertEqual(matrix.count(), 1, 'missing real pools DOM')
            matrix_html = matrix.inner_html()
            self.assertNotIn('pool-t3b', matrix_html)
            self.assertNotIn('model-t3b', matrix_html)
            self.assertEqual(matrix.locator('input[data-pool]').count(), 0, 'viewer pool rows remain')
        with self.subTest(panel='config'):
            self.assertEqual(page.locator('#cfg-pool-preferred-models').input_value(), '')
            self.assertTrue(page.locator('#cfg-pool-preferred-models').is_disabled())
            self.assertTrue(page.locator('#btn-model-policy-save').is_disabled())
        with self.subTest(panel='pool-summary'):
            self.assertEqual(page.locator('#kpi-pools strong').text_content(),
                             f"{snapshot['pools']['allowed_count']}/{snapshot['pools']['pool_count']}")
        self.assertEqual(errors, [])

    def test_devices_changed_logout_synchronously_wipes_sensitive_panels(self) -> None:
        context = self._new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        ids = self._prepare_downgrade_page(context, page)
        page.evaluate("document.getElementById('simple-safety-alerts-list').textContent = 'OWNER-ALERT-SENTINEL'")
        self.assertIn('OWNER-ALERT-SENTINEL', page.locator('#simple-safety-alerts-list').inner_text())
        context.clear_cookies()
        wiped = page.evaluate("""(fields) => {
          document.querySelectorAll('meta[name="coop-session-token"]').forEach(n => n.remove());
          window.coop_session_token = '';
          for (const storage of [localStorage, sessionStorage]) {
            storage.removeItem('coop_session_token'); storage.removeItem('synodx_device_token');
          }
          window.dispatchEvent(new Event('coop:devices-changed'));
          const ids = ['trace-tracks-canvas', 'trace-span-inspector', 'gc-resumable-list',
            'gc-plan-candidates', 'gc-plan-digest', 'session-sub-messages',
            'cc-pool-model-matrix', 'simple-safety-alerts-list'];
          return {html: Object.fromEntries(ids.map(id => [id, document.getElementById(id).innerHTML])),
            values: Object.fromEntries([...fields, 'cfg-pool-preferred-models'].map(id =>
              [id, document.getElementById(id).value]))};
        }""", ids)
        for field, value in wiped['html'].items():
            self.assertNotIn('OWNER-', value, field)
        self.assertIn('trace-empty-state', wiped['html']['trace-tracks-canvas'])
        self.assertNotIn('pool-t3b', wiped['html']['cc-pool-model-matrix'])
        for field, value in wiped['values'].items():
            self.assertEqual(value, '', field)
        self.assertEqual(errors, [])

    def test_e2e_settings_gc_cost_card_owner_and_viewer_real_server(self) -> None:
        self._seed_local_catalog_and_four_state_telemetry()
        page_errors = []
        owner_ctx = self._new_context(viewport={"width": 1440, "height": 900})
        owner_page = owner_ctx.new_page()
        owner_page.on("pageerror", lambda err: page_errors.append(str(err)))
        owner_page.goto(f"{self.base_url}/legacy?project={_PROJECT_ID}", wait_until="domcontentloaded")
        owner_page.wait_for_function(_SYNCED_JS, timeout=20000)
        owner_page.click('[data-tab="view-config"]')
        owner_page.click('#control-center-studio .settings-nav-btn[data-settings-target="diagnostics"]')
        owner_page.wait_for_function(
            "document.getElementById('cost-usd-value')?.textContent.includes('已定价 1')",
            timeout=15000,
        )
        usd_text = owner_page.locator("#cost-usd-value").inner_text().strip()
        self.assertEqual(usd_text, "部分覆盖 · 已定价部分 0.2000 USD（已定价 1 · 免费 1 · 未拆分 1 · 未知 1）")
        self.assertNotIn("$0.0000", usd_text)
        self.assertEqual(owner_page.locator("#cost-coverage-value").inner_text().strip(), "50% (2/4)")
        self.assertEqual(owner_page.locator("#cost-credit-coverage").inner_text().strip(), "2.5x（2/4）")

        viewer_token = self._pair_device("viewer")
        viewer_ctx = self._new_context(viewport={"width": 1440, "height": 900})
        viewer_page = viewer_ctx.new_page()
        viewer_page.on("pageerror", lambda err: page_errors.append(str(err)))
        viewer_page.goto(f"{self.base_url}/legacy?project={_PROJECT_ID}", wait_until="domcontentloaded")
        viewer_page.wait_for_function(_SYNCED_JS, timeout=20000)
        viewer_ctx.clear_cookies()
        viewer_ctx.add_cookies([{
            "name": "synodx_device_token", "value": viewer_token, "url": self.base_url,
        }])
        viewer_page.evaluate("""(token) => {
          document.querySelectorAll('meta[name="coop-session-token"]').forEach(n => n.remove());
          window.coop_session_token = '';
          try { localStorage.removeItem('coop_session_token'); sessionStorage.removeItem('coop_session_token'); } catch (e) {}
          try { localStorage.setItem('synodx_device_token', token); } catch (e) {}
        }""", viewer_token)
        viewer_page.click('[data-tab="view-config"]')
        viewer_page.click('#control-center-studio .settings-nav-btn[data-settings-target="diagnostics"]')
        viewer_page.evaluate("window.__coopPluginsImportUI && window.__coopPluginsImportUI.reload('project-a')")
        viewer_page.wait_for_function(
            "document.getElementById('cost-usd-value')?.textContent.trim() !== 'unknown'",
            timeout=15000,
        )
        self.assertEqual(viewer_page.locator("#cost-usd-value").inner_text().strip(), "redacted")
        self.assertEqual(viewer_page.locator("#cost-coverage-value").inner_text().strip(), "partial (total: 4) [redacted]")
        self.assertEqual(viewer_page.locator("#cost-credit-coverage").inner_text().strip(), "redacted")
        card_text = viewer_page.locator("#gc-and-cost-card").inner_text()
        for forbidden in ("0.2000", "2.5x", "已定价", "免费 1", "未拆分 1", "未知 1",
                          "e2e-cat-v1", "pool-e2e-p", "model-e2e-p"):
            self.assertNotIn(forbidden, card_text)
        self.assertEqual(page_errors, [])


def _u1_e2e_joint_cases() -> dict:
    """Authoritative v1.2 13-case fixture payloads for real-Chromium U1 E2E."""
    from tests.test_dashboard_trace_and_shell_ui import _u1_joint_cases
    return _u1_joint_cases()


def _fulfill_json(route, payload: dict, status: int = 200) -> None:
    route.fulfill(
        status=status,
        content_type="application/json",
        body=json.dumps(payload, ensure_ascii=False),
    )


@unittest.skipIf(
    sync_playwright is None and not _REQUIRE_PLAYWRIGHT,
    "playwright is not installed",
)
class TraceTaskTimelineU1PlaywrightE2ETests(unittest.TestCase):
    """WP-U1 real headless Chromium E2E tests for v1.2 task timeline, DAG & security."""

    @classmethod
    def setUpClass(cls) -> None:
        if sync_playwright is None:
            raise unittest.SkipTest(f"playwright missing: {_PLAYWRIGHT_IMPORT_ERROR}")
        cls._pw_cm = sync_playwright()
        cls._pw = cls._pw_cm.__enter__()
        cls.browser = cls._pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls) -> None:
        if getattr(cls, "browser", None) is not None:
            cls.browser.close()
        if getattr(cls, "_pw_cm", None) is not None:
            cls._pw_cm.__exit__(None, None, None)

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.sandbox = Path(self._tmp.name)
        self.root = self.sandbox / "demo-a"
        (self.root / "coordination").mkdir(parents=True)
        self.global_path = self.sandbox / "global-config.json"
        self.cfg = self.root / "coordination" / "project-config.json"
        self.registry = self.sandbox / "registry.json"
        self.device_ledger = self.sandbox / "device-ledger.json"
        _write_json(self.global_path, {
            "schema": "user-global-config/1",
            "allowed_import_roots": [str(self.sandbox)],
            "allowed_remote_hosts": ["github.com"],
        })
        _write_json(self.cfg, {
            "schema": "project-coop-config/1", "project_id": "demo-a",
            "mode": "active", "ui_mode": "expert", "enabled_plugins": [],
            "scheduler_routing": {
                "default_route": "direct_turn", "default_preferred_pool": "pool-u1",
                "allow_auto_failover": True, "max_concurrent_projects": 2,
            },
            "pool_preferred_models": {"pool-u1": ["model-u1"]},
        })
        register_onboarded_project(
            "demo-a", self.root, self.cfg, "active", 0, registry_path=self.registry)
        self._snap_patch = mock.patch.object(
            dashboard_server, "build_dashboard_snapshot",
            side_effect=_snapshot_without_poll_kwarg)
        self._snap_patch.start()
        self.addCleanup(self._snap_patch.stop)
        self.server, _token = make_dashboard_server(
            self.root, port=0, global_config_path=self.global_path,
            project_config_path=self.cfg, session_token=_SESSION_TOKEN,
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

    def _mount_13_case_routes(self, context, state: dict, cases: dict) -> None:
        def on_tasks(route) -> None:
            q = parse_qs(urlsplit(route.request.url).query)
            pid = (q.get("project") or ["demo-a"])[0]
            if state.get("drop_task") and q.get("check_task_key") == ["t-2"]:
                _fulfill_json(route, {"error": "trace_task_not_found"}, 404)
                return
            if state.get("mode") == "legacy_200":
                _fulfill_json(route, {"schema": "synodx-trace-timeline/1", "project_id": pid, "spans": [], "tracks": [], "flows": []})
                return
            if pid == "demo-b":
                _fulfill_json(route, cases["other_project"])
                return
            if state.get("role") == "viewer":
                v_item = dict(cases["latest_after"]["items"][0], title="任务", terminal_source=None)
                _fulfill_json(route, dict(cases["latest_after"], visibility_epoch="public-v", items=[v_item]))
                return
            if q.get("status") == ["succeeded"] and q.get("limit") == ["1"]:
                phase = state.get("phase", "blocked")
                if phase == "blocked":
                    _fulfill_json(route, cases["latest_before"])
                elif phase == "late":
                    _fulfill_json(route, cases["late_review_on_older_task"])
                elif phase == "newer":
                    newer = dict(cases["latest_after"]["items"][0], task_key="t-9", title="最新完成任务", finished_at_ms=1797790099000)
                    _fulfill_json(route, dict(cases["latest_after"], projection_revision="l-9", items=[newer]))
                else:
                    _fulfill_json(route, cases["latest_after"])
                return
            _fulfill_json(route, cases["history_after"])

        def on_timeline(route) -> None:
            q = parse_qs(urlsplit(route.request.url).query)
            pid = (q.get("project") or ["demo-a"])[0]
            if q.get("scope") != ["task"]:
                _fulfill_json(route, {"schema": "synodx-trace-timeline/1", "project_id": pid, "spans": [], "tracks": [], "flows": [], "diagnostics": {}, "pagination": {}})
                return
            if state.get("mode") == "legacy_200":
                _fulfill_json(route, {"schema": "synodx-trace-timeline/1", "project_id": pid, "spans": [{"span_id": "bad", "label": "LegacyLeak", "ts_ms": 1000, "duration_ms": 10}], "tracks": [], "flows": []})
                return
            if state.get("role") == "viewer":
                if q.get("sources"):
                    _fulfill_json(route, {"error": "invalid_trace_query"}, 400)
                    return
                _fulfill_json(route, cases["viewer_completed"])
                return
            if state.get("drift_once") and q.get("cursor"):
                state["drift_once"] = False
                _fulfill_json(route, {"error": "trace_projection_drift"}, 409)
                return
            if q.get("cursor") == ["demo-next-2"]:
                _fulfill_json(route, cases["completed_next"])
                return
            if pid == "demo-b":
                _fulfill_json(route, dict(cases["completed"], project_id="demo-b", visibility_epoch="public-b", task=cases["other_project"]["items"][0], projection_revision="d-b"))
                return
            tk = (q.get("task_key") or [""])[0]
            if tk == "t-2":
                if state.get("wrong_run_once"):
                    state["wrong_run_requested"] = True
                    wrong_payload = json.loads(json.dumps(cases["completed"]))
                    wrong_payload["task"]["run_version"] = "r-wrong"
                    wrong_payload["task"]["title"] = "WrongRunSecret"
                    _fulfill_json(route, wrong_payload)
                    return
                _fulfill_json(route, cases["blocked"] if state.get("phase") == "blocked" else cases["completed"])
                return
            _fulfill_json(route, dict(cases["completed"], task=cases["latest_before"]["items"][0], projection_revision="d-t1"))

        def on_export(route) -> None:
            state["last_export_url"] = route.request.url
            if state.get("export_bad"):
                _fulfill_json(route, {"schema": "chrome-trace-event/1", "traceEvents": []})
                return
            _fulfill_json(route, {
                "schema": "chrome-trace-event/1",
                "visibility_epoch": "public-a",
                "task_scope": {"project_id": "demo-a", "task_key": "t-2", "run_version": "r-1",
                               "projection_revision": "d-2", "sources": [], "order": "latest"},
                "traceEvents": [{"name": "s1", "ph": "X", "ts": 1}],
            })

        context.route("**/api/v1/trace/tasks**", on_tasks)
        context.route("**/api/v1/trace/timeline**", on_timeline)
        context.route("**/api/v1/trace/export**", on_export)
        context.route("**/api/v1/analytics**", lambda route: _fulfill_json(
            route, {"task_summary": {"completed_tasks": 393}, "watched_exec_runs": {"total": 4}}))

    def test_u1_e2e_13_cases_dag_arrows_blocking_rework_crosspage_and_pin(self) -> None:
        cases = _u1_e2e_joint_cases()
        state = {"phase": "blocked", "role": "owner"}
        context = self._new_context(viewport={"width": 1440, "height": 900})
        self._mount_13_case_routes(context, state, cases)
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.goto(f"{self.base_url}/legacy?project=demo-a", wait_until="domcontentloaded")
        page.wait_for_function(_SYNCED_JS, timeout=20000)
        page.wait_for_function(
            "document.getElementById('trace-task-header-meta')?.innerText.includes('旧任务')",
            timeout=15000)
        self.assertIn("14.00s", page.locator("#trace-task-summary").inner_text())
        self.assertFalse(page.locator("#trace-project-7d-stats").evaluate("el => el.open"))
        page.click("#trace-history-toggle")
        page.wait_for_selector("#trace-history-list .trace-history-item", timeout=10000)
        page.locator('#trace-history-list .trace-history-item[data-task-key="t-2"]').click()
        page.wait_for_function(
            "document.getElementById('trace-task-header-meta')?.innerText.includes('双包并行')",
            timeout=10000)
        page.wait_for_selector('#trace-dag-graph-wrap .trace-dag-node[data-node-id="join"]', timeout=10000)
        dag_metrics = page.evaluate("""() => {
          const wrap = document.getElementById('trace-dag-graph-wrap');
          const arrows = wrap.querySelectorAll('path.trace-dag-edge[marker-end^="url(#trace-arrow-"]').length;
          const pending = wrap.querySelector('path.trace-dag-edge[data-edge-id="f6"]')?.getAttribute('data-edge-state');
          const aRev = wrap.querySelector('.trace-dag-node[data-node-id="a-review"]').getBoundingClientRect();
          const a2 = wrap.querySelector('.trace-dag-node[data-node-id="a2"]').getBoundingClientRect();
          return { arrows, pending, reworkForward: a2.left > aRev.left, hasTimeOnlyEdge: wrap.innerHTML.includes('time_only') };
        }""")
        self.assertGreaterEqual(dag_metrics["arrows"], 6, dag_metrics)
        self.assertEqual(dag_metrics["pending"], "pending", dag_metrics)
        self.assertTrue(dag_metrics["reworkForward"], dag_metrics)
        self.assertFalse(dag_metrics["hasTimeOnlyEdge"], dag_metrics)
        page.click('#trace-dag-graph-wrap .trace-dag-node[data-node-id="join"]')
        insp = page.locator("#trace-span-inspector").inner_text()
        self.assertIn("乙 · 等待监督", insp)
        self.assertIn("甲 · 复审通过", insp)
        page.select_option("#trace-group-mode", "track")
        self.assertIn("开发实现", page.locator("#trace-tracks-canvas").inner_text())
        page.select_option("#trace-group-mode", "wp")
        self.assertIn("WP-A", page.locator("#trace-tracks-canvas").inner_text())
        state["phase"] = "completed"
        page.click("#trace-refresh")
        page.wait_for_selector('#trace-dag-graph-wrap path.trace-dag-edge[data-edge-id="f5"]', timeout=10000)
        page.wait_for_selector("#trace-locate-offpage-btn", timeout=10000)
        page.click("#trace-locate-offpage-btn")
        page.wait_for_function(
            "document.getElementById('trace-tracks-canvas')?.innerText.includes('集成完成')",
            timeout=10000)
        self.assertEqual(page.locator('#trace-dag-graph-wrap path.trace-dag-edge[data-edge-id="f5"]').count(), 1)
        state["phase"] = "late"
        page.evaluate("window.dispatchEvent(new CustomEvent('coop:telemetry-updated', {detail: {project_id: 'demo-a'}}))")
        page.wait_for_timeout(300)
        self.assertTrue(page.locator("#trace-pinned-update-banner").is_hidden())
        state["phase"] = "newer"
        page.evaluate("window.dispatchEvent(new CustomEvent('coop:telemetry-updated', {detail: {project_id: 'demo-a'}}))")
        page.wait_for_selector("#trace-pinned-update-banner:not([hidden])", timeout=10000)
        self.assertIn("双包并行", page.locator("#trace-task-header-meta").inner_text())
        self.assertEqual(page_errors, [])

    def test_u1_e2e_viewer_downgrade_15s_recheck_404_wipe_409_drift_and_export(self) -> None:
        cases = _u1_e2e_joint_cases()
        state = {"phase": "completed", "role": "owner", "drift_once": True}
        context = self._new_context(viewport={"width": 1280, "height": 860})
        self._mount_13_case_routes(context, state, cases)
        page = context.new_page()
        page.clock.install()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.goto(f"{self.base_url}/legacy?project=demo-a&trace_task=t-2&trace_run=r-1", wait_until="domcontentloaded")
        page.wait_for_function(
            "document.getElementById('trace-tracks-canvas')?.innerText.includes('WP-A')",
            timeout=15000)
        page.click("#trace-load-more")
        page.wait_for_selector("#trace-drift-banner:not([hidden])", timeout=10000)
        self.assertIn("WP-A", page.locator("#trace-tracks-canvas").inner_text())
        state["export_bad"] = True
        page.click("#trace-export-btn")
        page.wait_for_selector("#trace-contract-banner:not([hidden])", timeout=10000)
        q_exp = parse_qs(urlsplit(state["last_export_url"]).query)
        self.assertIsNone(q_exp.get("limit"))
        self.assertIsNone(q_exp.get("cursor"))
        self.assertEqual(q_exp.get("order"), ["latest"])
        self.assertEqual(q_exp.get("projection_revision"), ["d-2"])
        state["export_bad"] = False
        page.click("#trace-export-btn")
        page.wait_for_function(
            "document.getElementById('trace-status-text')?.textContent.includes('Exported')",
            timeout=10000)
        state["role"] = "viewer"
        page.clock.fast_forward(15500)
        page.wait_for_function(
            "document.getElementById('trace-tracks-canvas')?.innerText.includes('轨道 1')",
            timeout=15000)
        self.assertNotIn("WP-A", page.locator("#trace-tracks-canvas").inner_text())
        self.assertEqual(page.locator("#trace-diag-unlinked").inner_text().strip(), "—")
        self.assertTrue(page.locator(".trace-source-filter").first.is_disabled())
        state["drop_task"] = True
        page.clock.fast_forward(15500)
        page.wait_for_function(
            "!document.getElementById('trace-tracks-canvas')?.innerText.includes('步骤 1')",
            timeout=15000)
        self.assertFalse(page.locator("#trace-contract-banner").is_hidden())
        self.assertEqual(page_errors, [])

    def test_u1_e2e_subpath_legacy_reject_dark_theme_and_mobile_390(self) -> None:
        cases = _u1_e2e_joint_cases()
        state = {"phase": "completed", "role": "owner", "mode": "legacy_200"}
        context = self._new_context(viewport={"width": 390, "height": 844})
        def on_subpath(route) -> None:
            if route.request.resource_type == "document":
                resp = route.fetch(url=f"{self.base_url}/?ui=legacy")
                route.fulfill(status=resp.status, content_type="text/html; charset=utf-8", body=resp.body())
                return
            suffix = urlsplit(route.request.url).path.replace("/sub/app", "", 1) or "/"
            qs = urlsplit(route.request.url).query
            target = f"{self.base_url}{suffix}" + (f"?{qs}" if qs else "")
            route.continue_(url=target)

        context.route("**/sub/app/**", on_subpath)
        self._mount_13_case_routes(context, state, cases)
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.goto(
            f"{self.base_url}/sub/app/?project=demo-a&trace_task=t-2&trace_run=r-1&keep=1#view-swimlane",
            wait_until="domcontentloaded")
        page.wait_for_function(_SYNCED_JS, timeout=15000)
        page.evaluate("""() => {
          const tab = document.querySelector('nav [data-tab="view-swimlane"]');
          if (tab) tab.click();
          const ft = document.querySelector('.flow-subtab[data-flow-view="trace"]');
          if (ft) ft.click();
        }""")
        page.wait_for_selector("#trace-contract-banner:not([hidden])", timeout=15000)
        self.assertNotIn("LegacyLeak", page.locator("#trace-tracks-canvas").inner_text())
        state["mode"] = "good"
        page.click("#trace-banner-retry-btn")
        page.wait_for_selector("#trace-dag-mobile-list .trace-dep-card", timeout=15000)
        mobile_metrics = page.evaluate("""() => {
          document.documentElement.setAttribute('data-theme', 'dark');
          const taskBg = getComputedStyle(document.getElementById('trace-task-bar')).backgroundColor;
          return {
            overflow: document.documentElement.scrollWidth - window.innerWidth,
            listHidden: document.getElementById('trace-dag-mobile-list').hidden,
            graphHidden: document.getElementById('trace-dag-graph-wrap').hidden,
            href: window.location.href,
            taskBg,
          };
        }""")
        self.assertLessEqual(mobile_metrics["overflow"], 0, mobile_metrics)
        self.assertFalse(mobile_metrics["listHidden"], mobile_metrics)
        self.assertTrue(mobile_metrics["graphHidden"], mobile_metrics)
        self.assertIn("/sub/app/", mobile_metrics["href"])
        self.assertIn("keep=1", mobile_metrics["href"])
        self.assertIn("trace_task=t-2", mobile_metrics["href"])
        self.assertIn("trace_run=r-1", mobile_metrics["href"])
        self.assertNotEqual(mobile_metrics["taskBg"], "rgb(255, 255, 255)", mobile_metrics)
        page.locator('#trace-dag-mobile-list .trace-dep-card[data-node-id="join"]').first.focus()
        page.keyboard.press("Enter")
        self.assertIn("乙 · 监督支持", page.locator("#trace-span-inspector").inner_text())
        page.click("#trace-dag-mode-graph")
        self.assertFalse(page.locator("#trace-dag-graph-wrap").is_hidden())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth - window.innerWidth"), 0)
        page.set_viewport_size({"width": 768, "height": 1024})
        page.wait_for_function("window.innerWidth === 768", timeout=10000)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth - window.innerWidth"), 0)
        self.assertEqual(page_errors, [])

    def _mount_ui_it_rework_routes(self, context, state: dict, cases: dict) -> None:
        t1 = dict(cases["latest_before"]["items"][0], title="Sample-1 旧任务")
        t2 = dict(cases["latest_after"]["items"][0], title="Sample-2 双包并行")
        t9 = dict(t2, task_key="t-9", title="Sample-9 新完成", finished_at_ms=1797790090000)
        t10 = dict(t2, task_key="t-10", title="Sample-10 最新完成", finished_at_ms=1797790190000)
        by_key = {"t-1": t1, "t-2": t2, "t-9": t9, "t-10": t10}

        def on_tasks(route) -> None:
            q = parse_qs(urlsplit(route.request.url).query)
            state["tasks_queries"].append(q)
            if state.get("offline"):
                route.abort("failed")
                return
            if state.get("tasks_status", 200) != 200:
                _fulfill_json(route, {"error": "trace_source_unavailable"}, state["tasks_status"])
                return
            if q.get("status") == ["succeeded"] and q.get("limit") == ["1"]:
                top = by_key[state["latest_key"]]
                _fulfill_json(route, dict(cases["latest_after"], projection_revision="l-" + top["task_key"], items=[top]))
                return
            q_text = (q.get("q") or [""])[0].strip().lower()
            items = [t2, t1]
            if q_text:
                items = [it for it in items if q_text in (it["title"] + " " + it["task_key"]).lower()]
            _fulfill_json(route, dict(cases["history_after"], items=items))

        def on_timeline(route) -> None:
            q = parse_qs(urlsplit(route.request.url).query)
            tk = (q.get("task_key") or ["t-1"])[0]
            task_obj = by_key.get(tk, t1)
            _fulfill_json(route, dict(cases["completed"], task=task_obj, projection_revision="d-" + tk))

        context.route("**/api/v1/trace/tasks**", on_tasks)
        context.route("**/api/v1/trace/timeline**", on_timeline)
        context.route("**/api/v1/analytics**", lambda route: _fulfill_json(
            route, {"task_summary": {"completed_tasks": 2}, "watched_exec_runs": {"total": 0}}))

    def test_u1_e2e_rework_ui_it_01_02_03_real_clicks(self) -> None:
        cases = _u1_e2e_joint_cases()
        state = {"latest_key": "t-1", "offline": False, "tasks_status": 200, "tasks_queries": []}
        context = self._new_context(viewport={"width": 1280, "height": 860})
        self._mount_ui_it_rework_routes(context, state, cases)
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.goto(f"{self.base_url}/legacy?project=demo-a", wait_until="domcontentloaded")
        page.wait_for_function(
            "document.getElementById('trace-task-header-meta')?.innerText.includes('Sample-1')",
            timeout=15000)
        # UI-IT-01: history search q + reset real clicks
        page.click("#trace-history-toggle")
        page.wait_for_selector("#trace-history-list .trace-history-item", timeout=10000)
        self.assertEqual(page.locator("#trace-history-list .trace-history-item").count(), 2)
        page.fill("#trace-history-q", "Sample-1")
        page.click("#trace-history-apply")
        page.wait_for_function(
            "document.querySelectorAll('#trace-history-list .trace-history-item').length === 1",
            timeout=10000)
        self.assertEqual(state["tasks_queries"][-1].get("q"), ["Sample-1"])
        page.click("#trace-history-reset")
        page.wait_for_function(
            "document.querySelectorAll('#trace-history-list .trace-history-item').length === 2",
            timeout=10000)
        self.assertEqual(page.input_value("#trace-history-q"), "")
        self.assertIsNone(state["tasks_queries"][-1].get("q"))
        # UI-IT-02: pin older task, dismiss update banner, then return to latest
        page.locator('#trace-history-list .trace-history-item[data-task-key="t-1"]').click()
        page.wait_for_function("window.location.search.includes('trace_task=t-1')", timeout=10000)
        state["latest_key"] = "t-9"
        page.evaluate("window.dispatchEvent(new CustomEvent('coop:telemetry-updated', {detail: {project_id: 'demo-a'}}))")
        page.wait_for_selector("#trace-pinned-update-banner:not([hidden])", timeout=10000)
        page.click("#trace-dismiss-update-btn")
        page.wait_for_function("document.getElementById('trace-pinned-update-banner')?.hidden === true", timeout=5000)
        self.assertIn("Sample-1", page.locator("#trace-task-header-meta").inner_text())
        state["latest_key"] = "t-10"
        page.evaluate("window.dispatchEvent(new CustomEvent('coop:telemetry-updated', {detail: {project_id: 'demo-a'}}))")
        page.wait_for_selector("#trace-pinned-update-banner:not([hidden])", timeout=10000)
        page.click("#trace-return-latest-btn")
        page.wait_for_function(
            "document.getElementById('trace-task-header-meta')?.innerText.includes('Sample-10')",
            timeout=10000)
        self.assertTrue(page.locator("#trace-pinned-update-banner").is_hidden())
        self.assertNotIn("trace_task=", page.evaluate("window.location.search"))
        # UI-IT-03: offline mask -> failed recheck stays masked -> restored same-epoch click unmasks
        state["offline"] = True
        page.evaluate("window.dispatchEvent(new CustomEvent('coop:auth-changed'))")
        page.wait_for_selector("#trace-sensitive-mask:not([hidden])", timeout=10000)
        before_cnt = len(state["tasks_queries"])
        page.click("#trace-mask-recheck-btn")
        page.wait_for_timeout(400)
        self.assertGreater(len(state["tasks_queries"]), before_cnt)
        self.assertFalse(page.locator("#trace-sensitive-mask").is_hidden())
        state["offline"] = False
        state["tasks_status"] = 503
        before_503 = len(state["tasks_queries"])
        page.click("#trace-mask-recheck-btn")
        page.wait_for_timeout(400)
        self.assertGreater(len(state["tasks_queries"]), before_503)
        self.assertFalse(page.locator("#trace-sensitive-mask").is_hidden())
        state["tasks_status"] = 200
        before_ok = len(state["tasks_queries"])
        page.click("#trace-mask-recheck-btn")
        page.wait_for_function("document.getElementById('trace-sensitive-mask')?.hidden === true", timeout=10000)
        self.assertGreater(len(state["tasks_queries"]), before_ok)
        self.assertEqual(state["tasks_queries"][-1].get("check_task_key"), ["t-10"])
        self.assertEqual(page_errors, [])

    def _assert_mask_visible_and_details_hidden(self, page) -> None:
        page.wait_for_selector("#trace-sensitive-mask", state="visible", timeout=10000)
        for selector in (
            "#trace-task-header-meta",
            "#trace-history-list",
            "#trace-task-summary",
        ):
            page.wait_for_selector(selector, state="hidden", timeout=10000)

    def test_u1_e2e_hidden_late_detail_mask(self) -> None:
        cases = _u1_e2e_joint_cases()
        state = {"latest_key": "t-1", "offline": False, "tasks_status": 200, "tasks_queries": []}
        context = self._new_context(viewport={"width": 1280, "height": 860})
        self._mount_ui_it_rework_routes(context, state, cases)
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.goto(f"{self.base_url}/legacy?project=demo-a", wait_until="domcontentloaded")
        page.wait_for_function(
            "document.getElementById('trace-task-header-meta')?.innerText.includes('Sample-1')",
            timeout=15000)
        page.click("#trace-history-toggle")
        page.wait_for_selector("#trace-history-list .trace-history-item", timeout=10000)
        page.evaluate("""() => {
          const origFetch = window.fetch.bind(window);
          window.releaseLate = null;
          window.fetch = async (input, init) => {
            const resp = await origFetch(input, init);
            const url = typeof input === 'string' ? input : (input && input.url) || '';
            if (url.includes('/trace/timeline')) {
              await new Promise((resolve) => { window.releaseLate = resolve; });
            }
            return resp;
          };
          window.lateTask = window.__coopTraceUI.selectTask('t-1', 'r-1', {projectId: 'demo-a', pinned: true});
        }""")
        page.wait_for_function("typeof window.releaseLate === 'function'", timeout=10000)
        state["offline"] = True
        page.evaluate("""() => {
          Object.defineProperty(document, 'visibilityState', {value: 'hidden', configurable: true});
          document.dispatchEvent(new Event('visibilitychange'));
        }""")
        self._assert_mask_visible_and_details_hidden(page)
        page.evaluate("async () => { window.releaseLate(); await window.lateTask; }")
        page.wait_for_timeout(300)
        self._assert_mask_visible_and_details_hidden(page)
        tasks_before = len(state["tasks_queries"])
        with page.expect_event("requestfailed", predicate=lambda req: "/trace/tasks" in req.url, timeout=10000):
            page.evaluate("""() => {
              Object.defineProperty(document, 'visibilityState', {value: 'visible', configurable: true});
              document.dispatchEvent(new Event('visibilitychange'));
            }""")
        page.wait_for_timeout(300)
        self.assertGreater(len(state["tasks_queries"]), tasks_before)
        self._assert_mask_visible_and_details_hidden(page)
        state["offline"] = False
        page.click("#trace-mask-recheck-btn")
        page.wait_for_selector("#trace-sensitive-mask", state="hidden", timeout=10000)
        page.wait_for_selector("#trace-history-list", state="visible", timeout=10000)
        header_text = page.locator("#trace-task-header-meta").inner_text()
        self.assertIn("Sample-1", header_text)
        self.assertEqual(page_errors, [])

    def test_u1_e2e_wrong_run_version_200_rejected_and_retry_recovers(self) -> None:
        cases = _u1_e2e_joint_cases()
        state = {
            "phase": "completed",
            "role": "owner",
            "wrong_run_once": True,
            "wrong_run_requested": False,
        }
        context = self._new_context(viewport={"width": 1280, "height": 860})
        self._mount_13_case_routes(context, state, cases)
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.goto(
            f"{self.base_url}/legacy?project=demo-a&trace_task=t-2&trace_run=r-1",
            wait_until="domcontentloaded",
        )
        page.wait_for_function(_SYNCED_JS, timeout=20000)
        page.wait_for_selector("#trace-contract-banner:not([hidden])", timeout=15000)
        self.assertTrue(state["wrong_run_requested"])
        self.assertNotIn("WrongRunSecret", page.locator("#trace-tracks-canvas").inner_text())
        self.assertNotIn("WrongRunSecret", page.locator("#trace-task-header-meta").inner_text())
        state["wrong_run_once"] = False
        page.click("#trace-banner-retry-btn")
        page.wait_for_function(
            "document.getElementById('trace-tracks-canvas')?.innerText.includes('WP-A')",
            timeout=15000,
        )
        self.assertTrue(page.locator("#trace-contract-banner").is_hidden())
        self.assertNotIn("WrongRunSecret", page.locator("#trace-tracks-canvas").inner_text())
        self.assertEqual(page_errors, [])

    @staticmethod
    def _p2_owner_fixtures() -> dict:
        base_ms = 1797790000000
        t_main = {
            "task_key": "t-p2-main", "run_version": "r-1",
            "title": "Phase2 Multi-WP Delivery", "status": "succeeded",
            "started_at_ms": base_ms, "finished_at_ms": base_ms + 30000,
            "terminal_source": "result_md_declared",
            "usage_summary": {
                "total_tokens": 18500, "token_covered_count": 2, "total_model_calls": 2,
                "priced_call_count": 1, "free_tier_call_count": 1,
                "total_tokens_unsplit_count": 0, "unknown_cost_count": 0,
                "known_cost_usd": 0.082, "known_credit_units": 1.5, "credit_known_count": 2,
            },
        }
        t_obs = {
            "task_key": "t-p2-obs", "run_version": "r-1",
            "title": "Phase2 Running Observed", "status": "running",
            "started_at_ms": base_ms + 1000, "finished_at_ms": None,
            "observed_started_at_ms": base_ms + 1000,
            "observed_finished_at_ms": base_ms + 43000,
            "observed_duration_ms": 42000,
        }
        t_b = {
            "task_key": "t-p2-b", "run_version": "r-1",
            "title": "Project B Isolated Task", "status": "succeeded",
            "started_at_ms": base_ms, "finished_at_ms": base_ms + 8000,
            "terminal_source": "ledger_finalized",
        }
        detail_main = {
            "schema": "synodx-trace-task-timeline/1", "project_id": "demo-a",
            "visibility_epoch": "ep-p2-a", "projection_revision": "rev-p2-main",
            "task": t_main,
            "dag": {
                "nodes": [
                    {"node_id": "wp1", "group_id": "wp-1", "group_kind": "wp",
                     "group_label": "WP-1 核心后端路由与四态统计聚合实现验证超长轨道标签",
                     "title": "核心后端四态统计聚合", "role_label": "EXEC-E1",
                     "status": "ok", "span_ids": ["sp-wp1"]},
                    {"node_id": "wp2", "group_id": "wp-2", "group_kind": "wp",
                     "group_label": "WP-2 异族顾问席位零票权复核与前端脱敏校验",
                     "title": "顾问席位复核", "role_label": "ADVISORY-1",
                     "advisory_only": True, "voting_weight": 0, "audit_verdict": "CLEAR",
                     "status": "ok", "span_ids": ["sp-wp2"]},
                ],
                "edges": [
                    {"flow_id": "e1", "from_endpoint_id": "wp1", "to_endpoint_id": "wp2",
                     "relation_type": "reviews", "state": "satisfied", "evidence_version": "v1"},
                ],
                "tentative_links": [],
            },
            "tracks": [{"track_id": "cli_dispatch", "label": "CLI", "plugin_id": "p1", "kind": "exec"}],
            "spans": [
                {"span_id": "sp-wp1", "node_id": "wp1", "source_kind": "cli_dispatch",
                 "source_record_id": "r1", "display_title": "核心后端四态统计聚合",
                 "role": "EXEC-E1", "status": "ok", "pool": "pool-alpha", "selected_model": "model-a",
                 "start_ms": base_ms, "duration_ms": 12000,
                 "token_usage": {"usage_source": "runtime_reported", "total_tokens": 12000},
                 "cost_estimate": {"cost_source": "pricing_table", "usage_source": "runtime_reported", "cost_usd": 0.082},
                 "credit_multiplier": 1.5},
                {"span_id": "sp-wp2", "node_id": "wp2", "source_kind": "cli_dispatch",
                 "source_record_id": "r2", "display_title": "顾问席位复核",
                 "role": "ADVISORY-1", "advisory_only": True, "audit_verdict": "CLEAR",
                 "status": "ok", "pool": "pool-beta", "selected_model": "model-free",
                 "start_ms": base_ms + 13000, "duration_ms": 9000,
                 "token_usage": {"usage_source": "runtime_reported", "total_tokens": 6500},
                 "cost_estimate": {"cost_source": "free_tier_policy", "usage_source": "runtime_reported", "cost_usd": 0},
                 "credit_multiplier": 0},
            ],
            "flows": [],
            "diagnostics": {"by_source": {"cli_dispatch": {"corrupt": 0, "unreadable": 0, "unlinked": 0}},
                            "task": {"nodes_total": 2, "nodes_returned": 2, "edges_total": 1, "edges_returned": 1, "truncated": False},
                            "page": {"span_count": 2, "unlinked": 0}},
            "pagination": {"limit": 50, "has_more": False, "next_cursor": None, "drifted": False},
        }
        return {"t_main": t_main, "t_obs": t_obs, "t_b": t_b, "detail_main": detail_main}

    def _register_second_project(self, project_id: str) -> None:
        root_b = self.sandbox / project_id
        (root_b / "coordination").mkdir(parents=True, exist_ok=True)
        cfg_b = root_b / "coordination" / "project-config.json"
        _write_json(cfg_b, {
            "schema": "project-coop-config/1", "project_id": project_id,
            "mode": "active", "ui_mode": "expert", "enabled_plugins": [],
        })
        register_onboarded_project(project_id, root_b, cfg_b, "active", 0, registry_path=self.registry)

    def _mount_p2_owner_routes(self, context, fx: dict) -> None:
        def on_tasks(route) -> None:
            q = parse_qs(urlsplit(route.request.url).query)
            pid = (q.get("project") or q.get("project_id") or ["demo-a"])[0]
            if pid == "demo-b":
                items = [fx["t_b"]]
            elif q.get("status") == ["succeeded"]:
                items = [fx["t_main"]]
            else:
                items = [fx["t_main"], fx["t_obs"]]
            _fulfill_json(route, {
                "schema": "synodx-trace-tasks/1", "project_id": pid,
                "visibility_epoch": "ep-p2-demo-b" if pid == "demo-b" else "ep-p2-a",
                "projection_revision": "rev-list-" + pid,
                "items": items,
                "pagination": {"limit": 20, "offset": 0, "total": len(items),
                               "next_cursor": None, "has_more": False, "drifted": False},
            })

        def on_timeline(route) -> None:
            q = parse_qs(urlsplit(route.request.url).query)
            pid = (q.get("project") or q.get("project_id") or ["demo-a"])[0]
            tk = (q.get("task_key") or ["t-p2-main"])[0]
            if pid == "demo-b":
                payload = dict(fx["detail_main"], project_id="demo-b",
                               visibility_epoch="ep-p2-demo-b", projection_revision="rev-p2-b",
                               task=fx["t_b"])
            elif tk == "t-p2-obs":
                payload = dict(fx["detail_main"], projection_revision="rev-p2-obs", task=fx["t_obs"])
            else:
                payload = fx["detail_main"]
            _fulfill_json(route, payload)

        def on_analytics(route) -> None:
            q = parse_qs(urlsplit(route.request.url).query)
            pid = (q.get("project_id") or q.get("project") or ["demo-a"])[0]
            done = 22 if pid == "demo-b" else 11
            _fulfill_json(route, {
                "project_id": pid,
                "task_summary": {"completed_tasks": done, "succeeded_tasks": done, "failed_tasks": 0, "task_success_rate": 1.0},
                "slice_task_summary": {"completed_tasks": 2, "total_tasks": 2, "succeeded_tasks": 2, "failed_tasks": 0,
                                       "task_success_rate": 1.0, "p50_task_wall_duration_ms": 15000, "audit_calls": 1},
                "cost_breakdown": {"priced_count": 1, "free_tier_count": 1, "total_tokens_unsplit_count": 0,
                                   "unknown_count": 0, "known_cost_usd": 0.082,
                                   "credit_known_count": 2, "total_count": 2, "known_credit_units": 1.5},
                "watched_exec_runs": {"total": 1},
            })

        context.route("**/api/v1/trace/tasks**", on_tasks)
        context.route("**/api/v1/trace/timeline**", on_timeline)
        context.route("**/api/v1/analytics**", on_analytics)

    def test_p2_e2e_owner_usage_dag_tracks_7col_dual_stats_and_project_switch(self) -> None:
        self._register_second_project("demo-b")
        fx = self._p2_owner_fixtures()
        context = self._new_context(viewport={"width": 1440, "height": 900})
        self._mount_p2_owner_routes(context, fx)
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.goto(f"{self.base_url}/legacy?project=demo-a", wait_until="domcontentloaded")
        page.wait_for_function(_SYNCED_JS, timeout=20000)
        page.wait_for_selector("#trace-task-summary .trace-task-usage-chip", timeout=15000)
        sum_text = page.locator("#trace-task-summary").inner_text()
        self.assertIn("已合入 · 观测跨度", sum_text)
        self.assertIn("18.5K", sum_text)
        geom = page.evaluate("""() => {
          const nodes = Array.from(document.querySelectorAll('#trace-dag-graph-wrap .trace-dag-node')).map(n => {
            const r = n.getBoundingClientRect();
            return { w: r.width, h: r.height, clipH: n.scrollHeight - n.clientHeight, text: n.innerText };
          });
          const labels = Array.from(document.querySelectorAll('#trace-tracks-canvas .trace-track-label')).map(el => {
            const rowR = el.closest('.trace-track-row').getBoundingClientRect();
            const span = el.querySelector('span');
            const spR = span.getBoundingClientRect();
            return { w: el.getBoundingClientRect().width, clamp: getComputedStyle(span).webkitLineClamp,
                     overflowRow: spR.bottom - rowR.bottom };
          });
          const headers = Array.from(document.querySelectorAll('#trace-span-table thead th')).map(th => th.innerText.trim());
          return { nodes, labels, headers, roleCells: document.querySelectorAll('#trace-span-table .trace-role-cell').length };
        }""")
        self.assertEqual(len(geom["nodes"]), 2)
        for nd in geom["nodes"]:
            self.assertGreaterEqual(nd["w"], 230)
            self.assertGreaterEqual(nd["h"], 74)
            self.assertLessEqual(nd["clipH"], 2, nd)
        self.assertTrue(any("0 票权顾问" in nd["text"] for nd in geom["nodes"]))
        for lbl in geom["labels"]:
            self.assertLessEqual(lbl["w"], 152)
            self.assertEqual(str(lbl["clamp"]), "2")
            self.assertLessEqual(lbl["overflowRow"], 1.5, lbl)
        self.assertEqual(len(geom["headers"]), 7, geom["headers"])
        self.assertIn("Token / 成本 / 倍率", geom["headers"])
        self.assertGreaterEqual(geom["roleCells"], 2)
        page.click("#trace-history-toggle")
        page.wait_for_selector("#trace-history-list .trace-history-item", timeout=10000)
        self.assertIn("观测 42.00s", page.locator("#trace-history-list").inner_text())
        page.locator('#trace-history-list .trace-history-item[data-task-key="t-p2-obs"]').click()
        page.wait_for_function("document.getElementById('trace-task-summary')?.innerText.includes('观测跨度（未宣称终态）')", timeout=10000)
        page.click("#trace-history-toggle")
        page.wait_for_selector('#trace-history-list .trace-history-item[data-task-key="t-p2-main"]', timeout=10000)
        page.locator('#trace-history-list .trace-history-item[data-task-key="t-p2-main"]').click()
        page.wait_for_function("document.getElementById('trace-task-summary')?.innerText.includes('已合入 · 观测跨度')", timeout=10000)
        page.locator("#trace-project-7d-stats summary").click()
        stats_html = page.locator("#trace-completion-stats").inner_html()
        for token in ('data-stats-group="slice_task"', 'data-stats-group="dispatch_group"',
                      'data-stat="cost_breakdown"', 'data-stat="credit_units"'):
            self.assertIn(token, stats_html)
        self.assertEqual(TraceAnalyticsPlaywrightE2ETests._stat_value(page, "completed_tasks"), "11")
        page.select_option("#project-switcher", "demo-b")
        page.wait_for_function("document.getElementById('trace-task-header-meta')?.innerText.includes('Project B Isolated Task')", timeout=15000)
        page.wait_for_function("document.querySelector('#trace-completion-stats [data-stat=\"completed_tasks\"] .trace-stats-value')?.textContent.trim() === '22'", timeout=15000)
        self.assertNotIn("Phase2 Multi-WP Delivery", page.locator("#trace-task-header-meta").inner_text())
        self.assertEqual(page_errors, [])

    @staticmethod
    def _p2_cc_secret_payloads() -> tuple[dict, dict]:
        owner_analytics = {
            "overall": {"attempts": 3, "success_rate": 1.0, "timeout_rate": 0.0, "p50_duration_ms": 50, "p95_duration_ms": 90},
            "active_cooldowns": [{"pool": "OWNER-SECRET-POOL", "model_id": "OWNER-SECRET-MODEL",
                                  "cooldown_reason": "rate_limit", "remaining_sec": 60, "consecutive_failures": 2}],
            "by_pool": [{"pool": "OWNER-SECRET-POOL", "attempts": 3, "success_rate": 1.0, "timeout_rate": 0, "p50_duration_ms": 50, "p95_duration_ms": 90}],
            "by_model": [{"profile_id": "OWNER-SECRET-PROFILE", "pool": "OWNER-SECRET-POOL", "model": "OWNER-SECRET-MODEL",
                          "attempts": 3, "success_rate": 1.0, "timeout_rate": 0, "p50_duration_ms": 50, "p95_duration_ms": 90}],
            "by_role": [{"role": "EXEC-E1", "attempts": 3, "success_rate": 1.0, "timeout_rate": 0, "p50_duration_ms": 50, "p95_duration_ms": 90}],
            "recommendations": {
                "cooldown_candidates": [{"profile_id": "OWNER-SECRET-PROFILE", "reason": "secret_cooldown_hint"}],
                "weight_hints": [{"pool": "OWNER-SECRET-POOL", "hint": "secret_weight_hint", "success_rate": 0.5, "timeout_rate": 0.2}],
            },
        }
        owner_cost = {
            "cost_summary": {"cost_coverage_ratio": 1.0, "total_cost_usd": 9.99},
            "by_seat": [{"pool": "OWNER-SECRET-POOL", "model": "OWNER-SECRET-MODEL", "role": "EXEC-E1",
                         "calls": 3, "ok_rate": 1.0, "timeout_rate": 0, "avg_duration_ms": 50, "cost_usd": 9.99}],
            "strata": {"paid_exec": {"calls": 3, "target_share": {"OWNER-SECRET-POOL": 1.0},
                                     "actual_share": {"OWNER-SECRET-POOL": 1.0}, "drift_delta": 0.0,
                                     "attribution": "OWNER-SECRET-POOL-ATTR"}},
        }
        return owner_analytics, owner_cost

    def _assert_cc_zero_secret_and_click_tabs(self, page, stage: str) -> None:
        secrets = ("OWNER-SECRET-POOL", "OWNER-SECRET-MODEL", "OWNER-SECRET-PROFILE",
                   "secret_cooldown_hint", "secret_weight_hint", "OWNER-SECRET-POOL-ATTR")
        def check_now(label: str) -> None:
            combined = (page.locator("#cc-analytics-summary").inner_html() + "\n" +
                        page.locator("#cc-cooldown-list").inner_html())
            for secret in secrets:
                self.assertNotIn(secret, combined, f"{label} leaked {secret}")
        check_now(stage)
        tabs = page.locator("#cc-analytics-summary .analytics-tabs [data-analytics-tab]")
        for idx in range(tabs.count()):
            tabs.nth(idx).click()
            check_now(f"{stage}:tab[{idx}]")

    def test_cooldown_project_switch_blocks_stale_post_and_allows_current(self) -> None:
        self._register_second_project("proj-a")
        self._register_second_project("proj-b")
        analytics, _cost = self._p2_cc_secret_payloads()
        context = self._new_context(viewport={"width": 1440, "height": 900})
        context.route("**/api/v1/control-center/analytics**", lambda route: _fulfill_json(route, analytics))
        posts, errors = [], []

        def record_post(route) -> None:
            posts.append(route.request.post_data_json)
            route.continue_()

        context.route("**/api/v1/control-center/cooldown/clear", record_post)
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(f"{self.base_url}/legacy?project=proj-a", wait_until="domcontentloaded")
        page.wait_for_function(_SYNCED_JS, timeout=20000)
        page.click('[data-tab="view-config"]')
        page.click('#control-center-studio .settings-nav-btn[data-settings-target="diagnostics"]')
        page.wait_for_selector('#cc-cooldown-list button[data-project-id="proj-a"]:enabled', timeout=15000)
        page.evaluate("window.__staleCooldown = document.querySelector('#cc-cooldown-list button').cloneNode(true)")
        page.select_option('#project-switcher', 'proj-b')
        self.assertEqual(page.locator('#cc-cooldown-list button[data-project-id="proj-a"]').count(), 0)
        page.wait_for_selector('#cc-cooldown-list button[data-project-id="proj-b"]:enabled', timeout=15000)
        page.evaluate("""() => {
          const stale = window.__staleCooldown;
          document.getElementById('cc-cooldown-list').appendChild(stale);
          stale.disabled = false; stale.click();
        }""")
        page.wait_for_function("document.getElementById('cc-scan-status')?.textContent.includes('\u5df2\u53d6\u6d88\u8fc7\u671f')")
        self.assertEqual(posts, [])
        with page.expect_response(lambda response: urlsplit(response.url).path ==
                                  '/api/v1/control-center/cooldown/clear' and
                                  response.request.method == 'POST', timeout=15000) as result:
            page.locator('#cc-cooldown-list button[data-project-id="proj-b"]').click()
        self.assertEqual(result.value.status, 200)
        self.assertTrue(result.value.json()['ok'])
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]['project_id'], 'proj-b')
        self.assertEqual(errors, [])

    def test_p2_e2e_viewer_and_server_driven_downgrade_zero_leak(self) -> None:
        owner_analytics, owner_cost = self._p2_cc_secret_payloads()
        mode = {"phase": "owner"}
        context = self._new_context(viewport={"width": 1440, "height": 900})
        context.route("**/api/v1/control-center/analytics**", lambda r: _fulfill_json(
            r, {"redacted": True, "window_days": 30, "total_calls": 3} if mode["phase"] == "dir_a" else owner_analytics))
        context.route("**/api/v1/control-center/cost-report**", lambda r: _fulfill_json(
            r, {"redacted": True} if mode["phase"] == "dir_b" else owner_cost))
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.goto(f"{self.base_url}/legacy?project=demo-a", wait_until="domcontentloaded")
        page.wait_for_function(_SYNCED_JS, timeout=20000)
        page.click('[data-tab="view-config"]')
        page.click('#control-center-studio .settings-nav-btn[data-settings-target="diagnostics"]')
        page.wait_for_function("document.getElementById('cc-analytics-summary')?.innerText.includes('OWNER-SECRET-POOL')", timeout=15000)
        self.assertIn("OWNER-SECRET-MODEL", page.locator("#cc-cooldown-list").inner_text())
        page.evaluate("window.dispatchEvent(new Event('coop:auth-changed'))")
        page.wait_for_function("document.getElementById('cc-analytics-summary')?.innerHTML === '' && document.getElementById('cc-cooldown-list')?.innerHTML === ''", timeout=10000)
        self._assert_cc_zero_secret_and_click_tabs(page, "manual_auth_event")
        page.evaluate("""() => {
          const origFetch = window.fetch.bind(window);
          window.__holdPath = ''; window.__releaseHeld = null;
          window.fetch = async (input, init) => {
            const url = typeof input === 'string' ? input : (input && input.url) || '';
            const resp = await origFetch(input, init);
            if (window.__holdPath && url.includes(window.__holdPath)) {
              await new Promise(resolve => { window.__releaseHeld = resolve; });
            }
            return resp;
          };
        }""")
        for direction, hold_path in (("dir_a", "/control-center/cost-report"), ("dir_b", "/control-center/analytics")):
            mode["phase"] = "owner"
            page.evaluate("window.__holdPath = ''; window.__releaseHeld = null;")
            page.click("#btn-cc-refresh-analytics")
            page.wait_for_function("document.getElementById('cc-analytics-summary')?.innerText.includes('OWNER-SECRET-POOL')", timeout=15000)
            mode["phase"] = direction
            page.evaluate("(hp) => { window.__holdPath = hp; window.__releaseHeld = null; }", hold_path)
            page.click("#btn-cc-refresh-analytics")
            page.wait_for_function("typeof window.__releaseHeld === 'function' && document.getElementById('cc-analytics-summary')?.innerHTML === '' && document.getElementById('cc-cooldown-list')?.innerHTML === ''", timeout=15000)
            self._assert_cc_zero_secret_and_click_tabs(page, f"{direction}:midflight")
            page.evaluate("window.__releaseHeld();")
            page.wait_for_function("document.getElementById('cc-analytics-summary')?.innerText.includes('[redacted]')", timeout=15000)
            self.assertEqual(page.locator("#cc-analytics-summary .analytics-tabs [data-analytics-tab]").count(), 4)
            self._assert_cc_zero_secret_and_click_tabs(page, f"{direction}:settled")
        self.assertEqual(page_errors, [])


if __name__ == "__main__":
    unittest.main()
