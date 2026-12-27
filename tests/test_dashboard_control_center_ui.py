"""Control center panel markup and live model-policy routes."""
import json
import os
import shutil
import subprocess
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from synodx.dashboard_control_center_ui import get_control_center_client_js, get_control_center_css
from synodx.dashboard_server import make_dashboard_server
from synodx.dashboard_ui_assets import render_dashboard_html
from synodx.dashboard_control_center_layout import RUNTIME_CONTROLS_JS
from synodx.dashboard_swimlane_client import _CLIENT_UI
from synodx.layered_config_manager import apply_config_patch, preview_config_patch

_IDS = (
    "control-center-studio", "btn-run-discovery-scan", "discovered-models-body",
    "cc-onboard-path", "cfg-include-models", "cfg-exclude-models",
    "cfg-pool-preferred-models", "cfg-role-model-bindings",
    "btn-model-policy-preview", "btn-model-policy-apply", "btn-model-policy-save",
)


class ControlCenterUiTests(unittest.TestCase):
    def test_rendered_panel_contains_control_ids(self):
        html = render_dashboard_html("session", "sample-repo")
        for item in _IDS:
            self.assertIn('id="%s"' % item, html)
        for item in (
            'aria-label="Unified Discovery, Onboard and Model Control"', "扫描模型",
            ">设置与互联<", "模型源池", "全局模型策略", "运行参数", ">高级<",
            'class="pool-grid"', ".pool-card", "min-height: 40px", "flex-wrap: wrap",
            "overflow-wrap: anywhere", '<details class="cfg-card">', ">流程与方案<",
            'id="archify-external-link"', ">手机同步<", "820px", "function esc(",
            "/api/v1/control-center/summary", "/api/v1/discover/scan",
            "/api/v1/projects/onboard", "/api/v1/config/preview", "/api/v1/config/apply",
            "切换主题", "文档审计", "开放源池", "工作流阶段", "看门狗退出", "跨泳道转换", "digest-badge", 'data-pool-default="1"', "probe-badge", "实时探测", "探测失败", "工具默认", "cc-auto-probe", "探测中",
        ):
            self.assertIn(item, html)
        pane = html.split('id="view-config"', 1)[1].split('id="view-mobile"', 1)[0]
        self.assertEqual(pane.count('<details class="cfg-card">'), 3)
        self.assertNotIn("Pool Gates", pane)
        self.assertNotIn('id="pools"', pane)

    def setUp(self):
        self._saved = os.environ.get("SYNODX_NO_BROWSER")
        os.environ["SYNODX_NO_BROWSER"] = "1"
        self.temp = TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.root = Path(self.temp.name)
        self.global_path = self.root / "global.json"
        self.project_path = self.root / "project.json"
        self.registry_path = self.root / "registry.json"
        self.global_path.write_text(json.dumps({
            "pool_usage_weights": {"pool-alpha": 1.0}, "pool_gates": {"pool-alpha": True},
        }), encoding="utf-8")
        self.server, self.token = make_dashboard_server(
            self.root, port=0, global_config_path=self.global_path,
            project_config_path=self.project_path, session_token="test-session",
            registry_path=self.registry_path)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%s" % self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temp.cleanup()
        if self._saved is None:
            os.environ.pop("SYNODX_NO_BROWSER", None)
            return
        os.environ["SYNODX_NO_BROWSER"] = self._saved

    def _request(self, path, body=None, token=None):
        headers, data = {}, None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["X-Synodx-Session-Token"] = token
        request = Request(self.base + path, data=data, headers=headers)
        try:
            with urlopen(request, timeout=30) as response:
                return response.status, response.read().decode("utf-8")
        except HTTPError as error:
            return error.code, error.read().decode("utf-8")

    def _policy_patch(self):
        return {
            "ranking_preference": "cost_first",
            "allowed_model_sources": ["official", "custom"],
            "include_models": ["model-a", "model-b"],
            "exclude_models": ["model-x"],
            "pool_include_models": {"pool-alpha": ["model-a", "model-b"]},
            "pool_exclude_models": {"pool-beta": ["model-x"]},
            "pool_preferred_models": {"pool-alpha": ["model-a"]},
            "role_model_bindings": {"EXEC-E1": "model-a"},
        }

    def _assert_controls(self, effective):
        self.assertEqual(effective["include_models"], ["model-a", "model-b"])
        self.assertEqual(effective["exclude_models"], ["model-x"])
        preferred = effective["pool_preferred_models"]
        self.assertEqual(preferred, {"pool-alpha": ["model-a"]})
        self.assertEqual(effective["pool_include_models"], {"pool-alpha": ["model-a", "model-b"]})
        self.assertEqual(effective["pool_exclude_models"], {"pool-beta": ["model-x"]})
        self.assertEqual(effective["role_model_bindings"], {"EXEC-E1": "model-a"})
        self.assertEqual(effective["ranking_preference"], "cost_first")

    def test_summary_and_discovery_scan(self):
        self.assertEqual(self.server.coop_state["discovery_scan_cache"], {})
        self.assertIsNone(self.server.coop_state["discovery_scanner"])
        self.assertIs(self.server.state, self.server.coop_state)
        status, raw = self._request("/api/v1/control-center/summary")
        summary = json.loads(raw)
        self.assertEqual(status, 200)
        self.assertEqual(summary["schema"], "unified-control-center-summary/1")
        self.assertIn("project_sha256", summary)
        self.assertIn("global_sha256", summary)
        self.assertIn("include_models", summary["effective_config"])
        status, raw = self._request("/api/v1/discover/scan", {}, self.token)
        scanned = json.loads(raw)
        self.assertEqual(status, 200)
        self.assertIn("models", scanned)
        self.assertIn("pools", scanned)
        self.assertTrue(self.server.coop_state["discovery_scan_cache"])

    def test_onboard_registers_project(self):
        repo = self.root / "external-repo"
        repo.mkdir()
        (repo / "README.md").write_text("# external\n", encoding="utf-8")
        status, raw = self._request("/api/v1/projects/onboard", {
            "target_root": str(repo), "mode": "observe"}, self.token)
        payload = json.loads(raw)
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        ids = [item["project_id"] for item in payload["projects"]]
        self.assertIn(repo.name, ids)

    def test_preview_apply_persists_model_controls(self):
        patch = self._policy_patch()
        status, raw = self._request("/api/v1/config/preview", {
            "patch": patch, "target_scope": "project"}, self.token)
        preview = json.loads(raw)
        self.assertEqual(status, 200)
        self._assert_controls(preview["next_effective"])
        status, raw = self._request("/api/v1/config/apply", {
            "patch": patch, "target_scope": "project",
            "expected_sha256": preview["base_sha256"]}, self.token)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["applied"])
        saved = json.loads(self.project_path.read_text(encoding="utf-8"))
        self._assert_controls(saved)
        status, raw = self._request("/api/v1/control-center/summary")
        self.assertEqual(status, 200)
        self._assert_controls(json.loads(raw)["effective_config"])

    def test_combined_pool_gate_weight_acl_persists(self):
        patch = {
            "pool_gates": {"pool-alpha": False, "pool-beta": True},
            "pool_usage_weights": {"pool-alpha": 2.5, "pool-beta": 0.25},
            "pool_include_models": {"pool-alpha": ["model-a"]},
            "pool_exclude_models": {"pool-beta": ["model-x"]},
        }
        status, raw = self._request("/api/v1/config/preview", {"patch": patch, "target_scope": "project"}, self.token)
        preview = json.loads(raw)
        self.assertEqual(status, 200)
        nxt = preview["next_effective"]
        self.assertFalse(nxt["pool_gates"]["pool-alpha"]["enabled"])
        self.assertTrue(nxt["pool_gates"]["pool-beta"]["enabled"])
        self.assertEqual(nxt["pool_usage_weights"]["pool-alpha"], 2.5)
        self.assertEqual(nxt["pool_usage_weights"]["pool-beta"], 0.25)
        self.assertEqual(nxt["pool_include_models"]["pool-alpha"], ["model-a"])
        self.assertEqual(nxt["pool_exclude_models"]["pool-beta"], ["model-x"])
        status, raw = self._request("/api/v1/config/apply", {"patch": patch, "target_scope": "project", "expected_sha256": preview["base_sha256"]}, self.token)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["applied"])
        status, raw = self._request("/api/v1/control-center/summary")
        saved = json.loads(raw)["effective_config"]
        self.assertEqual(status, 200)
        self.assertFalse(saved["pool_gates"]["pool-alpha"]["enabled"])
        self.assertEqual(saved["pool_usage_weights"]["pool-beta"], 0.25)
        self.assertEqual(saved["pool_include_models"]["pool-alpha"], ["model-a"])
        self.assertEqual(saved["pool_exclude_models"]["pool-beta"], ["model-x"])


