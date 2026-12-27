"""Paired-device pool controls and client script contracts."""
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

from synodx.dashboard_control_center_ui import get_control_center_client_js
from synodx.dashboard_ui_assets import render_dashboard_html
from synodx.dashboard_server import make_dashboard_server
from synodx.dashboard_swimlane_client import get_dashboard_client_js
from synodx.device_pairing_policy import (
    complete_device_pairing, create_pairing_challenge, default_device_ledger_path,
)

_PATCH = {
    "pool_gates": {"pool-alpha": False, "pool-beta": True},
    "pool_usage_weights": {"pool-alpha": 2.5, "pool-beta": 0.25},
    "pool_include_models": {"pool-alpha": ["model-a"]},
    "pool_exclude_models": {"pool-beta": ["model-x"]},
}
_CENTER = (
    'if (session) out["X-Synodx-Session-Token"] = session; else if (device) out.Authorization = "Bearer " + device;',
    'localStorage.getItem("synodx_device_token")',
    'previewSha = Object.prototype.hasOwnProperty.call(result, "base_sha256") ? result.base_sha256 : null',
    "expected_sha256: previewSha === undefined ? digests[scope] : previewSha",
    "async function onSaveAndApply() { const op = await onPreview(); if (op && op === lastPreviewOp && lastPatch) await onApply(); }",
    'window.dispatchEvent(new CustomEvent("coop:config-applied", {detail: {project_id: project, source: "control-center-ui", applied_sha256: result.applied_sha256 || null}}))',
)
_BOARD = (
    'if (token) headers["X-Synodx-Session-Token"] = token; else if (device) headers.Authorization = "Bearer " + device;',
    'const headers = token ? {"X-Synodx-Session-Token": token} : (device ? {Authorization: "Bearer " + device} : {});',
    'localStorage.getItem("synodx_device_token")',
    "sha: result.base_sha256",
    "expected_sha256: preview.sha",
    'window.addEventListener("coop:config-applied", () => { dirty = false; refresh().catch(() => {}); })',
)


def _pair_operator(ledger):
    opened = create_pairing_challenge(ledger, role="operator")
    return complete_device_pairing(
        ledger, challenge_id=opened["challenge_id"], one_time_code=opened["one_time_code"])


class PairedDevicePoolControlTests(unittest.TestCase):
    def setUp(self):
        self._saved = os.environ.get("SYNODX_NO_BROWSER")
        os.environ["SYNODX_NO_BROWSER"] = "1"
        self.temp = TemporaryDirectory()
        root = Path(self.temp.name)
        self.ledger = default_device_ledger_path(root)
        global_path, project_path = root / "global.json", root / "project.json"
        global_path.write_text(json.dumps({
            "pool_gates": {"pool-alpha": True}, "pool_usage_weights": {"pool-alpha": 1.0},
        }), encoding="utf-8")
        self.server, _session = make_dashboard_server(
            root, port=0, global_config_path=global_path, project_config_path=project_path,
            device_ledger_path=self.ledger, enable_device_pairing=True)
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

    def _request(self, path, token, body=None):
        headers = {"Authorization": "Bearer " + token}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(self.base + path, data=data, headers=headers)
        try:
            with urlopen(request, timeout=30) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def _assert_controls(self, effective):
        gates, weights = effective["pool_gates"], effective["pool_usage_weights"]
        self.assertEqual(gates["pool-alpha"]["enabled"], False)
        self.assertEqual(gates["pool-beta"]["enabled"], True)
        self.assertEqual(weights["pool-alpha"], 2.5)
        self.assertEqual(weights["pool-beta"], 0.25)
        self.assertEqual(effective["pool_include_models"], {"pool-alpha": ["model-a"]})
        self.assertEqual(effective["pool_exclude_models"], {"pool-beta": ["model-x"]})

    def test_bearer_preview_apply_persists_summary(self):
        paired = _pair_operator(self.ledger)
        self.assertEqual(paired["role"], "operator")
        token = paired["device_token"]
        status, preview = self._request("/api/v1/config/preview", token, {
            "patch": _PATCH, "target_scope": "project"})
        self.assertEqual(status, 200)
        self._assert_controls(preview["next_effective"])
        status, applied = self._request("/api/v1/config/apply", token, {
            "patch": _PATCH, "target_scope": "project", "expected_sha256": preview["base_sha256"]})
        self.assertEqual((status, applied["applied"]), (200, True))
        status, summary = self._request("/api/v1/control-center/summary", token)
        self.assertEqual(status, 200)
        self.assertEqual(summary["schema"], "unified-control-center-summary/1")
        self._assert_controls(summary["effective_config"])


