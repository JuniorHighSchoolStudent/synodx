"""End-to-end tests for analytics CLI, cooldown API, and control center UI (WP-S4-UI)."""

from __future__ import annotations

from html.parser import HTMLParser
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from synodx.dashboard_control_center_ui import get_control_center_client_js
from synodx.dashboard_server import make_dashboard_server
from synodx.dashboard_ui_assets import render_dashboard_html
from synodx.dispatch_analytics import record_dispatch_telemetry
from synodx.store_project_capability_matrix import (
    load_project_active_cooldowns,
    record_project_model_cooldown,
)
from tests.test_frontend_layout_fullpage import _run_full

_REPO_ROOT = Path(__file__).resolve().parents[1]
_NODE = shutil.which("node")


def _opener():
    return build_opener(ProxyHandler({}))


class AnalyticsCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / ".git").mkdir()
        record_dispatch_telemetry(
            self.root, pool="pool-a", model="model-a", role="executor",
            ok=True, duration_ms=100, complexity="E3", credit_multiplier=0.0)
        record_dispatch_telemetry(
            self.root, pool="pool-a", model="model-a", role="executor",
            ok=False, timed_out=True, duration_ms=300, complexity="E3", credit_multiplier=1.0)
        record_project_model_cooldown(self.root, "pool-a", "model-a", reason="timeout")

    def tearDown(self):
        self._tmp.cleanup()

    def _run_cli(self, *extra):
        command = [sys.executable, "-B", "-X", "utf8", "-m", "synodx",
                   "analytics", "--project-root", str(self.root), *extra]
        env = dict(os.environ, NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
        return subprocess.run(
            command, cwd=str(_REPO_ROOT), text=True, encoding="utf-8",
            capture_output=True, timeout=60, env=env)

    def test_json_output_includes_analytics_and_cooldowns(self):
        result = self._run_cli("--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["overall"]["attempts"], 2)
        self.assertAlmostEqual(payload["overall"]["timeout_rate"], 0.5)
        self.assertEqual(len(payload["active_cooldowns"]), 1)
        self.assertEqual(payload["active_cooldowns"][0]["pool"], "pool-a")
        self.assertEqual(payload["active_cooldowns"][0]["model_id"], "model-a")

    def test_text_output_and_output_file(self):
        result = self._run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Dispatch Analytics Summary", result.stdout)
        self.assertIn("Active Cooldowns: 1", result.stdout)
        out_path = self.root / "analytics.json"
        written = self._run_cli("--output", str(out_path))
        self.assertEqual(written.returncode, 0, written.stderr)
        data = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(data["overall"]["attempts"], 2)


class CooldownApiAndHtmlTests(unittest.TestCase):
    def setUp(self):
        self._saved = os.environ.get("SYNODX_NO_BROWSER")
        os.environ["SYNODX_NO_BROWSER"] = "1"
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / ".git").mkdir()
        global_path, project_path = self.root / "global.json", self.root / "project.json"
        global_path.write_text(json.dumps({
            "schema": "user-global-config/1",
            "pool_gates": {"pool-a": True},
            "pool_usage_weights": {"pool-a": 1.0},
        }), encoding="utf-8")
        project_path.write_text(json.dumps({
            "schema": "project-coop-config/1",
            "project_id": "proj-ui",
        }), encoding="utf-8")
        self.server, self.session = make_dashboard_server(
            self.root, port=0, global_config_path=global_path,
            project_config_path=project_path, enable_device_pairing=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        record_dispatch_telemetry(
            self.root, pool="pool-a", model="model-a", role="executor",
            ok=False, timed_out=True, duration_ms=500, complexity="E3", credit_multiplier=1.0)
        record_dispatch_telemetry(
            self.root, pool="pool-a", model="model-a", role="executor",
            ok=False, timed_out=True, duration_ms=300, complexity="E3", credit_multiplier=1.0)
        record_dispatch_telemetry(
            self.root, pool="pool-b", model="model-b", role="executor",
            ok=True, duration_ms=50, complexity="E2", credit_multiplier=0.0)
        record_dispatch_telemetry(
            self.root, pool="pool-b", model="model-b", role="executor",
            ok=True, duration_ms=70, complexity="E2", credit_multiplier=0.0)
        record_project_model_cooldown(self.root, "pool-a", "model-a", reason="timeout")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()
        if self._saved is None:
            os.environ.pop("SYNODX_NO_BROWSER", None)
        else:
            os.environ["SYNODX_NO_BROWSER"] = self._saved

    def _request(self, path, body=None, *, session=True):
        headers = {"X-Synodx-Session-Token": self.session} if session else {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = Request(self.base + path, data=data, headers=headers)
        try:
            with _opener().open(req, timeout=30) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def test_summary_exposes_active_cooldowns(self):
        status, summary = self._request("/api/v1/control-center/summary")
        self.assertEqual(status, 200)
        cooldowns = summary["active_cooldowns"]
        self.assertEqual(len(cooldowns), 1)
        self.assertEqual(cooldowns[0]["pool"], "pool-a")
        self.assertEqual(cooldowns[0]["model_id"], "model-a")

    def test_analytics_endpoint_returns_stats_and_recommendations(self):
        status, data = self._request("/api/v1/control-center/analytics?days=30")
        self.assertEqual(status, 200)
        self.assertEqual(data["project_id"], "proj-ui")
        self.assertEqual(data["window_days"], 30)
        self.assertEqual(data["overall"]["attempts"], 4)
        self.assertEqual(len(data["by_pool"]), 2)
        self.assertEqual(len(data["active_cooldowns"]), 1)
        hints = data["recommendations"]["weight_hints"]
        self.assertEqual({hint["pool"] for hint in hints}, {"pool-a", "pool-b"})
        self.assertEqual(len(data["recommendations"]["cooldown_candidates"]), 1)

    def test_cooldown_clear_requires_authorization_and_clears(self):
        status, _ = self._request(
            "/api/v1/control-center/cooldown/clear",
            {"pool": "pool-a", "model": "model-a"}, session=False)
        self.assertEqual(status, 403)
        self.assertIn(("pool-a", "model-a"), load_project_active_cooldowns(self.root))
        status, cleared = self._request(
            "/api/v1/control-center/cooldown/clear",
            {"pool": "pool-a", "model": "model-a"})
        self.assertEqual(status, 200)
        self.assertTrue(cleared["ok"])
        self.assertTrue(cleared["cleared"])
        self.assertEqual(cleared["active_cooldowns"], [])
        self.assertEqual(load_project_active_cooldowns(self.root), {})

    def test_cooldown_clear_validates_body(self):
        status, payload = self._request(
            "/api/v1/control-center/cooldown/clear", {"pool": "", "model": "m"})
        self.assertEqual(status, 400)
        self.assertFalse(payload.get("ok", False))

    def test_dashboard_html_contains_analytics_section(self):
        html = render_dashboard_html(None)
        for marker in ('id="cfg-analytics"', 'id="cc-cooldown-list"',
                       'id="cc-analytics-summary"', 'id="btn-cc-refresh-analytics"',
                       'id="cc-analytics-days"', 'id="cc-analytics-source-kind"',
                       'id="cc-analytics-slice-id"',
                       'data-settings-target="diagnostics"'):
            self.assertIn(marker, html)
        self.assertNotIn('href="#cfg-analytics"', html)
        self.assertIn("冷却避让与任务统计分析", html)
        self.assertEqual(_settings_group_of(html, "cfg-analytics"), "diagnostics")

    def test_control_center_js_cost_report_contract_and_node_check(self):
        js = get_control_center_client_js()
        for marker in (
            "/api/v1/control-center/cost-report", "cc_analytics", "cc_cost_report",
            "__coopCore", "data-analytics-tab", "cc-analytics-days",
            "cc-analytics-source-kind", "cc-analytics-slice-id",
            "free_exec", "paid_exec", "audit",
        ):
            self.assertIn(marker, js)
        if _NODE is None:
            self.skipTest("node runtime is required for control center JS check")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "control_center_ui.js"
            path.write_text(js, encoding="utf-8")
            done = subprocess.run(
                [_NODE, "--check", str(path)], capture_output=True, text=True, timeout=60
            )
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_cost_report_and_analytics_share_filter_params(self):
        status, report = self._request(
            "/api/v1/control-center/cost-report?days=30&source_kind=cli_dispatch")
        self.assertEqual(status, 200)
        self.assertEqual(report["schema"], "execution-cost-report/1")
        self.assertEqual(report["window_days"], 30)
        self.assertEqual(report["source_kind"], "cli_dispatch")
        self.assertEqual(report["record_count"], 4)
        self.assertIn("cost_summary", report)
        for key in ("free_exec", "paid_exec", "audit"):
            self.assertIn(key, report["strata"])
        self.assertIn(report["public_prior"]["status"],
                      ("loaded", "not_configured", "load_error"))
        status, analytics = self._request(
            "/api/v1/control-center/analytics?days=30&source_kind=cli_dispatch")
        self.assertEqual(status, 200)
        self.assertEqual(analytics["window_days"], 30)
        self.assertEqual(analytics["source_kind"], "cli_dispatch")
        self.assertEqual(analytics["overall"]["attempts"], 4)
        self.assertEqual(len(analytics["by_pool"]), 2)
        self.assertIn("public_prior", analytics)
        self.assertIn("token_summary", analytics)


_CONTROL_CENTER_HARNESS = r"""
const __els = {};
function __el(tag) {
  this.tag = String(tag || "div").toLowerCase();
  this.id = ""; this.className = ""; this.value = ""; this.checked = false;
  this.disabled = false; this.hidden = false; this.attrs = {}; this.listeners = {};
  this.children = []; this.parentNode = null; this.style = {}; this._text = ""; this._html = "";
  this.classList = { add: function () {}, remove: function () {}, toggle: function () {}, contains: function () { return false; } };
}
__el.prototype.setAttribute = function (name, value) { this.attrs[name] = String(value); if (name === "id") this.id = String(value); };
__el.prototype.getAttribute = function (name) { return Object.prototype.hasOwnProperty.call(this.attrs, name) ? this.attrs[name] : null; };
__el.prototype.hasAttribute = function (name) { return Object.prototype.hasOwnProperty.call(this.attrs, name); };
__el.prototype.addEventListener = function (type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); };
__el.prototype.closest = function () { return null; };
__el.prototype.querySelector = function () { return null; };
__el.prototype.querySelectorAll = function () { return []; };
__el.prototype.appendChild = function (child) { this.children.push(child); child.parentNode = this; return child; };
__el.prototype.replaceChildren = function () { this.children = []; };
__el.prototype.remove = function () {};
Object.defineProperty(__el.prototype, "textContent", {
  get: function () { return this._text; },
  set: function (v) { this._text = String(v); }
});
Object.defineProperty(__el.prototype, "innerHTML", {
  get: function () { return this._html; },
  set: function (v) { this._html = String(v); this.children = []; }
});
function __node(id) { if (!__els[id]) { const e = new __el("div"); e.id = id; __els[id] = e; } return __els[id]; }
function __text(node) {
  if (!node) return "";
  let out = node._text || node._html || "";
  for (const child of node.children || []) { const t = __text(child); if (t) out += (out ? " | " : "") + t; }
  return out;
}
function __jsonResponse(payload) { return { ok: true, status: 200, json: function () { return Promise.resolve(payload); } }; }
function __errorResponse(status, payload) { return { ok: false, status: status || 500, json: function () { return Promise.resolve(payload || { error: "request_failed" }); } }; }
global.window = global;
global.window.location = { search: "" };
global.window.addEventListener = function () {};
global.window.dispatchEvent = function () {};
global.document = {
  readyState: "complete",
  getElementById: function (id) { return __node(id); },
  querySelector: function () { return null; },
  querySelectorAll: function () { return []; },
  addEventListener: function () {},
  createElement: function (tag) { return new __el(tag); }
};
global.localStorage = { getItem: function () { return ""; } };
global.sessionStorage = { getItem: function () { return ""; } };
const __CONFIG = __CONFIG__;
let __state = { analytics: __CONFIG.analytics, cost: __CONFIG.cost };
let __analyticsCalls = 0, __costCalls = 0;
function __respond(kind) {
  const spec = __state[kind];
  if (spec && spec.mode === "reject") return Promise.reject(new Error(spec.error || "network_error"));
  if (spec && spec.mode === "http") return Promise.resolve(__errorResponse(spec.status || 500, spec.body));
  return Promise.resolve(__jsonResponse(spec && spec.payload ? spec.payload : spec));
}
global.fetch = function (url) {
  const path = String(url);
  if (path.indexOf("/api/v1/control-center/analytics") >= 0) { __analyticsCalls += 1; return __respond("analytics"); }
  if (path.indexOf("/api/v1/control-center/cost-report") >= 0) { __costCalls += 1; return __respond("cost"); }
  if (path.indexOf("/api/v1/control-center/summary") >= 0) return Promise.resolve(__jsonResponse(__CONFIG.summary));
  return Promise.resolve(__jsonResponse({ ok: true }));
};
function __setState(next) { __state = next; }
"""

_CONTROL_CENTER_SCENARIO = r"""
(async function () {
  const waitFor = async (fn, label) => {
    for (let i = 0; i < 300; i += 1) { const v = fn(); if (v) return v; await new Promise((r) => setTimeout(r, 10)); }
    throw new Error("timeout: " + label);
  };
  await waitFor(() => __text(__node("cc-analytics-summary")).length > 0, "analytics render");
  const results = {
    initial: { summary: __text(__node("cc-analytics-summary")), cooldowns: __text(__node("cc-cooldown-list")), analyticsCalls: __analyticsCalls, costCalls: __costCalls }
  };
  if (__CONFIG.clickTab) {
    const event = { target: { closest: (sel) => sel === "[data-analytics-tab]" ? {
      hasAttribute: (n) => n === "data-analytics-tab",
      getAttribute: (n) => n === "data-analytics-tab" ? __CONFIG.clickTab : null
    } : null } };
    (__node("control-center-studio").listeners.click || []).forEach((fn) => fn(event));
    results.afterTab = { summary: __text(__node("cc-analytics-summary")) };
  }
  if (__CONFIG.refresh) {
    __setState(__CONFIG.refresh.state);
    const before = { analyticsCalls: __analyticsCalls, costCalls: __costCalls };
    (__node("btn-cc-refresh-analytics").listeners.click || []).forEach((fn) => fn());
    await waitFor(() => __analyticsCalls > before.analyticsCalls && __costCalls > before.costCalls
      && __text(__node("cc-analytics-summary")).indexOf(__CONFIG.refresh.expect) >= 0, "refresh render");
    results.afterRefresh = {
      summary: __text(__node("cc-analytics-summary")), cooldowns: __text(__node("cc-cooldown-list"))
    };
  }
  console.log(JSON.stringify(results));
})().catch((error) => { console.error(error && error.stack || String(error)); process.exit(1); });
"""

_UI_SUMMARY = {
    "project_id": "proj-ui",
    "project_sha256": "a" * 64,
    "effective_config": {"ranking_preference": "capability_first"},
    "discovery": {"models": [], "pools": []},
}


def _run_control_center(config: dict) -> dict:
    if _NODE is None:
        raise unittest.SkipTest("node runtime is required for control center JS check")
    harness = _CONTROL_CENTER_HARNESS.replace("__CONFIG__", json.dumps(config))
    script = harness + "\n" + get_control_center_client_js() + "\n" + _CONTROL_CENTER_SCENARIO
    with tempfile.TemporaryDirectory() as tmp:
        runner = Path(tmp) / "runner.js"
        runner.write_text(script, encoding="utf-8")
        done = subprocess.run(
            [_NODE, str(runner)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    if done.returncode != 0:
        raise AssertionError(f"node failed ({done.returncode}): {done.stderr}")
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    if not lines:
        raise AssertionError(f"node produced no output: {done.stderr}")
    return json.loads(lines[-1])


class AnalyticsUiNodeRegressionTests(unittest.TestCase):
    """Node render regressions for null-to-zero honesty and viewer redaction."""

    def test_boot_defers_analytics_until_view_config_visible(self):
        scenario = r"""
const out = {};
const jsonResp = (data) => ({ok: true, status: 200, text: async () => JSON.stringify(data), json: async () => data});
handle = (url) => {
  if (url.includes("/api/v1/control-center/analytics")) return jsonResp({
    overall: {attempts: 7, success_rate: 1, timeout_rate: 0, p50_duration_ms: 10, p95_duration_ms: 20},
    by_pool: [], by_model: [], by_role: [], active_cooldowns: [], recommendations: {},
    cost_summary: {known_cost_usd: null},
  });
  if (url.includes("/api/v1/control-center/cost-report")) return jsonResp({
    cost_summary: {total_cost_usd: 1, cost_coverage_ratio: 1}, strata: {}, by_seat: [],
    audit_verdicts: {}, runtime_failures: {total: 0, by_code: {}, timeouts: 0},
    public_prior: {status: "loaded"},
  });
  return null;
};
bootFullPage();
for (let i = 0; i < 20; i += 1) await wait();
const count = (needle) => calls.filter((c) => c.url.includes(needle)).length;
out.boot = {timerId, timeouts: timeouts.length, timers: timers.length};
out.boot.firstKey = window.crypto.randomUUID();
out.before = {analytics: count("/control-center/analytics"), cost: count("/control-center/cost-report")};
window.__coopActivateTab("view-config");
for (let i = 0; i < 20; i += 1) await wait();
out.after = {
  analytics: count("/control-center/analytics"),
  cost: count("/control-center/cost-report"),
  summary: $("cc-analytics-summary").textContent,
};
console.log(JSON.stringify(out));
"""
        out = json.loads(_run_full(scenario))
        self.assertEqual(out["boot"], {
            "timerId": 4, "timeouts": 3, "timers": 1, "firstKey": "k-5"})
        self.assertEqual(out["before"], {"analytics": 0, "cost": 0})
        self.assertEqual(out["after"]["analytics"], 1)
        self.assertEqual(out["after"]["cost"], 1)
        self.assertIn("7 次", out["after"]["summary"])

    def test_bounded_8s_timeout_renders_new_analytics_when_cost_hangs(self):
        scenario = r"""
const jsonResp = (data) => ({ok: true, status: 200, text: async () => JSON.stringify(data), json: async () => data});
const analyticsPayload = (attempts) => ({
  overall: {attempts, success_rate: 1, timeout_rate: 0, p50_duration_ms: 10, p95_duration_ms: 20},
  by_pool: [], by_model: [], by_role: [], active_cooldowns: [], recommendations: {},
  cost_summary: {known_cost_usd: null},
});
const costPayload = {
  cost_summary: {total_cost_usd: 1, cost_coverage_ratio: 1}, strata: {}, by_seat: [],
  audit_verdicts: {}, runtime_failures: {total: 0, by_code: {}, timeouts: 0},
  public_prior: {status: "loaded"},
};
let attempts = 111, costHangs = false;
handle = (url, id, body, init) => {
  if (url.includes("/api/v1/control-center/analytics")) return jsonResp(analyticsPayload(attempts));
  if (url.includes("/api/v1/control-center/cost-report")) {
    if (!costHangs) return jsonResp(costPayload);
    return new Promise((resolve, reject) => {
      const abort = () => reject(Object.assign(new Error("aborted"), {name: "AbortError"}));
      if (init.signal && init.signal.aborted) return abort();
      if (init.signal && init.signal.addEventListener) init.signal.addEventListener("abort", abort);
    });
  }
  return null;
};
bootFullPage();
for (let i = 0; i < 20; i += 1) await wait();
window.__coopActivateTab("view-config");
for (let i = 0; i < 20; i += 1) await wait();
const out = {initial: $("cc-analytics-summary").textContent};
attempts = 222; costHangs = true;
const days = $("cc-analytics-days");
days.value = "7"; days.emit("change");
for (let i = 0; i < 20; i += 1) await wait();
out.beforeFire = $("cc-analytics-summary").textContent;
const active = timeouts.filter((t) => t.active && t.ms === 8000);
out.activeTimeouts = active.length;
active.forEach((t) => t.fn());
for (let i = 0; i < 20; i += 1) await wait();
out.afterFire = $("cc-analytics-summary").textContent;
console.log(JSON.stringify(out));
"""
        out = json.loads(_run_full(scenario))
        self.assertIn("111 次", out["initial"])
        self.assertIn("111 次", out["beforeFire"])
        self.assertNotIn("222 次", out["beforeFire"])
        self.assertGreaterEqual(out["activeTimeouts"], 1)
        self.assertIn("222 次", out["afterFire"])
        self.assertNotIn("111 次", out["afterFire"])
        self.assertIn("成本报告暂不可用", out["afterFire"])

    def test_single_flight_reentry_aborts_previous_requests_by_scope(self):
        scenario = r"""
const jsonResp = (data) => ({ok: true, status: 200, text: async () => JSON.stringify(data), json: async () => data});
handle = (url) => {
  if (url.includes("/api/v1/control-center/analytics")) return jsonResp({
    overall: {attempts: 1, success_rate: 1, timeout_rate: 0, p50_duration_ms: 10, p95_duration_ms: 20},
    by_pool: [], by_model: [], by_role: [], active_cooldowns: [], recommendations: {},
    cost_summary: {known_cost_usd: null},
  });
  if (url.includes("/api/v1/control-center/cost-report")) return jsonResp({
    cost_summary: {total_cost_usd: 1, cost_coverage_ratio: 1}, strata: {}, by_seat: [],
    audit_verdicts: {}, runtime_failures: {total: 0, by_code: {}, timeouts: 0},
    public_prior: {status: "loaded"},
  });
  return null;
};
bootFullPage();
for (let i = 0; i < 20; i += 1) await wait();
window.__coopActivateTab("view-config");
for (let i = 0; i < 20; i += 1) await wait();
const baseCalls = calls.length;
const orig = window.__coopCore.requestJson, seen = [];
window.__coopCore.requestJson = function (method, url, opts) {
  seen.push({url: String(url), scopeKey: opts && opts.scopeKey, hasSignal: !!(opts && opts.signal)});
  return orig.call(this, method, url, opts);
};
const btn = $("btn-cc-refresh-analytics");
btn.emit("click"); btn.emit("click");
for (let i = 0; i < 20; i += 1) await wait();
const fresh = calls.slice(baseCalls);
const signals = (needle) => fresh.filter((c) => c.url.includes(needle)).map((c) => c.signal);
const a = signals("/control-center/analytics"), c = signals("/control-center/cost-report");
const analyticsSeen = seen.filter((s) => s.url.includes("/control-center/analytics"));
const costSeen = seen.filter((s) => s.url.includes("/control-center/cost-report"));
console.log(JSON.stringify({
  seenCount: seen.length,
  noExternalSignal: seen.every((s) => s.hasSignal === false),
  scopeKeys: {analytics: analyticsSeen.map((s) => s.scopeKey), cost: costSeen.map((s) => s.scopeKey)},
  analytics: {count: a.length, firstAborted: !!(a[0] && a[0].aborted), secondAborted: !!(a[1] && a[1].aborted), distinct: !!(a[0] && a[1] && a[0] !== a[1])},
  cost: {count: c.length, firstAborted: !!(c[0] && c[0].aborted), secondAborted: !!(c[1] && c[1].aborted), distinct: !!(c[0] && c[1] && c[0] !== c[1])},
}));
"""
        out = json.loads(_run_full(scenario))
        self.assertEqual(out["seenCount"], 4)
        self.assertTrue(out["noExternalSignal"])
        self.assertEqual(out["scopeKeys"], {
            "analytics": ["cc_analytics", "cc_analytics"],
            "cost": ["cc_cost_report", "cc_cost_report"],
        })
        for key in ("analytics", "cost"):
            self.assertEqual(out[key]["count"], 2)
            self.assertTrue(out[key]["firstAborted"])
            self.assertFalse(out[key]["secondAborted"])
            self.assertTrue(out[key]["distinct"])

    def test_node_unknown_cost_null_never_renders_zero_and_real_zero_kept(self):
        analytics = {
            "overall": {"attempts": 2, "success_rate": None, "timeout_rate": None,
                        "p50_duration_ms": 100, "p95_duration_ms": 100},
            "by_pool": [{"pool": "pool-a", "attempts": 1, "success_rate": None,
                         "timeout_rate": None, "p50_duration_ms": 100, "p95_duration_ms": 100}],
            "by_model": [], "by_role": [], "active_cooldowns": [], "recommendations": {},
            "cost_summary": {"known_cost_usd": None},
        }
        cost = {
            "cost_summary": {"total_cost_usd": None, "cost_coverage_ratio": None},
            "strata": {"free_exec": {"calls": 1, "target_share": {"pool-a": 1.0},
                                     "actual_share": {"pool-a": 1.0}, "drift_delta": 0.0,
                                     "weight_drift_alert": False}},
            "by_seat": [
                {"pool": "pool-a", "model": "m-null", "role": "executor", "calls": 1,
                 "ok_rate": None, "timeout_rate": None, "avg_duration_ms": 100, "cost_usd": None},
                {"pool": "pool-b", "model": "m-zero", "role": "executor", "calls": 1,
                 "ok_rate": 1, "timeout_rate": 1, "avg_duration_ms": 100, "cost_usd": 0},
            ],
            "audit_verdicts": {"PASS": 1},
            "runtime_failures": {"total": 0, "by_code": {}, "timeouts": 0},
        }
        result = _run_control_center({
            "summary": _UI_SUMMARY, "analytics": analytics, "cost": cost, "clickTab": "seat"})
        text = result["initial"]["summary"] + " | " + result["afterTab"]["summary"]
        self.assertIn("估算成本 USD | unknown", result["initial"]["summary"])
        self.assertIn("m-null", text)
        self.assertIn("m-zero", text)
        self.assertEqual(text.count("$0.0000"), 1, text)
        self.assertNotIn(" | 0.0%", text)

    def test_node_viewer_redacted_uses_seat_count_and_never_failure_none(self):
        analytics = {
            "redacted": True, "viewer": True, "overall": {"attempts": 4},
            "by_pool": [], "by_model": [], "by_role": [], "active_cooldowns": [],
            "recommendations": {}, "cost_summary": {"redacted": True},
            "token_summary": {"redacted": True},
        }
        cost = {
            "redacted": True, "viewer": True, "seat_count": 2, "by_seat": [],
            "strata": {"free_exec": {"calls": 1, "weight_drift_alert": False}},
            "cost_summary": {"redacted": True},
            "audit_verdicts": {"PASS": 1}, "audit_rejections": 0,
            "runtime_failures": {"total": 1, "timeouts": 1},
            "public_prior": {"status": "loaded"},
        }
        result = _run_control_center({"summary": _UI_SUMMARY, "analytics": analytics, "cost": cost})
        text = result["initial"]["summary"]
        self.assertIn("席位 2", text)
        self.assertIn("[redacted]", text)
        self.assertNotIn("席位 0", text)
        self.assertIn("失败码：[redacted]", text)
        self.assertNotIn("失败码：无", text)
        self.assertIn("目标占比：[redacted]", text)
        self.assertIn("实际占比：[redacted]", text)
        self.assertNotIn("平均 credit", text)
        self.assertNotIn("pool", text.lower())

    def test_node_analytics_and_cost_failures_render_independently(self):
        active = [{"pool": "pool-a", "model_id": "model-a", "cooldown_reason": "timeout",
                   "remaining_sec": 30, "consecutive_failures": 2}]
        analytics_ok = {
            "overall": {"attempts": 4, "success_rate": 0.5, "timeout_rate": 0.25,
                        "p50_duration_ms": 100, "p95_duration_ms": 200},
            "by_pool": [], "by_model": [], "by_role": [], "active_cooldowns": active,
            "recommendations": {}, "cost_summary": {"known_cost_usd": None},
        }
        cost_ok = {
            "cost_summary": {"total_cost_usd": 12.3457, "cost_coverage_ratio": 1.0},
            "token_summary": {"tokens": {"total_tokens": 123}},
            "strata": {"free_exec": {"calls": 1, "target_share": {"pool-a": 1.0},
                                     "actual_share": {"pool-a": 1.0}, "drift_delta": 0.0,
                                     "weight_drift_alert": False}},
            "by_seat": [{"pool": "pool-a", "model": "m", "role": "executor",
                         "calls": 1, "ok_rate": 1, "cost_usd": 1.0}],
            "audit_verdicts": {"PASS": 1}, "runtime_failures": {"total": 0, "by_code": {}, "timeouts": 0},
            "public_prior": {"status": "loaded"},
        }
        fail_analytics = {"mode": "http", "status": 500, "body": {"error": "analytics_down"}}
        result = _run_control_center({
            "summary": _UI_SUMMARY, "analytics": analytics_ok, "cost": cost_ok,
            "refresh": {"state": {"analytics": fail_analytics, "cost": cost_ok},
                        "expect": "派发统计暂不可用"},
        })
        self.assertIn("pool-a / model-a", result["initial"]["cooldowns"])
        after = result["afterRefresh"]
        self.assertIn("派发统计暂不可用", after["summary"])
        self.assertIn("$12.3457", after["summary"])
        self.assertIn("free_exec", after["summary"])
        self.assertIn("审计结论", after["summary"])
        self.assertNotIn("总派发", after["summary"])
        self.assertNotIn("窗口内暂无记录", after["summary"])
        self.assertIn("当前无活跃冷却模型", after["cooldowns"])
        self.assertNotIn("pool-a / model-a", after["cooldowns"])
        fail_cost = {"mode": "http", "status": 503, "body": {"error": "cost_down"}}
        result_b = _run_control_center({
            "summary": _UI_SUMMARY, "analytics": analytics_ok, "cost": fail_cost})
        text = result_b["initial"]["summary"]
        self.assertIn("总派发", text)
        self.assertIn("4 次", text)
        self.assertIn("成本报告暂不可用", text)
        self.assertNotIn("$0.0000", text)
        self.assertIn("pool-a / model-a", result_b["initial"]["cooldowns"])

    def test_node_model_profile_labels_and_strata_share_fields(self):
        analytics = {
            "overall": {"attempts": 3}, "active_cooldowns": [], "recommendations": {},
            "by_pool": [], "by_role": [],
            "by_model": [
                {"pool": "pool-a", "model": "same", "profile_id": "pool-a:same",
                 "attempts": 2, "success_rate": 1, "timeout_rate": 0},
                {"pool": "pool-b", "model": "same", "attempts": 1,
                 "success_rate": 1, "timeout_rate": 0},
            ],
        }
        cost = {
            "cost_summary": {"total_cost_usd": 0, "cost_coverage_ratio": 1.0},
            "strata": {"free_exec": {"calls": 2, "target_share": {"pool-a": 0.75},
                                     "actual_share": {"pool-a": 0.5}, "drift_delta": 0.25,
                                     "weight_drift_alert": True, "attribution": "weight_drift"}},
            "by_seat": [], "audit_verdicts": {}, "runtime_failures": {"total": 0, "by_code": {}},
        }
        result = _run_control_center({
            "summary": _UI_SUMMARY, "analytics": analytics, "cost": cost, "clickTab": "model"})
        model_text = result["afterTab"]["summary"]
        self.assertIn("pool-a:same", model_text)
        self.assertIn("pool-b:same", model_text)
        initial = result["initial"]["summary"]
        self.assertIn("目标占比：pool-a 75.0%", initial)
        self.assertIn("实际占比：pool-a 50.0%", initial)
        self.assertIn("漂移 delta：0.25", initial)
        self.assertNotIn("平均 credit", initial)
        self.assertIn("$0.0000", initial)


_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})


class _SettingsGroupParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.groups: dict[str, str] = {}
        self._stack: list[tuple[str, str | None]] = []

    def handle_starttag(self, tag, attrs) -> None:
        attr_map = {key: "" if val is None else val for key, val in attrs}
        classes = set(attr_map.get("class", "").split())
        group = attr_map.get("data-settings-group") if "settings-pane" in classes else None
        current = group or next((g for _tag, g in reversed(self._stack) if g), None)
        if "id" in attr_map and current is not None:
            self.groups[attr_map["id"]] = current
        if tag not in _VOID_TAGS:
            self._stack.append((tag, group))

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID_TAGS:
            return
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] == tag:
                del self._stack[index:]
                return


def _settings_group_of(html: str, dom_id: str) -> str | None:
    parser = _SettingsGroupParser()
    parser.feed(html)
    return parser.groups.get(dom_id)


if __name__ == "__main__":
    unittest.main()