class ControlCenterScriptTests(unittest.TestCase):
    def test_client_js_preserves_null_sha_and_passes_node_check(self):
        script = get_control_center_client_js()
        html = render_dashboard_html("session", "sample-repo")
        for item in (
            "const digests = {project: null, global: null}", "let previewSha = undefined",
            "summary.project_sha256 === undefined ? null : summary.project_sha256",
            "summary.global_sha256 === undefined ? null : summary.global_sha256",
            'Object.prototype.hasOwnProperty.call(result, "base_sha256")',
            "previewSha === undefined ? digests[scope] : previewSha",
            "window.location.search", "project-switcher", "pool_include_models",
            "pool_exclude_models", 'data-acl="include"', 'data-acl="exclude"',
            'data-acl="prefer"', "data-pool-gate", "data-pool-weight", "pool_gates",
            "pool_usage_weights", 'credentials: "same-origin"', "coop:config-applied",
            'data-pool-default="1"', 'data-model-enabled="1"', 'data-pool-add="1"', "cc-pool-model-matrix", 'id="cc-pool-model-matrix"',
            'id="btn-model-policy-save"', "黑白名单", 'class="pool-card',
            "已启用", "已停用", "weight-meter", 'class="switch"',
        ):
            self.assertIn(item, script + "\n" + html)
        self.assertNotIn('project_sha256 || ""', script)
        self.assertNotIn("project_sha256 || ''", script)
        self.assertNotIn("base_sha256 || ", script)
        self.assertIn('id="btn-model-policy-apply" type="button" disabled', html)
        node = shutil.which("node")
        self.assertTrue(node)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "client.js"
        path.write_text(script, encoding="utf-8")
        done = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_matrix_full_width_and_per_pool_model_chips(self):
        css, script = get_control_center_css(), get_control_center_client_js()
        self.assertIn(".pool-grid", css)
        self.assertIn("minmax(320px, 1fr)", css)
        self.assertIn(".pool-card", css)
        self.assertIn(".default-pill", css); self.assertIn("max-width: 9ch", css); self.assertNotIn("data-acl-toggle", script)
        row = script[script.index("function modelNames"):script.index("function renderMatrix")]
        render = script[script.index("function renderMatrix"):script.index("function renderModels")]
        self.assertIn('byId("cc-pool-model-matrix")', render)
        self.assertIn("matrixRow", render)
        for item in (
            'class="pool-card', 'class="switch"', 'data-pool-default="1"', 'type="checkbox"',
            'data-model-enabled="1"', 'data-pool-add="1"', 'data-pool-add-btn="1"', "默认模型",
            "data-pool=", "data-model=", "可用", "已启用", "已停用", "高级·白名单", "高级·黑名单", "高级·优先顺序",
            'data-pool-gate="1"', 'data-pool-weight="1"', 'data-acl="include"',
            'data-acl="exclude"', 'data-acl="prefer"', "暂无已发现模型", "添加模型 / 高级名单", "模型 · 选择默认模型，关闭开关即停用该模型", "未指定默认模型（按全局排序自动选择）",
        ):
            self.assertIn(item, row)


class PoolAclClearNullTests(unittest.TestCase):
    def setUp(self):
        self._temp = TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.root = Path(self._temp.name)
        self.global_path = self.root / "global.json"
        self.project_path = self.root / "project.json"

    def tearDown(self):
        self._temp.cleanup()

    def _paths(self):
        return {"global_config_path": self.global_path, "project_config_path": self.project_path}

    def test_none_clears_saved_pool_key_and_read_acl_emits_null(self):
        paths = self._paths()
        seed = {
            "pool_include_models": {"pool-alpha": ["model-a"], "pool-keep": ["model-b"]},
            "pool_exclude_models": {"pool-alpha": ["model-x"], "pool-keep": ["model-y"]},
            "pool_preferred_models": {"pool-alpha": ["model-a"], "pool-keep": ["model-b"]},
        }
        preview = preview_config_patch(self.root, seed, target_scope="project", **paths)
        apply_config_patch(
            self.root, seed, target_scope="project", expected_sha256=preview["base_sha256"], **paths)
        cleared = {
            "pool_include_models": {"pool-alpha": None},
            "pool_exclude_models": {"pool-alpha": None},
            "pool_preferred_models": {"pool-alpha": None},
        }
        preview = preview_config_patch(self.root, cleared, target_scope="project", **paths)
        nxt = preview["next_effective"]
        self.assertEqual(nxt["pool_include_models"], {"pool-keep": ["model-b"]})
        self.assertEqual(nxt["pool_exclude_models"], {"pool-keep": ["model-y"]})
        self.assertEqual(nxt["pool_preferred_models"], {"pool-keep": ["model-b"]})
        applied = apply_config_patch(
            self.root, cleared, target_scope="project", expected_sha256=preview["base_sha256"], **paths)
        saved = json.loads(self.project_path.read_text(encoding="utf-8"))
        self.assertNotIn("pool-alpha", saved["pool_include_models"])
        self.assertEqual(saved["pool_include_models"]["pool-keep"], ["model-b"])
        self.assertNotIn("pool-alpha", saved["pool_exclude_models"])
        self.assertEqual(saved["pool_exclude_models"]["pool-keep"], ["model-y"])
        self.assertNotIn("pool-alpha", saved["pool_preferred_models"])
        effective = applied["effective_config"]["effective"]
        self.assertEqual(effective["pool_include_models"], {"pool-keep": ["model-b"]})
        self.assertEqual(effective["pool_exclude_models"], {"pool-keep": ["model-y"]})
        script = get_control_center_client_js()
        body = script[script.index("function readAcl(kind)"):script.index("function sourceValue")]
        self.assertIn("list.length ? list : null", body)
        self.assertIn("list.length ? list : null", render_dashboard_html("session", "sample-repo"))
        self.assertIn("renderMatrix(); setApplyEnabled(false)", script)
        matrix = script[script.index("function onMatrixInput"):script.index("function readAcl")]
        self.assertIn("setApplyEnabled(false)", matrix)


