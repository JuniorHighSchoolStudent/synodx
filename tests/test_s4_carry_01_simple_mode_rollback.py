"""S4 补丁回归：简单模式 toggleMode 失败回滚并恢复活动页签。"""
import json
import subprocess
import unittest

from synodx.dashboard_simple_mode_ui import get_simple_mode_client_js

_HARNESS = r"""
const vm = require("vm"), fs = require("fs");
const CLIENT_JS = fs.readFileSync(0, "utf8");
const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

function makeClassList(initial) {
  const set = new Set(initial || []);
  return {
    contains: (n) => set.has(n), remove: (n) => set.delete(n),
    toggle: (n, f) => { const on = f === undefined ? !set.has(n) : !!f; on ? set.add(n) : set.delete(n); return on; },
  };
}

function makeEl(id, opts) {
  opts = opts || {};
  const attrs = Object.assign({}, opts.attrs || {}), listeners = {};
  const el = {
    id, disabled: false, textContent: opts.text || "", innerHTML: "", value: opts.value || "", dataset: {},
    classList: makeClassList(opts.classes),
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k); },
    addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
    click() { (listeners.click || []).forEach((fn) => fn({target: el})); },
  };
  return el;
}

function buildDom(initial) {
  const simple = !!initial.simple, ids = ["view-simple", "view-inbox", "view-config", "view-swimlane"];
  const body = {classList: makeClassList(simple ? ["ui-simple"] : [])};
  const panes = ids.map((id) => makeEl(id, {classes: id === initial.active ? ["tab-pane"] : ["tab-pane", "hidden"]}));
  const buttons = ids.map((id) => makeEl("btn-" + id, {
    attrs: id === "view-config" ? {"data-tab": id, "data-expert-only": "1"} : {"data-tab": id}}));
  buttons.forEach((btn) => btn.addEventListener("click", () => {
    const tab = btn.getAttribute("data-tab");
    panes.forEach((pane) => pane.classList.toggle("hidden", pane.id !== tab));
  }));
  const toggle = makeEl("ui-mode-toggle", {text: simple ? "切换专家模式" : "切换简单模式",
    attrs: {"data-ui-mode": simple ? "simple" : "expert", "aria-pressed": simple ? "true" : "false"}});
  const note = makeEl("simple-mode-note", {text: simple ? "simple-note" : "expert-note"});
  const switcher = makeEl("project-switcher", {value: initial.project || "alpha"});
  const extras = ["simple-safety-alerts", "simple-needs-me", "simple-in-progress", "simple-recent-results"].map((id) => makeEl(id));
  const byId = {};
  [toggle, note, switcher, ...panes, ...extras].forEach((el) => { byId[el.id] = el; });
  const document = {
    readyState: "complete", body, getElementById: (id) => byId[id] || null,
    querySelector: (sel) => {
      if (sel === ".tab-pane:not(.hidden)") return panes.find((p) => !p.classList.contains("hidden")) || null;
      const match = /^\[data-tab="(.+)"\]$/.exec(sel);
      return match ? buttons.find((b) => b.getAttribute("data-tab") === match[1]) || null : null;
    },
    querySelectorAll: (sel) => (sel === "[data-tab]" ? buttons.slice() : []),
    addEventListener() {},
  };
  return {document, body, panes, buttons, toggle, note, switcher};
}

async function setup(initial) {
  let resolveApply, resolveSnapshot;
  const applyResponse = new Promise((resolve) => { resolveApply = resolve; });
  const snapshotResponse = new Promise((resolve) => { resolveSnapshot = resolve; });
  const applyUrls = [], dispatchedEvents = [], dom = buildDom(initial);
  function fetch(url) {
    if (String(url).indexOf("/api/v1/config/apply") >= 0) { applyUrls.push(String(url)); return applyResponse; }
    if (initial.holdSnapshot) return snapshotResponse;
    return Promise.resolve({ok: true, status: 200, json: async () => ({config_view: {project_sha256: "sha"}})});
  }
  const sandbox = {document: dom.document, fetch, console,
    CustomEvent: function (type) { this.type = type; },
    window: {dispatchEvent: (ev) => { dispatchedEvents.push(ev.type); return true; }}};
  vm.createContext(sandbox);
  vm.runInContext(CLIENT_JS, sandbox);
  await flush();
  const snapshotBody = {ok: true, status: 200, json: async () => ({config_view: {project_sha256: "sha"}})};
  return {dom, resolveApply, applyUrls, dispatchedEvents, resolveSnapshot: () => resolveSnapshot(snapshotBody)};
}

const activeTab = (dom) => { const pane = dom.panes.find((p) => !p.classList.contains("hidden")); return pane ? pane.id : ""; };
const clickTab = (dom, id) => dom.buttons.find((b) => b.getAttribute("data-tab") === id).click();
const snapshot = (dom) => ({
  bodySimple: dom.body.classList.contains("ui-simple"), toggleMode: dom.toggle.getAttribute("data-ui-mode"),
  note: dom.note.textContent, activeTab: activeTab(dom), disabled: dom.toggle.disabled,
});
const jsonResponse = (status, body) => ({ok: status < 400, status, json: async () => body});
const htmlResponse = (status) => ({ok: false, status, json: async () => { throw new SyntaxError("Unexpected token <"); }});

async function run(initial, mid) {
  const env = await setup(initial);
  env.dom.toggle.click(); await flush();
  const optimisticSimple = env.dom.body.classList.contains("ui-simple"), optimisticTab = activeTab(env.dom);
  if (mid) mid(env.dom);
  const duringTab = activeTab(env.dom);
  env.resolveApply(initial.status ? htmlResponse(initial.status) : jsonResponse(409, {error: "ui_mode_conflict"}));
  await flush();
  return Object.assign({optimisticSimple, optimisticTab, duringTab, project: env.dom.switcher.value}, snapshot(env.dom));
}

(async () => {
  const results = {
    s1: await run({simple: false, active: "view-config"}),
    s2: await run({simple: false, active: "view-config"}, (dom) => clickTab(dom, "view-inbox")),
    s3: await run({simple: true, active: "view-simple"}, (dom) => clickTab(dom, "view-config")),
    s4: await run({simple: false, active: "view-config", project: "alpha"}, (dom) => {
      dom.switcher.value = "beta"; dom.body.classList.remove("ui-simple");
      dom.toggle.setAttribute("data-ui-mode", "expert"); dom.note.textContent = "beta-note";
      clickTab(dom, "view-inbox");
    }),
    s5: await run({simple: false, active: "view-config", status: 502}),
    s6: await (async () => {
      const env = await setup({simple: false, active: "view-config", project: "alpha", holdSnapshot: true});
      env.dom.toggle.click(); await flush();
      env.dom.switcher.value = "beta"; env.dom.body.classList.remove("ui-simple");
      env.dom.toggle.setAttribute("data-ui-mode", "expert"); env.dom.note.textContent = "beta-note";
      clickTab(env.dom, "view-inbox"); env.resolveSnapshot(); await flush();
      return Object.assign({project: env.dom.switcher.value, applyUrls: env.applyUrls,
        dispatchedEvents: env.dispatchedEvents}, snapshot(env.dom));
    })(),
    s7: await (async () => {
      const env = await setup({simple: false, active: "view-config"});
      env.dom.toggle.click(); await flush();
      env.resolveApply({ok: true, status: 200, json: async () => { throw new SyntaxError("bad"); }});
      await flush();
      return Object.assign({applyUrls: env.applyUrls, dispatchedEvents: env.dispatchedEvents}, snapshot(env.dom));
    })(),
    s8: await (async () => {
      const env = await setup({simple: true, active: "view-simple"});
      env.dom.toggle.click(); await flush();
      clickTab(env.dom, "view-inbox");
      const duringTab = activeTab(env.dom);
      env.resolveApply(jsonResponse(409, {error: "ui_mode_conflict"})); await flush();
      return Object.assign({duringTab, applyUrls: env.applyUrls, dispatchedEvents: env.dispatchedEvents}, snapshot(env.dom));
    })(),
  };
  process.stdout.write(JSON.stringify(results));
})().catch((error) => { console.error(error && error.stack || error); process.exit(1); });
"""