class ClientScriptPoolControlTests(unittest.TestCase):
    def test_control_center_save_apply_and_session_fallback(self):
        script = get_control_center_client_js()
        for item in _CENTER:
            self.assertIn(item, script)
        apply = script[script.index("async function onApply"):script.index("async function onSaveAndApply")]
        self.assertIn("previewSha", apply)
        self.assertIn(
            'new CustomEvent("coop:config-applied", {detail: {project_id: project, '
            'source: "control-center-ui", applied_sha256: result.applied_sha256 || null}})',
            apply,
        )
        save = script[script.index("async function onSaveAndApply"):]
        self.assertLess(save.index("onPreview()"), save.index("onApply()"))

    def test_dashboard_bearer_fallback_and_applied_listener(self):
        script = get_dashboard_client_js()
        for item in _BOARD:
            self.assertIn(item, script)
        post = script[script.index("async function post"):script.index("async function refresh")]
        self.assertIn("X-Synodx-Session-Token", post)
        self.assertIn("synodx_device_token", post)
        self.assertIn('Authorization = "Bearer " + device', post)
        listener = script[script.index('addEventListener("coop:config-applied"'):]
        self.assertLess(listener.index("dirty = false"), listener.index("refresh()"))

    def test_swimlane_patch_skips_missing_pools_table(self):
        script = get_dashboard_client_js()
        draw = script[script.index("function drawPools"):script.index("function fillControls")]
        body = script[script.index("function patch()"):script.index("function seatCard")]
        self.assertIn("if (!body) return", draw)
        self.assertLess(body.index("if (pools)"), body.index("body.pool_gates"))