_CC_NODE_HARNESS = r"""
const vm = require("node:vm"), assert = require("node:assert/strict");
const wait = () => new Promise(r => setImmediate(r));
const settle = async (n = 8) => { for (let i = 0; i < n; i += 1) await wait(); };
const nodes = {}, winListeners = {}, docListeners = {};
let fetchHandler = () => null;
function matchesSel(el, sel) {
  if (!el || !sel) return false;
  return sel.split(",").map(s => s.trim()).some(part => {
    const tokens = part.split(/\s+/);
    const leaf = tokens[tokens.length - 1];
    const okLeaf = (() => {
      if (leaf.startsWith("#")) return el.id === leaf.slice(1);
      if (leaf.startsWith(".")) return el.classList.contains(leaf.slice(1));
      const m = leaf.match(/^\[([^=\]]+)(?:="([^"]*)")?\]$/);
      if (m) return m[2] === undefined ? el.hasAttribute(m[1]) : el.getAttribute(m[1]) === m[2];
      return el.tagName === leaf.toUpperCase();
    })();
    if (!okLeaf) return false;
    if (tokens.length === 1) return true;
    let cur = el.parentNode;
    const ancestor = tokens.slice(0, -1).join(" ");
    while (cur) { if (matchesSel(cur, ancestor)) return true; cur = cur.parentNode; }
    return false;
  });
}
function collectAll(root, sel, out = []) {
  for (const ch of root.children || []) {
    if (matchesSel(ch, sel)) out.push(ch);
    collectAll(ch, sel, out);
  }
  return out;
}
function serializeNode(el) {
  const attrs = Object.entries(el._attrs).map(([k, v]) => ` ${k}="${String(v)}"`).join("");
  const inner = el._rawHtml !== null ? el._rawHtml
    : (el.children.length ? el.children.map(serializeNode).join("") : el._text);
  return `<${el.tagName.toLowerCase()}${attrs}>${inner}</${el.tagName.toLowerCase()}>`;
}
function allText(el) {
  if (el._rawHtml !== null) return el._rawHtml;
  if (el.children.length) return el.children.map(allText).join(" ");
  return el._text;
}
function makeEl(tag, id = "") {
  const listeners = {}, classes = new Set(), attrs = {};
  const el = {
    tagName: String(tag || "div").toUpperCase(), id, _attrs: attrs, _text: "", _rawHtml: null,
    children: [], parentNode: null, value: "", checked: false, disabled: false, hidden: false,
    style: {}, dataset: {},
    get className() { return [...classes].join(" "); },
    set className(v) { classes.clear(); String(v || "").split(/\s+/).filter(Boolean).forEach(c => classes.add(c)); },
    get textContent() { return allText(el); },
    set textContent(v) { el._text = String(v ?? ""); el._rawHtml = null; el.children = []; },
    get innerHTML() { return el._rawHtml !== null ? el._rawHtml : el.children.map(serializeNode).join(""); },
    set innerHTML(v) { el._rawHtml = String(v ?? ""); el._text = ""; el.children = []; },
    get childNodes() { return el.children; },
    classList: {
      contains: c => classes.has(c), add: (...cs) => cs.forEach(c => c && classes.add(c)),
      remove: (...cs) => cs.forEach(c => classes.delete(c)),
      toggle(c, f) { const on = f === undefined ? !classes.has(c) : !!f; on ? classes.add(c) : classes.delete(c); return on; }
    },
    setAttribute(k, v) { attrs[k] = String(v); if (k === "id") el.id = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k); },
    removeAttribute(k) { delete attrs[k]; },
    appendChild(child) { child.parentNode = el; el._rawHtml = null; el.children.push(child); return child; },
    replaceChildren(...items) { el._rawHtml = null; el._text = ""; el.children = []; items.forEach(i => el.appendChild(i)); },
    closest(sel) { let cur = el; while (cur) { if (matchesSel(cur, sel)) return cur; cur = cur.parentNode; } return null; },
    querySelectorAll(sel) { return collectAll(el, sel, []); },
    querySelector(sel) { return collectAll(el, sel, [])[0] || null; },
    addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
    dispatchEvent(ev) {
      ev.target = ev.target || el;
      ev.preventDefault = ev.preventDefault || (() => {});
      let cur = el;
      while (cur) { for (const fn of (cur._listeners[ev.type] || [])) fn(ev); cur = cur.parentNode; }
      return true;
    },
    click() { el.dispatchEvent({ type: "click", target: el }); },
    _listeners: listeners
  };
  return el;
}
const rootDoc = makeEl("body", "body");
const $ = id => {
  if (!nodes[id]) { nodes[id] = makeEl("div", id); rootDoc.appendChild(nodes[id]); }
  return nodes[id];
};
const studio = $("control-center-studio");
for (const cid of ["cc-analytics-summary", "cc-cooldown-list", "btn-cc-refresh-analytics",
                   "cc-analytics-days", "cc-analytics-source-kind", "cc-analytics-slice-id",
                   "cc-scan-status", "cc-pool-model-matrix", "cc-pool-tabs", "discovered-models-body"]) {
  const n = makeEl(cid.startsWith("btn-") ? "button" : "div", cid);
  nodes[cid] = n; studio.appendChild(n);
}
$("cc-analytics-days").value = "30";
$("cc-analytics-source-kind").value = "all";
$("project-switcher").value = "proj-cc";
const document = {
  readyState: "complete", body: rootDoc,
  getElementById: id => nodes[id] || null,
  createElement: tag => makeEl(tag, ""),
  querySelector: sel => sel.startsWith("meta") ? null : rootDoc.querySelector(sel),
  querySelectorAll: sel => rootDoc.querySelectorAll(sel),
  addEventListener(t, fn) { (docListeners[t] = docListeners[t] || []).push(fn); },
  removeEventListener() {}
};
class CustomEvent { constructor(type, opts) { this.type = type; this.detail = opts && opts.detail; } }
class Event { constructor(type) { this.type = type; } }
const window = {
  document, CustomEvent, Event, URLSearchParams,
  location: { search: "?project=proj-cc", pathname: "/", hash: "" },
  localStorage: { getItem: () => "", setItem() {}, removeItem() {} },
  sessionStorage: { getItem: () => "", setItem() {}, removeItem() {} },
  setInterval: () => 1, clearInterval() {}, setTimeout: () => 1, clearTimeout() {},
  addEventListener(t, fn) { (winListeners[t] = winListeners[t] || []).push(fn); },
  removeEventListener(t, fn) { winListeners[t] = (winListeners[t] || []).filter(f => f !== fn); },
  dispatchEvent(ev) { for (const fn of winListeners[ev.type] || []) fn(ev); return true; }
};
window.window = window;
const okJson = (data, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => data });
window.fetch = async (url, init) => {
  const out = fetchHandler(String(url), init || {});
  if (out) return out;
  if (String(url).includes("/control-center/summary")) {
    return okJson({ project_id: "proj-cc", project_sha256: "a".repeat(64), global_sha256: null,
      effective_config: { ranking_preference: "capability_first" }, discovery: { models: [], pools: [], probes: {} } });
  }
  return okJson({ error: "unhandled" }, 500);
};
function kpiMap() {
  const map = {};
  for (const row of $("cc-analytics-summary").querySelectorAll(".analytics-kpi")) {
    const lbl = row.children[0]?.textContent || "";
    const val = row.children[1]?.textContent || "";
    map[lbl] = val;
  }
  return map;
}
const boot = () => vm.runInNewContext(script, window);
"""

_CC_KPI_AND_DEGRADED_SCENARIO = r"""
let analyticsResp = null, costResp = null;
fetchHandler = (url) => {
  if (url.includes("/control-center/analytics")) return analyticsResp();
  if (url.includes("/control-center/cost-report")) return costResp();
  return null;
};
analyticsResp = () => okJson({
  overall: { attempts: 4, success_rate: 0.75, timeout_rate: 0.0, p50_duration_ms: 100, p95_duration_ms: 200 },
  token_summary: { tokens: { total_tokens: 9876 } },
  cost_breakdown: {
    priced_count: 1, free_tier_count: 1, total_tokens_unsplit_count: 1, unknown_count: 1,
    known_cost_usd: 0, cost_coverage_ratio: 0.88,
    credit_known_count: 2, total_count: 4, known_credit_units: 0
  },
  cost_summary: { cost_coverage_ratio: 0.25 }
});
costResp = () => okJson({
  token_summary: { tokens: { total_tokens: 1111 } },
  cost_summary: { cost_coverage_ratio: 0.5, total_cost_usd: 0 },
  strata: {}
});
boot(); await settle();
let kpis = kpiMap();
assert.doesNotMatch(kpis["估算成本 USD"], /\$0\.00/);
assert.match(kpis["估算成本 USD"], /部分覆盖/);
assert.equal(kpis["成本覆盖度"], "88%");
assert.equal(kpis["Token 汇总"], "9876");
assert.equal(kpis["相对倍率覆盖"], "0x（零积分）（2/4）");
assert.doesNotMatch(kpis["相对倍率覆盖"], /免费/);
// Degraded path: analytics fails, cost-report succeeds
analyticsResp = () => okJson({ error: "analytics_down" }, 503);
const runDegraded = async (costSummary) => {
  costResp = () => okJson({ cost_summary: costSummary, strata: {} });
  $("btn-cc-refresh-analytics").click();
  await settle();
  return kpiMap()["估算成本 USD"];
};
assert.equal(await runDegraded({ total_calls: 1, cost_coverage_ratio: 1.0, unknown_cost_calls: 1, total_cost_usd: 12.3457 }), "$12.3457");
for (const amt of [0, 0.00001, 0.0012, 0.01]) {
  const val = await runDegraded({ total_calls: 2, cost_coverage_ratio: 0.5, total_cost_usd: amt });
  assert.doesNotMatch(val, /\$0\.00/, "partial degraded must not show $0.00 for " + amt);
  assert.match(val, /部分覆盖/);
}
const b1 = await runDegraded({ total_calls: 19999, cost_coverage_ratio: 0.9999, total_cost_usd: 0 });
assert.doesNotMatch(b1, /\$0\.00/); assert.match(b1, /部分覆盖/);
assert.equal(await runDegraded({ total_calls: 19999, cost_coverage_ratio: 1.0, total_cost_usd: 3.5 }), "$3.5000");
for (const bigCalls of [20000, 20001]) {
  const val = await runDegraded({ total_calls: bigCalls, cost_coverage_ratio: 1.0, total_cost_usd: 0 });
  assert.equal(val, "unknown", "total_calls=" + bigCalls + " must conservatively return unknown");
  assert.doesNotMatch(val, /\$0\.0000/);
}
for (const badCalls of [1.5, 0, -1]) {
  assert.equal(await runDegraded({ total_calls: badCalls, cost_coverage_ratio: 1.0, total_cost_usd: 1.0 }), "unknown");
}
assert.equal(await runDegraded({ total_calls: 5, cost_coverage_ratio: null, total_cost_usd: 1.0 }), "unknown");
assert.equal(await runDegraded({ cost_coverage_ratio: 1.0, total_cost_usd: 2.25 }), "$2.2500");
console.log("ok");
"""