def _run_harness():
    completed = subprocess.run(
        ["node", "-e", _HARNESS], input=get_simple_mode_client_js(),
        capture_output=True, text=True, encoding="utf-8", check=False)
    if completed.returncode != 0:
        raise AssertionError("node harness failed: " + completed.stderr)
    return json.loads(completed.stdout)


class SimpleModeRollbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.results = _run_harness()

    def test_01_expert_to_simple_failure_restores_expert_tab(self):
        r = self.results["s1"]
        self.assertEqual((r["optimisticSimple"], r["optimisticTab"]), (True, "view-simple"))
        self.assertEqual((r["bodySimple"], r["toggleMode"], r["activeTab"], r["disabled"]),
                         (False, "expert", "view-config", False))
        self.assertIn("模式未保存，已回滚：", r["note"])

    def test_02_user_tab_choice_survives_expert_rollback(self):
        r = self.results["s2"]
        self.assertEqual(r["duringTab"], "view-inbox")
        self.assertEqual((r["bodySimple"], r["toggleMode"], r["activeTab"], r["disabled"]),
                         (False, "expert", "view-inbox", False))
        self.assertIn("模式未保存，已回滚：", r["note"])

    def test_03_simple_rollback_leaves_expert_tab(self):
        r = self.results["s3"]
        self.assertEqual(r["duringTab"], "view-config")
        self.assertEqual((r["bodySimple"], r["toggleMode"], r["activeTab"], r["disabled"]),
                         (True, "simple", "view-simple", False))
        self.assertIn("模式未保存，已回滚：", r["note"])

    def test_04_project_switch_ignores_stale_failure(self):
        r = self.results["s4"]
        self.assertEqual(r["project"], "beta")
        self.assertEqual((r["bodySimple"], r["toggleMode"], r["note"], r["activeTab"], r["disabled"]),
                         (False, "expert", "beta-note", "view-inbox", False))

    def test_05_non_json_502_falls_back_to_status_message(self):
        r = self.results["s5"]
        self.assertEqual((r["bodySimple"], r["toggleMode"], r["activeTab"], r["disabled"]),
                         (False, "expert", "view-config", False))
        self.assertIn("模式未保存，已回滚：", r["note"])
        self.assertIn("502", r["note"])

    def test_06_snapshot_inflight_project_switch_never_posts(self):
        r = self.results["s6"]
        self.assertEqual(r["project"], "beta")
        self.assertEqual(r["applyUrls"], [])
        self.assertEqual(r["dispatchedEvents"], [])
        self.assertEqual((r["bodySimple"], r["toggleMode"], r["note"], r["activeTab"], r["disabled"]),
                         (False, "expert", "beta-note", "view-inbox", False))

    def test_07_2xx_invalid_json_rolls_back_without_event(self):
        r = self.results["s7"]
        self.assertEqual(r["dispatchedEvents"], [])
        self.assertIn("invalid_response_json", r["note"])
        self.assertEqual((r["bodySimple"], r["toggleMode"], r["activeTab"], r["disabled"]),
                         (False, "expert", "view-config", False))

    def test_08_simple_to_expert_failure_keeps_user_tab(self):
        r = self.results["s8"]
        self.assertEqual(r["duringTab"], "view-inbox")
        self.assertEqual((r["bodySimple"], r["toggleMode"], r["activeTab"], r["disabled"]),
                         (True, "simple", "view-inbox", False))


if __name__ == "__main__":
    unittest.main()