_PROBE_HEAD = r"""
const captured = [];
function El(tag) {
  this.tag = tag; this.attrs = {}; this.children = []; this.parentNode = null;
  this.value = ""; this.checked = false; this.disabled = false; this.id = ""; this.className = ""; this.listeners = {};
}
El.prototype.getAttribute = function (name) { return Object.prototype.hasOwnProperty.call(this.attrs, name) ? String(this.attrs[name]) : null; };
El.prototype.hasAttribute = function (name) { return Object.prototype.hasOwnProperty.call(this.attrs, name); };
El.prototype.addEventListener = function (type, fn) { (this.listeners[type] || (this.listeners[type] = [])).push(fn); };
El.prototype.closest = function (sel) { let node = this; while (node && node.matches) { if (node.matches(sel)) return node; node = node.parentNode; } return null; };
El.prototype.querySelectorAll = function (sel) { const out = []; const walk = (node) => { node.children.forEach((child) => { if (child.hit(sel)) out.push(child); walk(child); }); }; walk(this); return out; };
El.prototype.querySelector = function (sel) { return this.querySelectorAll(sel)[0] || null; };
El.prototype.matches = function (sel) { return matchSel(this, sel); };
El.prototype.hit = function (sel) {
  const parts = sel.trim().split(/\s+/), last = parts[parts.length - 1];
  if (!matchSel(this, last)) return false;
  let idx = parts.length - 2, cur = this.parentNode;
  while (idx >= 0 && cur) { if (cur.matches && cur.matches(parts[idx])) idx -= 1; cur = cur.parentNode; }
  return idx < 0;
};
Object.defineProperty(El.prototype, "innerHTML", { set: function (html) { this._raw = String(html); this.children.forEach((child) => { child.parentNode = null; }); this.children = parseHTML(html, this); } });
function matchSel(el, sel) {
  let rest = sel, tag = "";
  const tagMatch = /^[a-zA-Z0-9]+/.exec(rest); if (tagMatch) { tag = tagMatch[0].toLowerCase(); rest = rest.slice(tagMatch[0].length); }
  const idMatch = /^#([\w-]+)/.exec(rest); const id = idMatch ? idMatch[1] : ""; if (idMatch) rest = rest.slice(idMatch[0].length);
  const classes = []; let classMatch; while ((classMatch = /^\.([\w-]+)/.exec(rest))) { classes.push(classMatch[1]); rest = rest.slice(classMatch[0].length); }
  const attrs = []; let attrMatch; while ((attrMatch = /^\[([\w:-]+)(?:="([^"]*)")?\]/.exec(rest))) { attrs.push(attrMatch); rest = rest.slice(attrMatch[0].length); }
  if (rest || (tag && el.tag !== tag) || (id && el.id !== id)) return false;
  if (classes.some((name) => (" " + el.className + " ").indexOf(" " + name + " ") < 0)) return false;
  for (let i = 0; i < attrs.length; i += 1) { if (!el.hasAttribute(attrs[i][1])) return false; if (attrs[i][2] !== undefined && el.getAttribute(attrs[i][1]) !== attrs[i][2]) return false; }
  return true;
}
function parseHTML(html, parent) {
  const root = [], stack = [{el: parent, children: root}], re = /<\/?([a-zA-Z0-9]+)([^>]*)>|([^<]+)/g; let match;
  while ((match = re.exec(html))) {
    if (match[3] || html[match.index + 1] === "/") { if (!match[3]) stack.pop(); continue; }
    const el = new El(match[1].toLowerCase()); el.parentNode = stack[stack.length - 1].el; stack[stack.length - 1].children.push(el);
    const attrRe = /([\w:-]+)(?:="([^"]*)")?/g; let attr;
    while ((attr = attrRe.exec(match[2] || ""))) {
      el.attrs[attr[1]] = attr[2] == null ? "" : attr[2];
      if (attr[1] === "id") el.id = el.attrs.id; if (attr[1] === "class") el.className = el.attrs.class;
      if (attr[1] === "value") el.value = el.attrs.value; if (attr[1] === "checked") el.checked = true;
    }
    if (el.tag !== "input") stack.push({el: el, children: el.children});
  }
  return root;
}
function fire(el, type) { const event = {type: type, target: el}; let node = el; while (node) { ((node.listeners && node.listeners[type]) || []).slice().forEach((fn) => fn(event)); node = node.parentNode; } }
const document = {readyState: "complete", body: new El("body"), addEventListener: function () {}, querySelector: function (sel) { return this.body.querySelector(sel); }, querySelectorAll: function (sel) { return this.body.querySelectorAll(sel); }, getElementById: function (id) { return this.querySelector("#" + id); }};
const localStorage = {getItem: function () { return ""; }}; const sessionStorage = localStorage;
const window = {location: {search: ""}, dispatchEvent: function () {}};
const summary = {project_sha256: "a".repeat(64), global_sha256: "b".repeat(64), discovery: {models: [{pool: "pool-alpha", model_id: "model-a", origin_family: "f", capability_tier: "t", model_source: "s", available: true}, {pool: "pool-alpha", model_id: "model-b", origin_family: "f", capability_tier: "t", model_source: "s", available: true}], pools: [{pool: "pool-alpha", enabled: true}]}, effective_config: {ranking_preference: "capability_first", allowed_model_sources: ["official", "custom"], include_models: [], exclude_models: [], pool_include_models: {"pool-alpha": ["model-a"]}, pool_exclude_models: {}, pool_preferred_models: {"pool-alpha": ["model-a"]}, pool_gates: {"pool-alpha": true}, pool_usage_weights: {"pool-alpha": 1}, role_model_bindings: {}}};
const fetch = async function (path, opts) { const body = opts && opts.body ? JSON.parse(opts.body) : null; if (String(path).indexOf("preview") >= 0) { captured.push(body); return {ok: true, json: async function () { return {base_sha256: "c".repeat(64), changed_fields: []}; }}; } return {ok: true, json: async function () { return summary; }}; };
document.body.innerHTML = '<div id="control-center-studio"><div id="cc-pool-model-matrix"></div><textarea id="cfg-pool-preferred-models"></textarea><textarea id="cfg-role-model-bindings"></textarea><input id="cfg-include-models"><input id="cfg-exclude-models"><select id="cfg-ranking-preference"></select><select id="cfg-allowed-sources"></select><button id="btn-model-policy-preview" type="button"></button><button id="btn-model-policy-apply" type="button"></button><p id="cc-model-policy-output"></p><tbody id="discovered-models-body"></tbody></div>';
"""