_CC_MIDFLIGHT_REDACTION_SCENARIO = r"""
const ownerAnalytics = {
  overall: { attempts: 3, success_rate: 1.0, timeout_rate: 0, p50_duration_ms: 50, p95_duration_ms: 80 },
  active_cooldowns: [{ pool: "OWNER-SECRET-POOL", model_id: "OWNER-SECRET-MODEL", cooldown_reason: "rate_limit", remaining_sec: 45, consecutive_failures: 2 }],
  by_pool: [{ pool: "OWNER-SECRET-POOL", attempts: 3, success_rate: 1.0, timeout_rate: 0, p50_duration_ms: 50, p95_duration_ms: 80 }],
  by_model: [{ profile_id: "OWNER-SECRET-PROFILE", pool: "OWNER-SECRET-POOL", model: "OWNER-SECRET-MODEL", attempts: 3, success_rate: 1.0, timeout_rate: 0, p50_duration_ms: 50, p95_duration_ms: 80 }],
  by_role: [{ role: "EXEC-E1", attempts: 3, success_rate: 1.0, timeout_rate: 0, p50_duration_ms: 50, p95_duration_ms: 80 }],
  recommendations: { cooldown_candidates: [{ profile_id: "OWNER-SECRET-PROFILE", reason: "high_err" }], weight_hints: [{ pool: "OWNER-SECRET-POOL", hint: "reduce", success_rate: 0.5, timeout_rate: 0.2 }] }
};
const ownerCost = {
  cost_summary: { cost_coverage_ratio: 1.0, total_cost_usd: 9.99 },
  by_seat: [{ pool: "OWNER-SECRET-POOL", model: "OWNER-SECRET-MODEL", role: "EXEC-E1", calls: 3, ok_rate: 1.0, timeout_rate: 0, avg_duration_ms: 50, cost_usd: 9.99 }],
  strata: { paid_exec: { calls: 3, target_share: { "OWNER-SECRET-POOL": 1.0 }, actual_share: { "OWNER-SECRET-POOL": 1.0 }, drift_delta: 0, attribution: "OWNER-SECRET-POOL" } }
};
function assertNoOwnerLeak(stage) {
  const combined = $("cc-analytics-summary").innerHTML + "\n" + $("cc-cooldown-list").innerHTML;
  for (const secret of ["OWNER-SECRET-POOL", "OWNER-SECRET-MODEL", "OWNER-SECRET-PROFILE"]) {
    assert.ok(!combined.includes(secret), stage + " leaked " + secret);
  }
}
function clickAllTabs(stage) {
  for (const btn of $("cc-analytics-summary").querySelectorAll(".analytics-tabs [data-analytics-tab]")) {
    btn.click();
    assertNoOwnerLeak(stage + ":tab=" + btn.getAttribute("data-analytics-tab"));
  }
}
let phase = "owner", releaseLate = null;
fetchHandler = (url) => {
  if (url.includes("/control-center/analytics")) {
    if (phase === "owner") return okJson(ownerAnalytics);
    if (phase === "dir_a") return okJson({ redacted: true, window_days: 30, total_calls: 3 });
    if (phase === "dir_b") return new Promise(res => { releaseLate = () => res(okJson(ownerAnalytics)); });
  }
  if (url.includes("/control-center/cost-report")) {
    if (phase === "owner") return okJson(ownerCost);
    if (phase === "dir_a") return new Promise(res => { releaseLate = () => res(okJson(ownerCost)); });
    if (phase === "dir_b") return okJson({ redacted: true });
  }
  return null;
};
boot(); await settle();
for (const dir of ["dir_a", "dir_b"]) {
  phase = "owner";
  $("btn-cc-refresh-analytics").click(); await settle();
  assert.match($("cc-analytics-summary").innerHTML, /OWNER-SECRET-POOL/);
  assert.match($("cc-cooldown-list").innerHTML, /OWNER-SECRET-MODEL/);
  releaseLate = null; phase = dir;
  $("btn-cc-refresh-analytics").click(); await settle();
  assert.ok(releaseLate, dir + " second response must still be pending");
  assert.equal($("cc-analytics-summary").innerHTML, "", dir + " summary must clear immediately");
  assert.equal($("cc-cooldown-list").innerHTML, "", dir + " cooldown must clear immediately");
  assertNoOwnerLeak(dir + ":midflight");
  clickAllTabs(dir + ":midflight");
  releaseLate(); await settle();
  assertNoOwnerLeak(dir + ":settled");
  assert.equal(kpiMap()["估算成本 USD"], "[redacted]");
  assert.equal(kpiMap()["Token 汇总"], "[redacted]");
  assert.equal($("cc-analytics-summary").querySelectorAll(".analytics-tabs [data-analytics-tab]").length, 4);
  clickAllTabs(dir + ":settled");
}
console.log("ok");
"""

_CC_AUTH_EVENT_CLEAR_SCENARIO = r"""
const ownerAnalytics = {
  overall: { attempts: 2, success_rate: 1.0, timeout_rate: 0, p50_duration_ms: 40, p95_duration_ms: 60 },
  active_cooldowns: [{ pool: "OWNER-SECRET-POOL", model_id: "OWNER-SECRET-MODEL", cooldown_reason: "err", remaining_sec: 30, consecutive_failures: 1 }],
  by_pool: [{ pool: "OWNER-SECRET-POOL", attempts: 2, success_rate: 1.0, timeout_rate: 0, p50_duration_ms: 40, p95_duration_ms: 60 }]
};
const ownerCost = { cost_summary: { cost_coverage_ratio: 1.0, total_cost_usd: 4.5 }, strata: {} };
let pending = false, releaseA = null, releaseC = null;
fetchHandler = (url) => {
  if (url.includes("/control-center/analytics")) {
    return pending ? new Promise(r => { releaseA = () => r(okJson(ownerAnalytics)); }) : okJson(ownerAnalytics);
  }
  if (url.includes("/control-center/cost-report")) {
    return pending ? new Promise(r => { releaseC = () => r(okJson(ownerCost)); }) : okJson(ownerCost);
  }
  return null;
};
boot(); await settle();
for (const evName of ["coop:auth-changed", "coop:logout"]) {
  pending = false;
  $("btn-cc-refresh-analytics").click(); await settle();
  assert.match($("cc-analytics-summary").innerHTML, /OWNER-SECRET-POOL/);
  assert.match($("cc-cooldown-list").innerHTML, /OWNER-SECRET-MODEL/);
  pending = true; releaseA = null; releaseC = null;
  $("btn-cc-refresh-analytics").click(); await settle();
  window.dispatchEvent(new Event(evName));
  assert.equal($("cc-analytics-summary").innerHTML, "", evName + " must clear summary immediately");
  assert.equal($("cc-cooldown-list").innerHTML, "", evName + " must clear cooldowns immediately");
  releaseA(); releaseC(); await settle();
  assert.equal($("cc-analytics-summary").innerHTML, "", evName + " late owner response must not restore summary");
  assert.equal($("cc-cooldown-list").innerHTML, "", evName + " late owner response must not restore cooldowns");
  for (const btn of $("cc-analytics-summary").querySelectorAll(".analytics-tabs [data-analytics-tab]")) {
    btn.click();
    assert.ok(!$("cc-analytics-summary").innerHTML.includes("OWNER-SECRET-POOL"));
  }
}
console.log("ok");
"""


