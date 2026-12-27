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

from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.storage.analytics.dispatch_analytics import record_dispatch_telemetry
from synodx.storage.ledgers.store_project_capability_matrix import load_project_active_cooldowns, record_project_model_cooldown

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




_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})




def _settings_group_of(html: str, dom_id: str) -> str | None:
    parser = _SettingsGroupParser()
    parser.feed(html)
    return parser.groups.get(dom_id)


if __name__ == "__main__":
    unittest.main()