_PROBE_TAIL = r"""
(async function () {
  const waitFor = async (fn) => { for (let i = 0; i < 40; i += 1) { const found = fn(); if (found) return found; await new Promise((resolve) => setTimeout(resolve, 15)); } throw new Error("timeout"); };
  await waitFor(() => document.querySelector('input[data-pool-default][data-model="model-b"]'));
  const radio = document.querySelector('input[data-pool-default][data-model="model-b"]');
  radio.checked = true; fire(radio, "input"); fire(radio, "change");
  fire(document.getElementById("btn-model-policy-preview"), "click");
  await waitFor(() => captured.length >= 1);
  const other = document.querySelector('input[data-model-enabled][data-model="model-a"]');
  other.checked = false; fire(other, "input"); fire(other, "change");
  fire(document.getElementById("btn-model-policy-preview"), "click");
  await waitFor(() => captured.length >= 2);
  const box = document.querySelector('input[data-model-enabled][data-model="model-b"]');
  box.checked = false; fire(box, "input"); fire(box, "change");
  fire(document.getElementById("btn-model-policy-preview"), "click");
  await waitFor(() => captured.length >= 3);
  const first = captured[0].patch.pool_preferred_models["pool-alpha"];
  const nonDefault = captured[1].patch;
  const second = captured[2].patch;
  console.log(JSON.stringify({preferred: first, excluded_non_default: nonDefault.pool_exclude_models["pool-alpha"], preferred_non_default: nonDefault.pool_preferred_models["pool-alpha"], excluded: second.pool_exclude_models["pool-alpha"], preferred_after: second.pool_preferred_models["pool-alpha"]}));
})().catch((error) => { console.error(String(error && error.stack || error)); console.error(JSON.stringify(captured)); const out = document.getElementById("cc-model-policy-output"); console.error(out && out._raw || ""); process.exit(1); });
"""


def _probe_pool_model_patch():
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node is not on PATH")
    directory = TemporaryDirectory()
    path = Path(directory.name) / "probe.js"
    try:
        path.write_text(_PROBE_HEAD + get_control_center_client_js() + _PROBE_TAIL, encoding="utf-8")
        done = subprocess.run([node, str(path)], capture_output=True, text=True)
    finally:
        directory.cleanup()
    if done.returncode != 0:
        raise AssertionError(done.stderr or done.stdout)
    return json.loads(done.stdout)


class PoolModelSelectorBehaviorTests(unittest.TestCase):
    def test_shell_uses_chinese_labels_and_digest_badge(self):
        html = render_dashboard_html("session", "sample-repo")
        for item in ("切换主题", "文档审计", "开放源池", "工作流阶段", "看门狗退出", "跨泳道转换", 'id="digest" class="badge digest-badge"', "max-width: 9ch"):
            self.assertIn(item, html)
        for item in (">Toggle theme<", ">Run Docs Audit<", ">Open pools<", ">Workflow stages<", ">Watchdog exits<", ">Cross-lane transitions<"):
            self.assertNotIn(item, html)

    def test_default_model_and_enabled_switch_build_patch(self):
        payload = _probe_pool_model_patch()
        self.assertEqual(payload["preferred"][0], "model-b")
        self.assertEqual(payload["preferred"], ["model-b", "model-a"])
        self.assertIn("model-a", payload["excluded_non_default"])
        self.assertEqual(payload["preferred_non_default"], ["model-b"])
        self.assertNotIn("model-a", payload["preferred_non_default"])
        self.assertIn("model-b", payload["excluded"])
        self.assertNotIn("model-b", payload["preferred_after"] or [])


if __name__ == "__main__":
    unittest.main()