_CC_REDACTED_AUDIT_ZERO_FORGERY_SCENARIO = r"""
let mode = "both_redacted_with_counts";
fetchHandler = (url) => {
  if (url.includes("/control-center/analytics")) {
    if (mode === "mixed_cost_redacted_only") {
      return okJson({ overall: { attempts: 3, success_rate: 1.0, timeout_rate: 0, p50_duration_ms: 40, p95_duration_ms: 60 } });
    }
    return okJson({ redacted: true, window_days: 30, total_calls: 6 });
  }
  if (url.includes("/control-center/cost-report")) {
    if (mode === "both_redacted_with_counts") {
      return okJson({
        redacted: true,
        audit_verdicts: { PASS: 5, SUPPORT: 1, CHANGES_REQUESTED: 0, BLOCK: 0 },
        audit_rejections: 2,
        runtime_failures: { total: 3, timeouts: 1, by_code: { SECRET_ERR: 3 } }
      });
    }
    if (mode === "both_redacted_missing_fields") {
      return okJson({ redacted: true });
    }
    if (mode === "mixed_analytics_redacted_only") {
      return okJson({
        audit_verdicts: { PASS: 9, SUPPORT: 2, CHANGES_REQUESTED: 1, BLOCK: 1 },
        audit_rejections: 4,
        runtime_failures: { total: 7, timeouts: 2, by_code: { SECRET_ERR: 7 } }
      });
    }
    if (mode === "mixed_cost_redacted_only") {
      return okJson({ redacted: true });
    }
  }
  return null;
};
boot(); await settle();
const auditText = () => {
  const el = $("cc-analytics-summary").querySelector(".analytics-audit");
  assert.ok(el, "audit section must render");
  return el.textContent;
};
const assertAcrossTabs = (stage, checkFn) => {
  checkFn(stage + ":initial");
  for (const tabName of ["model", "role", "seat", "pool"]) {
    const tabs = Array.from($("cc-analytics-summary").querySelectorAll(".analytics-tabs [data-analytics-tab]"));
    assert.equal(tabs.length, 4, stage + " must render 4 analytics tabs");
    const btn = tabs.find((el) => el.getAttribute("data-analytics-tab") === tabName);
    assert.ok(btn, stage + " missing tab " + tabName);
    btn.click();
    assert.equal(
      $("cc-analytics-summary").querySelector("[data-analytics-detail]")?.getAttribute("data-analytics-detail"),
      tabName,
      stage + " active tab " + tabName
    );
    checkFn(stage + ":tab=" + tabName);
  }
};
assertAcrossTabs("both_redacted_with_counts", (label) => {
  const txt = auditText();
  assert.match(txt, /PASS=5/, label);
  assert.match(txt, /SUPPORT=1/, label);
  assert.match(txt, /拒绝数：2/, label);
  assert.match(txt, /运行时失败：3（超时 1）· 失败码：\[redacted\]/, label);
  assert.doesNotMatch(txt, /SECRET_ERR/, label);
});
for (const nextMode of ["both_redacted_missing_fields", "mixed_analytics_redacted_only", "mixed_cost_redacted_only"]) {
  mode = nextMode;
  $("btn-cc-refresh-analytics").click();
  await settle();
  assertAcrossTabs(nextMode, (label) => {
    const txt = auditText();
    assert.doesNotMatch(txt, /PASS=0/, label + " must not forge PASS=0");
    assert.doesNotMatch(txt, /拒绝数：0/, label + " must not forge rejections 0");
    assert.doesNotMatch(txt, /0（超时 0）/, label + " must not forge runtime failures 0");
    assert.doesNotMatch(txt, /SECRET_ERR/, label + " must not leak failure codes");
    if (nextMode === "mixed_analytics_redacted_only") {
      assert.doesNotMatch(txt, /PASS=9|拒绝数：4|运行时失败：7（超时 2）/, label + " must not restore owner counts");
    }
    assert.match(txt, /PASS=\[redacted\]/, label + " must show redacted verdict");
    assert.match(txt, /拒绝数：\[redacted\]/, label + " must show redacted rejections");
    assert.match(txt, /运行时失败：\[redacted\]（超时 \[redacted\]）· 失败码：\[redacted\]/, label + " must show redacted failures");
  });
}
console.log("ok");
"""

_CC_COVERAGE_AND_ZERO_CREDIT_SCENARIO = r"""
let ratio = 0.9999;
fetchHandler = (url) => {
  if (url.includes("/control-center/analytics")) {
    return okJson({
      overall: { attempts: 2, success_rate: 1.0, timeout_rate: 0, p50_duration_ms: 50, p95_duration_ms: 80 },
      cost_breakdown: {
        priced_count: 1, free_tier_count: 0, total_tokens_unsplit_count: 0, unknown_count: 1,
        known_cost_usd: 0.25, cost_coverage_ratio: ratio,
        credit_known_count: 1, total_count: 2, known_credit_units: 0
      }
    });
  }
  if (url.includes("/control-center/cost-report")) {
    return okJson({ cost_summary: { cost_coverage_ratio: ratio, total_cost_usd: 0.25 }, strata: {} });
  }
  return null;
};
boot(); await settle();
let kpis = kpiMap();
assert.equal(kpis["成本覆盖度"], "99.99%");
assert.notEqual(kpis["成本覆盖度"], "100%");
assert.equal(kpis["相对倍率覆盖"], "0x（零积分）（1/2）");
assert.doesNotMatch(kpis["相对倍率覆盖"], /免费/);
ratio = 1.0;
$("btn-cc-refresh-analytics").click();
await settle();
kpis = kpiMap();
assert.equal(kpis["成本覆盖度"], "100%");
console.log("ok");
"""


def _run_cc_node(scenario: str) -> str:
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node runtime is required")
    source = (
        "const script = " + json.dumps(get_control_center_client_js()) + ";\n"
        + _CC_NODE_HARNESS + "\n(async()=>{\n" + scenario
        + "\n})().catch(e=>{console.error(e && e.stack || e);process.exitCode=1;});"
    )
    proc = subprocess.run(
        [node, "-"], input=source, text=True, encoding="utf-8", capture_output=True, timeout=30
    )
    if proc.returncode:
        raise AssertionError(proc.stderr or proc.stdout)
    return proc.stdout.strip()


_CC_COOLDOWN_ABA = r"""
let posts = 0, analyticsLoads = 0;
fetchHandler = (url, init) => {
  if (url.includes("/control-center/summary")) return okJson({
    project_id:$("project-switcher").value, project_sha256:"a".repeat(64), global_sha256:null,
    effective_config:{ranking_preference:"capability_first"}, discovery:{models:[],pools:[],probes:{}}});
  if (url.includes("/cooldown/clear")) { posts++; return okJson({ok:true}); }
  if (url.includes("/control-center/analytics")) {
    analyticsLoads++;
    return okJson({active_cooldowns:[{pool:"p", model_id:"m", remaining_sec:10}]});
  }
  if (url.includes("/control-center/cost-report")) return okJson({});
  return null;
};
const current = () => $("cc-cooldown-list").querySelector(".btn-clear-cooldown");
boot(); await settle(); $("btn-cc-refresh-analytics").click(); await settle();
const old = current(); assert.ok(old);
for (const project of ["proj-b", "proj-cc"]) {
  $("project-switcher").value = project; $("project-switcher").dispatchEvent(new Event("change"));
  await settle(); $("btn-cc-refresh-analytics").click(); await settle();
}
const fresh = current(); assert.ok(fresh);
$("control-center-studio").appendChild(old); old.click();
const version = fresh.getAttribute("data-analytics-seq");
fresh.removeAttribute("data-analytics-seq"); fresh.click();
fresh.setAttribute("data-analytics-seq", "0" + version); fresh.click();
fresh.setAttribute("data-analytics-seq", version);
window.dispatchEvent(new CustomEvent("coop:snapshot-updated", {detail:{viewer:true}}));
$("control-center-studio").appendChild(fresh); fresh.click(); await settle();
assert.equal(posts, 0);
window.dispatchEvent(new Event("coop:paired")); await settle();
const valid = current(); assert.ok(valid);
const before = analyticsLoads; valid.click(); await settle();
assert.equal(posts, 1); assert.ok(analyticsLoads > before);
console.log("ok");
"""


_CC_VIEWER_SUMMARY_FENCE = r"""
for (const id of ["cfg-pool-preferred-models", "btn-model-policy-save"]) $(id);
let mode = "owner", release;
const owner = {project_id:"proj-cc", project_sha256:"a".repeat(64), global_sha256:null,
  effective_config:{ranking_preference:"capability_first", pool_preferred_models:{secret:["owner-model"]}},
  discovery:{models:[], pools:[], probes:{}}};
fetchHandler = url => {
  if (!url.includes("/control-center/summary")) return null;
  if (mode === "held") return new Promise(resolve => { release = () => resolve(okJson(owner)); });
  return okJson(mode === "viewer" ? {viewer:true, redacted:true} : owner);
};
boot(); await settle();
assert.match($("cfg-pool-preferred-models").value, /owner-model/);
assert.equal($("cfg-pool-preferred-models").disabled, false);
mode = "held";
window.dispatchEvent(new Event("coop:remote-config-updated")); await settle();
assert.ok(release);
window.dispatchEvent(new CustomEvent("coop:snapshot-updated", {detail:{viewer:true, redacted:true}}));
assert.equal($("cfg-pool-preferred-models").value, "");
assert.equal($("cc-pool-model-matrix").innerHTML, "");
assert.equal($("cfg-pool-preferred-models").disabled, true);
release(); await settle();
assert.equal($("cfg-pool-preferred-models").value, "");
assert.equal($("cfg-pool-preferred-models").disabled, true);
mode = "viewer";
window.dispatchEvent(new Event("coop:paired")); await settle();
assert.equal($("cfg-pool-preferred-models").disabled, true);
assert.equal($("btn-model-policy-save").disabled, true);
mode = "owner";
window.dispatchEvent(new Event("coop:paired"));
assert.equal($("cfg-pool-preferred-models").value, "");
await settle();
assert.match($("cfg-pool-preferred-models").value, /owner-model/);
assert.equal($("cfg-pool-preferred-models").disabled, false);
console.log("ok");
"""


_AX1_07_HARNESS = r"""
const assert = require("node:assert/strict");
const els = {}, $ = id => els[id] || (els[id] = {value:"", textContent:"", innerHTML:"", title:"", disabled:false,
  rows:[], setAttribute(){}, replaceChildren(){}, querySelectorAll(){return []}});
const window = {addEventListener(){}, dispatchEvent(){}, __coopAlertStore:{rec(){return alerts}, beginLoad(){return 1}}};
const alerts = {alerts:[{alert_id:"OWNER-ALERT"}], legacy:[], unverified:false};
class CustomEvent { constructor(type, opts){this.type=type; this.detail=opts?.detail} }
let swimlaneAuthEpoch=0, inViewerDomain=false, snapshot={config_view:{project_sha256:"a".repeat(64)}},
  preview=null, dirty=false, activeProject="p", loadedSnapshotProject="p",
  loadedCfgSha="a", lastSeen="",
  sseEpoch=0, maxSnapRev=-1, verifyingSse=-1, clientDisposed=false, refreshController=null, refreshSeq=0;
const readDevice=()=>"", readSessionToken=()=>"token", reconnectEventSource=()=>{},
  reloadArchify=()=>{}, matrixSyncSuffix=()=>"", notifyRemoteCfg=()=>{}, setConnection=()=>{},
  render=data=>{ if (!data.redacted) $("simple-safety-alerts-list").textContent="OWNER-ALERT"; },
  hasValidBaseline=()=>true, hasAcceptableSnapshot=()=>true, withProj=p=>p,
  disconnected=()=>{}, isRedactedViewerSnapshot=d=>!!d.redacted;
let release, status=403, requests=[];
const fetch=async (path, init)=>{
  requests.push(path);
  if (path.endsWith("/snapshot")) return new Promise(resolve=>{release=()=>resolve({ok:true,json:async()=>({project_id:"p"})})});
  if (path.endsWith('/preview')) return {ok:true,status:200,json:async()=>({base_sha256:"a".repeat(64),changed_fields:[]})};
  return {ok:status===200,status,json:async()=>status===200?{applied:true,applied_sha256:"b".repeat(64)}:{error:"denied"}};
};
"""

_AX1_07_SCENARIO = r"""
async function prepare() {
  inViewerDomain=false; getBaselineReady=true; cfgSyncing=false; loadedSnapshotProject="p";
  snapshot={config_view:{project_sha256:"a".repeat(64)}};
  $("scope").value="project"; $("mode").value="active"; runtimeBase.mode="observe";
  runtimeFields.add("mode"); runtimeDirty=dirty=true;
  $("bound-root").textContent="OWNER-ROOT"; $("digest").textContent="OWNER-DIGEST";
  await onPreview(); assert.ok(preview); assert.equal($("apply").disabled,false);
}
function checkWiped() {
  assert.deepEqual(Object.keys(runtimeBase),[]); assert.equal(runtimeFields.size,0);
  assert.equal(runtimeDirty,false); assert.equal(preview,null);
  for (const id of ["mode","bound-root","digest"]) assert.equal($(id).value || $(id).textContent,"");
  for (const id of ["mode","idle","wall","scope","preview","apply"]) assert.equal($(id).disabled,true,id);
}
for (status of [401,403]) {
  await prepare(); await onApply(); checkWiped();
  assert.deepEqual(requests.slice(-2),["/api/v1/config/preview","/api/v1/config/apply"]);
}
status=200; await prepare();
alerts.alerts.push({alert_id:"OWNER-ALERT"});
$("simple-safety-alerts-list").innerHTML="OWNER-ALERT";
const applying=onApply(); await new Promise(r=>setImmediate(r)); assert.ok(release);
acceptSnapshot({project_id:"p",redacted:true},false);
acceptSnapshot({project_id:"p",simple_mode_view:{safety_alerts:[{alert_id:"OWNER-ALERT"}]}},false);
release(); await applying; checkWiped();
assert.equal($("impact").textContent,""); assert.equal($("simple-safety-alerts-list").innerHTML,"");
assert.doesNotMatch($("simple-safety-alerts-list").textContent,/OWNER-ALERT/);
assert.equal(alerts.alerts.length,0); console.log("ok");
"""


def _run_ax1_07():
    post = _CLIENT_UI[_CLIENT_UI.index("async function post("):_CLIENT_UI.index("function readDevice(")]
    state = _CLIENT_UI[_CLIENT_UI.index("function wipePrivilegedRuntimeState("):
                       _CLIENT_UI.index("async function refresh(")]
    refresh = _CLIENT_UI[_CLIENT_UI.index("async function refresh("):_CLIENT_UI.index("window.__coopToast =")]
    runtime = RUNTIME_CONTROLS_JS[RUNTIME_CONTROLS_JS.index("function patch("):]
    source = _AX1_07_HARNESS + post + runtime + state + refresh + "\n(async()=>{\n" + _AX1_07_SCENARIO + "\n})().catch(e=>{console.error(e.stack);process.exitCode=1;});"
    proc = subprocess.run([shutil.which("node"), "-"], input=source, text=True,
                          encoding="utf-8", capture_output=True, timeout=30)
    if proc.returncode:
        raise AssertionError(proc.stderr or proc.stdout)
    return proc.stdout.strip()


@unittest.skipUnless(shutil.which("node"), "node runtime is required")
class ControlCenterPhase2NodeTests(unittest.TestCase):
    def test_ax1_07_apply_inflight_downgrade_and_auth_reject(self):
        self.assertEqual(_run_ax1_07(), "ok")

    def test_ax1_08_cooldown_aba_sequence_and_lock_fence(self):
        self.assertEqual(_run_cc_node(_CC_COOLDOWN_ABA), "ok")

    def test_viewer_summary_and_late_owner_get_fence_with_paired_recovery(self):
        self.assertEqual(_run_cc_node(_CC_VIEWER_SUMMARY_FENCE), "ok")

    def test_p2_render_kpis_four_state_degraded_and_rounding_boundaries(self):
        self.assertEqual(_run_cc_node(_CC_KPI_AND_DEGRADED_SCENARIO), "ok")

    def test_p2_bidirectional_single_sided_redaction_midflight_and_tabs(self):
        self.assertEqual(_run_cc_node(_CC_MIDFLIGHT_REDACTION_SCENARIO), "ok")

    def test_p2_manual_auth_event_clears_containers_and_blocks_late_owner_restore(self):
        self.assertEqual(_run_cc_node(_CC_AUTH_EVENT_CLEAR_SCENARIO), "ok")

    def test_p2_redacted_audit_counts_and_mixed_redaction_zero_forgery(self):
        self.assertEqual(_run_cc_node(_CC_REDACTED_AUDIT_ZERO_FORGERY_SCENARIO), "ok")

    def test_p2_coverage_9999_rounding_and_zero_credit_denominator(self):
        self.assertEqual(_run_cc_node(_CC_COVERAGE_AND_ZERO_CREDIT_SCENARIO), "ok")


_PLUGINS_NODE_HARNESS = r"""
const assert = require("node:assert/strict");
const els = new Map();
const makeEl = (id) => {
  const el = {
    id, textContent: "", innerHTML: "", value: "", disabled: false, className: "",
    attrs: {}, listeners: {},
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    querySelector() { return null; }, querySelectorAll() { return []; },
    closest() { return null; }, appendChild() {},
  };
  els.set(id, el);
  return el;
};
[
  "plugins-management-card", "remote-import-card", "gc-and-cost-card", "bootstrap-eval-card",
  "plugins-role-badge", "plugins-table-body", "plugins-feedback", "btn-refresh-plugins",
  "btn-toggle-trellis-plugin", "btn-inspect-project", "btn-import-remote", "btn-gc-dry-run",
  "btn-gc-apply", "btn-bootstrap-ingest", "btn-bootstrap-l2-rollback", "gc-plan-digest",
  "cost-usage-source", "cost-source-value", "cost-coverage-value", "cost-credit-coverage",
  "cost-usd-value", "cost-token-summary", "cost-public-prior", "cost-prior-detail",
  "pool-quotas-list", "roster-drift-alerts", "gc-resumable-count", "gc-candidate-count",
  "gc-reclaimable-bytes", "gc-metrics-status", "gc-resumable-list", "gc-plan-candidates",
  "gc-feedback", "bootstrap-observation-count", "bootstrap-lesson-counts", "bootstrap-holdout-count",
  "bootstrap-pending-evidence", "bootstrap-active-trial-status", "bootstrap-trial-samples",
  "bootstrap-trial-budget", "bootstrap-feedback",
].forEach(makeEl);
els.get("plugins-management-card").setAttribute("data-project-id", "proj-1");
global.document = {
  readyState: "complete",
  getElementById(id) { return els.get(id) || null; },
  querySelector() { return null; }, querySelectorAll() { return []; },
  addEventListener() {},
};
global.window = {
  coop_session_token: "tok", addEventListener() {}, removeEventListener() {}
};
global.AbortController = class { constructor() { this.signal = {}; } abort() {} };
let fetchHandler = () => ({ ok: true, status: 200, headers: { get: () => "" }, text: async () => "{}" });
global.fetch = async (url) => fetchHandler(String(url));
eval(pluginsScript);
const okJson = (obj) => ({
  ok: true, status: 200, headers: { get: () => "" }, text: async () => JSON.stringify(obj),
});
const errJson = (status, code) => ({
  ok: false, status, headers: { get: () => "" }, text: async () => JSON.stringify({ error: code }),
});
const txt = (id) => els.get(id).textContent;
"""

_PLUGINS_FOUR_STATE_SCENARIO = r"""
let payload = {};
fetchHandler = (url) => url.includes("/api/v1/plugins") ? okJson(payload) : okJson({ status: "idle" });
const runCase = async (costSummary, breakdown, expUsd, expCov, expCred) => {
  payload = {
    schema: "plugins-view/1", role: "owner", viewer: false, redacted: false,
    plugins: [], cost_summary: costSummary, cost_breakdown: breakdown || null,
    pool_quotas: {}, roster_drift_alerts: [], token_summary: {}, public_prior: { status: "not_configured" },
  };
  await window.__coopPluginsImportUI.reload("proj-1");
  assert.equal(txt("cost-usd-value"), expUsd);
  assert.equal(txt("cost-coverage-value"), expCov);
  assert.equal(txt("cost-credit-coverage"), expCred);
};
await runCase(
  { usage_source: "runtime_reported", cost_source: "partial", known_count: 3, total_count: 4, cost_coverage_ratio: 0.75 },
  { priced_count: 1, free_tier_count: 1, total_tokens_unsplit_count: 1, unknown_count: 1,
    known_count: 2, total_count: 4, cost_coverage_ratio: 0.5, known_cost_usd: 0.0425,
    credit_known_count: 2, known_credit_units: 1.5 },
  "部分覆盖 · 已定价部分 0.0425 USD（已定价 1 · 免费 1 · 未拆分 1 · 未知 1）", "50% (2/4)", "1.5x（2/4）"
);
await runCase(
  { usage_source: "runtime_reported", cost_source: "partial" },
  { priced_count: 1, free_tier_count: 0, total_tokens_unsplit_count: 0, unknown_count: 1,
    known_count: 1, total_count: 2, cost_coverage_ratio: 0.5, known_cost_usd: 0.00005,
    credit_known_count: 1, known_credit_units: 0 },
  "部分覆盖 · 已定价部分 < 0.0001 USD（已定价 1 · 免费 0 · 未拆分 0 · 未知 1）", "50% (1/2)", "0x（零积分）（1/2）"
);
await runCase(
  { usage_source: "runtime_reported", cost_source: "partial" },
  { priced_count: 0, free_tier_count: 2, total_tokens_unsplit_count: 1, unknown_count: 1,
    known_count: 3, total_count: 4, cost_coverage_ratio: 0.75, known_cost_usd: 0 },
  "部分覆盖（免费 2 · 未拆分 1 · 未知 1）", "75% (3/4)", "unknown"
);
await runCase(
  { usage_source: "runtime_reported", cost_source: "partial" },
  { priced_count: 0, free_tier_count: 0, total_tokens_unsplit_count: 2, unknown_count: 1,
    known_count: 0, total_count: 3, cost_coverage_ratio: 0 },
  "总 Token 未拆分（未拆分 2 · 未知 1）", "0% (0/3)", "unknown"
);
await runCase(
  { usage_source: "runtime_reported", cost_source: "free_tier_policy" },
  { priced_count: 0, free_tier_count: 4, total_tokens_unsplit_count: 0, unknown_count: 0,
    known_count: 4, total_count: 4, cost_coverage_ratio: 1.0, known_cost_usd: 0 },
  "免费策略（0 USD · 免费 4）", "100% (4/4)", "unknown"
);
await runCase(
  { usage_source: "runtime_reported", cost_source: "pricing_table" },
  { priced_count: 2, free_tier_count: 1, total_tokens_unsplit_count: 0, unknown_count: 0,
    known_count: 3, total_count: 3, cost_coverage_ratio: 1.0, known_cost_usd: 0.1234 },
  "$0.1234（已定价 2 · 免费 1）", "100% (3/3)", "unknown"
);
await runCase(
  { usage_source: "runtime_reported", cost_source: "pricing_table" },
  { priced_count: 1, free_tier_count: 0, total_tokens_unsplit_count: 0, unknown_count: 0,
    known_count: 1, total_count: 1, cost_coverage_ratio: 1.0, known_cost_usd: 0.00002 },
  "< 0.0001 USD（已定价 1 · 免费 0）", "100% (1/1)", "unknown"
);
await runCase(
  { usage_source: "unknown", cost_source: "unknown" },
  { priced_count: 0, free_tier_count: 0, total_tokens_unsplit_count: 0, unknown_count: 2,
    known_count: 0, total_count: 2, cost_coverage_ratio: 0 },
  "unknown", "0% (0/2)", "unknown"
);
console.log("ok");
"""

_PLUGINS_COVERAGE_SWITCH_AND_VIEWER_SCENARIO = r"""
let mode = "owner_29999";
fetchHandler = (url) => {
  if (!url.includes("/api/v1/plugins")) { return okJson({ status: "idle" }); }
  if (mode === "owner_29999") {
    return okJson({
      schema: "plugins-view/1", role: "owner", viewer: false, redacted: false, plugins: [],
      cost_summary: {
        usage_source: "runtime_reported", cost_source: "partial",
        known_count: 29999, total_count: 30000, cost_coverage_ratio: 1.0,
        priced_count: 29999, free_tier_count: 0, total_tokens_unsplit_count: 0, unknown_count: 1,
        known_cost_usd: 9.5, credit_known_count: 29999, known_credit_units: 12.25,
      },
      pool_quotas: {}, roster_drift_alerts: [], token_summary: {}, public_prior: { status: "not_configured" },
    });
  }
  if (mode === "switch_fail") { return errJson(500, "switch_failed"); }
  return okJson({
    schema: "plugins-view/1", role: "viewer", viewer: true, redacted: true, plugins: [],
    cost_summary: {
      redacted: true, has_known_cost: true, cost_coverage_bucket: "partial",
      total_count: 30000, known_cost_usd: 9.5, priced_count: 29999, known_credit_units: 12.25,
    },
    pool_quotas: {}, roster_drift_alerts: [], token_summary: { redacted: true, token_coverage_bucket: "partial", total_count: 30000 },
    public_prior: { status: "not_configured" },
  });
};
await window.__coopPluginsImportUI.reload("proj-1");
assert.equal(txt("cost-coverage-value"), "99.99% (29999/30000)");
assert.equal(txt("cost-credit-coverage"), "12.25x（29999/30000）");
mode = "switch_fail";
await window.__coopPluginsImportUI.reload("proj-2");
assert.equal(txt("cost-credit-coverage"), "unknown");
assert.equal(txt("cost-coverage-value"), "unknown");
assert.equal(txt("cost-usd-value"), "unknown");
mode = "viewer_redacted";
await window.__coopPluginsImportUI.reload("proj-3");
assert.equal(txt("cost-usd-value"), "redacted");
assert.equal(txt("cost-coverage-value"), "partial (total: 30000) [redacted]");
assert.equal(txt("cost-credit-coverage"), "redacted");
for (const id of ["cost-usd-value", "cost-coverage-value", "cost-credit-coverage"]) {
  assert.doesNotMatch(txt(id), /9\.5|12\.25|29999|已定价/);
}
console.log("ok");
"""


_PLUGINS_ROLE_DOWNGRADE_AND_EDGE_CASES_SCENARIO = r"""
let pluginsMode = "owner";
let bootstrapMode = "owner";
let holdPlugins = null;
let holdBootstrap = null;
const flush = () => new Promise((r) => setTimeout(r, 0));
fetchHandler = (url) => {
  if (url.includes("/api/v1/plugins")) {
    if (pluginsMode === "inflight_viewer") {
      return new Promise((resolve) => {
        holdPlugins = () => resolve(okJson({
          schema: "plugins-view/1", role: "viewer", viewer: true, redacted: true, plugins: [],
          cost_summary: { redacted: true, has_known_cost: true, cost_coverage_bucket: "partial", total_count: 4 },
          pool_quotas: {}, roster_drift_alerts: [],
          token_summary: { redacted: true, token_coverage_bucket: "partial", total_count: 4 },
          public_prior: { status: "not_configured" },
        }));
      });
    }
    if (pluginsMode === "viewer_redacted") {
      return okJson({
        schema: "plugins-view/1", role: "viewer", viewer: true, redacted: true, plugins: [],
        cost_summary: { redacted: true, has_known_cost: true, cost_coverage_bucket: "partial", total_count: 4 },
        pool_quotas: {}, roster_drift_alerts: [],
        token_summary: { redacted: true, token_coverage_bucket: "partial", total_count: 4 },
        public_prior: { status: "not_configured" },
      });
    }
    if (pluginsMode === "access_level_viewer_only") {
      return okJson({
        schema: "plugins-view/1", access_level: "viewer", plugins: [],
        cost_summary: {
          usage_source: "runtime_reported", cost_source: "partial",
          known_count: 2, total_count: 4, known_cost_usd: 9.5,
          priced_count: 2, credit_known_count: 2, known_credit_units: 12.25,
          cost_coverage_bucket: "partial", has_known_cost: true,
        },
        pool_quotas: {}, roster_drift_alerts: [],
        token_summary: { token_coverage_bucket: "partial", total_count: 4 },
        public_prior: { status: "not_configured" },
      });
    }
    if (pluginsMode === "ratio_missing_and_tiny_credit") {
      return okJson({
        schema: "plugins-view/1", role: "owner", viewer: false, redacted: false, plugins: [],
        cost_summary: {
          usage_source: "runtime_reported", cost_source: "partial",
          known_count: 3, total_count: 4, known_cost_usd: 1.0,
          priced_count: 3, free_tier_count: 0, total_tokens_unsplit_count: 0, unknown_count: 1,
          credit_known_count: 3, known_credit_units: 0.00001,
        },
        pool_quotas: {}, roster_drift_alerts: [], token_summary: {}, public_prior: { status: "not_configured" },
      });
    }
    return okJson({
      schema: "plugins-view/1", role: "owner", viewer: false, redacted: false, plugins: [],
      cost_summary: {
        usage_source: "runtime_reported", cost_source: "partial",
        known_count: 2, total_count: 4, cost_coverage_ratio: 0.5, known_cost_usd: 9.5,
        priced_count: 2, free_tier_count: 0, total_tokens_unsplit_count: 0, unknown_count: 2,
        credit_known_count: 2, known_credit_units: 12.25,
      },
      pool_quotas: {}, roster_drift_alerts: [], token_summary: {}, public_prior: { status: "not_configured" },
    });
  }
  if (url.includes("/api/v1/bootstrap/status")) {
    if (bootstrapMode === "held_viewer") {
      return new Promise((resolve) => {
        holdBootstrap = () => resolve(okJson({ status: "idle", role: "viewer", viewer: true, redacted: true }));
      });
    }
    if (bootstrapMode === "viewer") {
      return okJson({ status: "idle", role: "viewer", viewer: true, redacted: true });
    }
    return okJson({ status: "idle", role: "owner", viewer: false, redacted: false });
  }
  return okJson({ status: "idle" });
};

// 1) plugins resolves first with owner details, then bootstrap/status downgrades owner -> viewer
pluginsMode = "owner";
bootstrapMode = "held_viewer";
const p1 = window.__coopPluginsImportUI.reload("proj-1");
await flush();
assert.match(txt("cost-usd-value"), /9\.5/);
assert.equal(txt("cost-coverage-value"), "50% (2/4)");
assert.equal(txt("cost-credit-coverage"), "12.25x（2/4）");
holdBootstrap();
await p1;
assert.equal(txt("cost-usd-value"), "unknown");
assert.equal(txt("cost-coverage-value"), "unknown");
assert.equal(txt("cost-credit-coverage"), "unknown");

// 2) Same-project reload into viewer clears prior owner values while inflight
bootstrapMode = "owner";
pluginsMode = "owner";
await window.__coopPluginsImportUI.reload("proj-1");
assert.match(txt("cost-usd-value"), /9\.5/);
pluginsMode = "inflight_viewer";
bootstrapMode = "viewer";
const pendingReload = window.__coopPluginsImportUI.reload("proj-1");
await flush();
assert.equal(txt("cost-usd-value"), "unknown");
assert.equal(txt("cost-coverage-value"), "unknown");
assert.equal(txt("cost-credit-coverage"), "unknown");
holdPlugins();
await pendingReload;
assert.equal(txt("cost-usd-value"), "redacted");
assert.equal(txt("cost-coverage-value"), "partial (total: 4) [redacted]");
assert.equal(txt("cost-credit-coverage"), "redacted");

// 3) Same-role viewer bootstrap response arriving after plugins must NOT wipe redacted buckets
pluginsMode = "viewer_redacted";
bootstrapMode = "held_viewer";
const p3 = window.__coopPluginsImportUI.reload("proj-1");
await flush();
assert.equal(txt("cost-usd-value"), "redacted");
assert.equal(txt("cost-coverage-value"), "partial (total: 4) [redacted]");
assert.equal(txt("cost-credit-coverage"), "redacted");
holdBootstrap();
await p3;
assert.equal(txt("cost-usd-value"), "redacted");
assert.equal(txt("cost-coverage-value"), "partial (total: 4) [redacted]");
assert.equal(txt("cost-credit-coverage"), "redacted");

// 4) ACTC-UI-R1-002 & R1-003: missing cost_coverage_ratio & tiny credit < 0.0001x
bootstrapMode = "owner";
pluginsMode = "ratio_missing_and_tiny_credit";
await window.__coopPluginsImportUI.reload("proj-1");
assert.equal(txt("cost-coverage-value"), "75% (3/4)");
assert.equal(txt("cost-credit-coverage"), "< 0.0001x（3/4）");

// 5) ACTC-TESTS-R1-005: standalone access_level: "viewer" sets state.viewer=true and redacts
pluginsMode = "access_level_viewer_only";
await window.__coopPluginsImportUI.reload("proj-1");
assert.equal(txt("cost-usd-value"), "redacted");
assert.equal(txt("cost-coverage-value"), "partial (total: 4) [redacted]");
assert.equal(txt("cost-credit-coverage"), "redacted");
for (const id of ["cost-usd-value", "cost-coverage-value", "cost-credit-coverage"]) {
  assert.doesNotMatch(txt(id), /9\.5|12\.25|已定价/);
}
console.log("ok");
"""


def _run_plugins_node(scenario: str) -> str:
    from synodx.dashboard_plugins_ui import get_plugins_and_import_client_js

    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node runtime is required")
    source = (
        "const pluginsScript = " + json.dumps(get_plugins_and_import_client_js()) + ";\n"
        + _PLUGINS_NODE_HARNESS + "\n(async()=>{\n" + scenario
        + "\n})().catch(e=>{console.error(e && e.stack || e);process.exitCode=1;});"
    )
    proc = subprocess.run(
        [node, "-"], input=source, text=True, encoding="utf-8", capture_output=True, timeout=30
    )
    if proc.returncode:
        raise AssertionError(proc.stderr or proc.stdout)
    return proc.stdout.strip()


@unittest.skipUnless(shutil.which("node"), "node runtime is required")
class PluginsCostCardNodeTests(unittest.TestCase):
    def test_plugins_gc_cost_card_four_state_coverage_and_credit_rendering(self):
        self.assertEqual(_run_plugins_node(_PLUGINS_FOUR_STATE_SCENARIO), "ok")

    def test_plugins_gc_cost_card_29999_precision_switch_reset_and_viewer_zero_leak(self):
        self.assertEqual(_run_plugins_node(_PLUGINS_COVERAGE_SWITCH_AND_VIEWER_SCENARIO), "ok")

    def test_plugins_gc_cost_card_role_downgrade_missing_ratio_tiny_credit_and_access_level_viewer(self):
        self.assertEqual(_run_plugins_node(_PLUGINS_ROLE_DOWNGRADE_AND_EDGE_CASES_SCENARIO), "ok")


if __name__ == "__main__":
    unittest.main()
