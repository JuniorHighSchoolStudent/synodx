"""Pool Tabs, family generation badges, disable-legacy and Scheduler selector UX tests."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from synodx.dashboard_control_center_ui import get_control_center_client_js
from synodx.dashboard_control_center_layout import get_control_center_css, render_control_center_panel_html
from synodx.dashboard_ui_assets import render_dashboard_html

_BANNED_BRANDS = ("claude", "gpt-", "openai", "anthropic", "gemini", "deepseek", "qwen", "llama", "mistral")


class ControlCenterUxMarkerTests(unittest.TestCase):
    def test_layout_css_and_script_expose_ux_markers(self):
        import synodx.dashboard_control_center_ui as ui
        blob = render_dashboard_html("session", "sample-repo") + "\n" + get_control_center_css() + "\n" + get_control_center_client_js() + "\n" + Path(ui.__file__).read_text(encoding="utf-8")
        for item in (
            'id="cfg-roles"', 'id="cc-role-select-SCHEDULER"', 'id="cc-pool-tabs"',
            ".pool-tab-btn", ".family-group", ".gen-pill", ".is-tab-hidden",
            ".role-override-drawer", "data-role-binding", "data-pool-tab",
            "data-pool-disable-legacy", "data-pool-search", "data-pool-latest-only",
            "role=\"tab\"", "aria-selected", "一键停用旧版", "仅看最新代",
            "当前调度者", "最新代", "新版高速", "旧版",
        ):
            self.assertIn(item, blob)

    def test_no_hardcoded_vendor_or_pool_brand_names(self):
        import synodx.dashboard_control_center_ui as ui
        sources = (
            get_control_center_css(), render_control_center_panel_html(),
            get_control_center_client_js(), Path(ui.__file__).read_text(encoding="utf-8"),
        )
        for source in sources:
            lowered = source.lower()
            for brand in _BANNED_BRANDS:
                self.assertNotIn(brand, lowered)

    def test_client_js_passes_node_check(self):
        node = shutil.which("node")
        if not node:
            raise unittest.SkipTest("node is not on PATH")
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "client.js"
        path.write_text(get_control_center_client_js(), encoding="utf-8")
        done = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)


_UX_PROBE_HEAD = r"""
const captured = [];
function El(tag) {
  this.tag = tag; this.attrs = {}; this.children = []; this.parentNode = null;
  this.value = ""; this.checked = false; this.disabled = false; this.id = "";
  this._className = ""; this.textContent = ""; this.listeners = {}; this.style = {};
  const classes = new Set(), self = this;
  const sync = () => { self._className = Array.from(classes).join(" "); };
  this._classList = classes;
  this.classList = {
    add: (name) => { classes.add(name); sync(); },
    remove: (name) => { classes.delete(name); sync(); },
    contains: (name) => classes.has(name),
    toggle: (name, force) => { const on = force === undefined ? !classes.has(name) : !!force; if (on) classes.add(name); else classes.delete(name); sync(); return on; },
  };
}
El.prototype.getAttribute = function (name) { return Object.prototype.hasOwnProperty.call(this.attrs, name) ? String(this.attrs[name]) : null; };
El.prototype.hasAttribute = function (name) { return Object.prototype.hasOwnProperty.call(this.attrs, name); };
El.prototype.setAttribute = function (name, value) { this.attrs[name] = String(value); if (name === "id") this.id = String(value); };
El.prototype.addEventListener = function (type, fn) { (this.listeners[type] || (this.listeners[type] = [])).push(fn); };
El.prototype.closest = function (sel) { let node = this; while (node && node.matches) { if (node.matches(sel)) return node; node = node.parentNode; } return null; };
El.prototype.querySelectorAll = function (sel) { const out = []; const walk = (node) => { node.children.forEach((child) => { if (child.hit(sel)) out.push(child); walk(child); }); }; walk(this); return out; };
El.prototype.querySelector = function (sel) { return this.querySelectorAll(sel)[0] || null; };
El.prototype.matches = function (sel) { return matchSel(this, sel); };
El.prototype.replaceChildren = function () { this.children.forEach((child) => { child.parentNode = null; }); this.children = []; };
El.prototype.hit = function (sel) {
  const parts = sel.trim().split(/\s+/), last = parts[parts.length - 1];
  if (!matchSel(this, last)) return false;
  let idx = parts.length - 2, cur = this.parentNode;
  while (idx >= 0 && cur) { if (cur.matches && cur.matches(parts[idx])) idx -= 1; cur = cur.parentNode; }
  return idx < 0;
};
Object.defineProperty(El.prototype, "innerHTML", {
  get: function () { return this._raw || ""; },
  set: function (html) { this._raw = String(html); this.children.forEach((child) => { child.parentNode = null; }); this.children = parseHTML(html, this); },
});
Object.defineProperty(El.prototype, "className", {
  get: function () { return this._className || ""; },
  set: function (value) {
    this._className = String(value);
    (this._classList || (this._classList = new Set())).clear();
    String(value).split(/\s+/).filter(Boolean).forEach((name) => this._classList.add(name));
  },
});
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
const window = {location: {search: ""}, dispatchEvent: function () {}, addEventListener: function () {}};
const CustomEvent = function () {};
const summary = {project_sha256: "a".repeat(64), global_sha256: "b".repeat(64), provenance: {}, discovery: {models: [
  {pool: "pool-alpha", model_id: "alpha-v4-pro", origin_family: "fam-alpha", capability_tier: "tier_e2", model_source: "s", available: true, generation_status: "latest_flagship", family_latest_version: "4"},
  {pool: "pool-alpha", model_id: "alpha-v4.1-flash", origin_family: "fam-alpha", capability_tier: "tier_e2", model_source: "s", available: true, generation_status: "latest_fast", family_latest_version: "4.1"},
  {pool: "pool-alpha", model_id: "alpha-v3-pro", origin_family: "fam-alpha", capability_tier: "tier_e2", model_source: "s", available: true, generation_status: "legacy", family_latest_version: "4"},
  {pool: "pool-beta", model_id: "beta-v2", origin_family: "fam-beta", capability_tier: "tier_e2", model_source: "s", available: true, generation_status: "unversioned"}
], pools: [{pool: "pool-alpha", enabled: true}, {pool: "pool-beta", enabled: true}]}, effective_config: {ranking_preference: "capability_first", allowed_model_sources: ["official", "custom"], include_models: [], exclude_models: [], pool_include_models: {}, pool_exclude_models: {}, pool_preferred_models: {}, pool_gates: {"pool-alpha": true, "pool-beta": true}, pool_usage_weights: {"pool-alpha": 1, "pool-beta": 1}, role_model_bindings: {"SCHEDULER": "profile:pool-beta:beta-v2", "EXEC-E1": "custom-exec-model"}, model_tier_overrides: {}, model_credit_multipliers: {}, quorum_min_reviewers: 2, quorum_min_supervisors: 1}};
const fetch = async function (path, opts) {
  const body = opts && opts.body ? JSON.parse(opts.body) : null;
  if (String(path).indexOf("config/preview") >= 0) { captured.push({kind: "preview", body: body}); return {ok: true, json: async function () { return {base_sha256: "c".repeat(64), changed_fields: []}; }}; }
  if (String(path).indexOf("config/apply") >= 0) { captured.push({kind: "apply", body: body}); return {ok: true, json: async function () { return {applied: true, applied_sha256: "d".repeat(64)}; }}; }
  return {ok: true, json: async function () { return summary; }};
};
document.body.innerHTML = '<div id="control-center-studio"><div id="cc-pool-tabs"></div><div id="cc-pool-model-matrix"></div><textarea id="cfg-pool-preferred-models">{}</textarea><textarea id="cfg-role-model-bindings">{}</textarea><input id="cfg-include-models"><input id="cfg-exclude-models"><select id="cfg-ranking-preference"></select><select id="cfg-allowed-sources"></select><input id="cfg-quorum-reviewers"><input id="cfg-quorum-supervisors"><button id="btn-model-policy-preview" type="button"></button><button id="btn-model-policy-apply" type="button"></button><button id="btn-model-policy-save" type="button"></button><p id="cc-model-policy-output"></p><div id="cc-auto-dispatch-hint"></div><select id="cc-role-select-SCHEDULER" data-role-binding="SCHEDULER"><option value="">auto</option></select><select data-role-binding="EXEC-E1"><option value="">auto</option></select><tbody id="discovered-models-body"></tbody></div>';
"""

_UX_PROBE_TAIL = r"""
(async function () {
  const waitFor = async (fn) => { for (let i = 0; i < 60; i += 1) { const found = fn(); if (found) return found; await new Promise((resolve) => setTimeout(resolve, 15)); } throw new Error("timeout"); };
  await waitFor(() => document.querySelectorAll(".pool-card").length === 2);
  const cards = () => document.querySelectorAll(".pool-card");
  const tabs = () => document.querySelectorAll(".pool-tab-btn");
  const card = (pool) => cards().find((c) => c.getAttribute("data-pool") === pool);
  const previews = () => captured.filter((x) => x.kind === "preview");
  const applies = () => captured.filter((x) => x.kind === "apply");

  const initialTabPools = tabs().map((t) => t.getAttribute("data-pool-tab"));
  const initialActive = tabs().filter((t) => t.className.indexOf("active") >= 0).map((t) => t.getAttribute("data-pool-tab"));
  const initialHidden = cards().filter((c) => c.className.indexOf("is-tab-hidden") >= 0).map((c) => c.getAttribute("data-pool"));
  const famGroups = card("pool-alpha").querySelectorAll(".family-group").length;
  const badgeCount = card("pool-alpha").querySelectorAll(".gen-pill").length;
  const matrixHtml = document.getElementById("cc-pool-model-matrix").innerHTML;
  const famStart = matrixHtml.indexOf('<section class="family-group">'), famEnd = matrixHtml.indexOf("</section>", famStart);
  const famHtml = matrixHtml.slice(famStart, famEnd);
  const badgeOrder = [famHtml.indexOf('class="gen-pill latest"'), famHtml.indexOf('class="gen-pill fast"'), famHtml.indexOf('class="gen-pill legacy"')];
  const legacyBtn = document.querySelector('button[data-pool-disable-legacy="1"][data-pool="pool-alpha"]');
  const legacyDisabledBefore = legacyBtn ? legacyBtn.disabled : null;
  const sched = document.getElementById("cc-role-select-SCHEDULER");
  const schedOptionCount = sched.querySelectorAll("option").length;
  const hint0 = document.getElementById("cc-auto-dispatch-hint").textContent;
  const preserved = document.querySelector('select[data-role-binding="EXEC-E1"]').innerHTML.indexOf("当前绑定：custom-exec-model") >= 0;
  const eligibleOptionValues = (sel) => sel.querySelectorAll("optgroup option").map((o) => o.getAttribute("value") || "");
  const schedHtml0 = sched.innerHTML;
  const schedOptgroupCount = sched.querySelectorAll("optgroup").length;
  const schedLabelOk = schedHtml0.indexOf('<optgroup label="pool-alpha · fam-alpha"') >= 0;
  const schedInitialValues = eligibleOptionValues(sched);
  const schedHasV4Pro = schedInitialValues.indexOf("profile:pool-alpha:alpha-v4-pro") >= 0;
  const schedHasV41Flash = schedInitialValues.indexOf("profile:pool-alpha:alpha-v4.1-flash") >= 0;
  const schedHasV3Pro = schedInitialValues.indexOf("profile:pool-alpha:alpha-v3-pro") >= 0;

  let box = card("pool-alpha").querySelector('input[data-model-enabled][data-model="alpha-v4.1-flash"]');
  box.checked = false; fire(box, "change");
  fire(document.querySelector('[data-pool-tab="pool-beta"]'), "click");
  const activeAfterTab = tabs().filter((t) => t.className.indexOf("active") >= 0).map((t) => t.getAttribute("data-pool-tab"));
  const hiddenAfterTab = cards().filter((c) => c.className.indexOf("is-tab-hidden") >= 0).map((c) => c.getAttribute("data-pool"));
  const mountedAfterTab = cards().length;
  const selectedAfterTab = tabs().filter((t) => t.getAttribute("aria-selected") === "true").map((t) => t.getAttribute("data-pool-tab"));
  fire(document.getElementById("btn-model-policy-preview"), "click");
  await waitFor(() => previews().length >= 1);
  const patch1 = previews()[0].body.patch;

  fire(document.querySelector('button[data-pool-disable-legacy="1"][data-pool="pool-alpha"]'), "click");
  const applyCountAfterLegacy = applies().length;
  fire(document.getElementById("btn-model-policy-preview"), "click");
  await waitFor(() => previews().length >= 2);
  const patch2 = previews()[1].body.patch;

  const search = card("pool-alpha").querySelector('input[data-pool-search]');
  search.value = "fam-beta"; fire(search, "input");
  const searchFiltered = card("pool-alpha").querySelectorAll(".model-row.is-filtered-out").length;
  const searchStillMounted = card("pool-alpha").querySelector('input[data-pool-search]') === search;
  search.value = ""; fire(search, "input");
  const latestBox = card("pool-alpha").querySelector('input[data-pool-latest-only]');
  latestBox.checked = true; fire(latestBox, "change");
  const latestFiltered = card("pool-alpha").querySelectorAll(".model-row.is-filtered-out").length;
  const applyCountAfterFilter = applies().length;

  sched.value = "profile:pool-alpha:alpha-v4-pro"; fire(sched, "change");
  const bindingsSet = document.getElementById("cfg-role-model-bindings").value;
  const hint1 = document.getElementById("cc-auto-dispatch-hint").textContent;
  fire(document.getElementById("btn-model-policy-preview"), "click");
  await waitFor(() => previews().length >= 3);
  const patch3 = previews()[2].body.patch;

  sched.value = ""; fire(sched, "change");
  const bindingsReset = document.getElementById("cfg-role-model-bindings").value;
  const hint2 = document.getElementById("cc-auto-dispatch-hint").textContent;
  fire(document.getElementById("btn-model-policy-preview"), "click");
  await waitFor(() => previews().length >= 4);
  const patch4 = previews()[3].body.patch;

  // Live scheduler refresh: disabled pool / excluded model drop out, saved binding preserved.
  const schedLive = () => document.getElementById("cc-role-select-SCHEDULER");
  const gateAlpha = card("pool-alpha").querySelector('input[data-pool-gate]');
  gateAlpha.checked = false; fire(gateAlpha, "change");
  const valuesAfterDisable = eligibleOptionValues(schedLive());
  const alphaOmittedAfterDisable = valuesAfterDisable.indexOf("profile:pool-alpha:alpha-v4-pro") < 0 && valuesAfterDisable.indexOf("profile:pool-beta:beta-v2") >= 0;
  gateAlpha.checked = true; fire(gateAlpha, "change");
  const excludeField = document.getElementById("cfg-exclude-models");
  excludeField.value = "beta-v2"; fire(excludeField, "input");
  const betaOmittedAfterExclude = eligibleOptionValues(schedLive()).indexOf("profile:pool-beta:beta-v2") < 0;
  excludeField.value = ""; fire(excludeField, "input");
  const bindingsField = document.getElementById("cfg-role-model-bindings");
  bindingsField.value = JSON.stringify({SCHEDULER: "profile:pool-alpha:alpha-v3-pro"});
  fire(bindingsField, "change");
  const legacyPreserved = schedLive().innerHTML.indexOf("当前绑定：profile:pool-alpha:alpha-v3-pro") >= 0;
  const legacyNotSelectable = eligibleOptionValues(schedLive()).indexOf("profile:pool-alpha:alpha-v3-pro") < 0;

  document.getElementById("cc-role-select-SCHEDULER").value = "profile:pool-alpha:alpha-v4-pro";
  fire(document.getElementById("cc-role-select-SCHEDULER"), "change");
  fire(document.getElementById("btn-model-policy-save"), "click");
  await waitFor(() => applies().length >= 1);
  const previewApply = previews()[previews().length - 1].body.patch;
  const applyPatch = applies()[0].body.patch;

  console.log(JSON.stringify({
    initialTabPools: initialTabPools, initialActive: initialActive, initialHidden: initialHidden,
    famGroups: famGroups, badgeCount: badgeCount, badgeOrder: badgeOrder,
    matrixLegacy: matrixHtml.indexOf("一键停用旧版 (1)") >= 0, legacyDisabledBefore: legacyDisabledBefore,
    schedOptionCount: schedOptionCount, hint0: hint0, preserved: preserved,
    schedOptgroupCount: schedOptgroupCount, schedLabelOk: schedLabelOk,
    schedHasV4Pro: schedHasV4Pro, schedHasV41Flash: schedHasV41Flash, schedHasV3Pro: schedHasV3Pro,
    alphaOmittedAfterDisable: alphaOmittedAfterDisable, betaOmittedAfterExclude: betaOmittedAfterExclude,
    legacyPreserved: legacyPreserved, legacyNotSelectable: legacyNotSelectable,
    activeAfterTab: activeAfterTab, hiddenAfterTab: hiddenAfterTab, mountedAfterTab: mountedAfterTab, selectedAfterTab: selectedAfterTab,
    patch1: patch1, patch2: patch2, applyCountAfterLegacy: applyCountAfterLegacy,
    searchFiltered: searchFiltered, searchStillMounted: searchStillMounted,
    latestFiltered: latestFiltered, applyCountAfterFilter: applyCountAfterFilter,
    bindingsSet: bindingsSet, hint1: hint1, patch3: patch3,
    bindingsReset: bindingsReset, hint2: hint2, patch4: patch4,
    previewApply: previewApply, applyPatch: applyPatch,
  }));
})().catch((error) => { console.error(String(error && error.stack || error)); console.error(JSON.stringify(captured)); process.exit(1); });
"""


def _probe_ux_behavior():
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node is not on PATH")
    directory = TemporaryDirectory()
    path = Path(directory.name) / "ux.js"
    try:
        path.write_text(_UX_PROBE_HEAD + get_control_center_client_js() + _UX_PROBE_TAIL, encoding="utf-8")
        done = subprocess.run([node, str(path)], capture_output=True, text=True)
    finally:
        directory.cleanup()
    if done.returncode != 0:
        raise AssertionError(done.stderr or done.stdout)
    return json.loads(done.stdout)


class ControlCenterUxDomBehaviorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload = _probe_ux_behavior()

    def test_pool_tabs_render_all_pools_and_all_tab(self):
        p = self.payload
        self.assertEqual(p["initialTabPools"], ["pool-alpha", "pool-beta", "__all__"])
        self.assertEqual(p["initialActive"], ["pool-alpha"])
        self.assertEqual(p["initialHidden"], ["pool-beta"])
        self.assertEqual(p["mountedAfterTab"], 2)

    def test_tab_switch_updates_active_and_hidden_without_unmounting(self):
        p = self.payload
        self.assertEqual(p["activeAfterTab"], ["pool-beta"])
        self.assertEqual(p["hiddenAfterTab"], ["pool-alpha"])
        self.assertEqual(p["selectedAfterTab"], ["pool-beta"])
        self.assertIn("alpha-v4.1-flash", p["patch1"]["pool_exclude_models"]["pool-alpha"])

    def test_family_groups_and_generation_badges_in_priority_order(self):
        p = self.payload
        self.assertEqual(p["famGroups"], 1)
        self.assertEqual(p["badgeCount"], 3)
        self.assertTrue(0 <= p["badgeOrder"][0] < p["badgeOrder"][1] < p["badgeOrder"][2])
        self.assertTrue(p["matrixLegacy"])

    def test_disable_legacy_only_touches_draft(self):
        p = self.payload
        self.assertFalse(p["legacyDisabledBefore"])
        self.assertIn("alpha-v3-pro", p["patch2"]["pool_exclude_models"]["pool-alpha"])
        self.assertEqual(p["applyCountAfterLegacy"], 0)

    def test_search_and_latest_only_filter_without_rerender(self):
        p = self.payload
        self.assertEqual(p["searchFiltered"], 3)
        self.assertTrue(p["searchStillMounted"])
        self.assertEqual(p["latestFiltered"], 1)
        self.assertEqual(p["applyCountAfterFilter"], 0)

    def test_scheduler_binding_in_preview_and_apply(self):
        p = self.payload
        bindings = json.loads(p["bindingsSet"])
        self.assertEqual(bindings["SCHEDULER"], "profile:pool-alpha:alpha-v4-pro")
        self.assertEqual(bindings["EXEC-E1"], "custom-exec-model")
        self.assertIn("profile:pool-alpha:alpha-v4-pro", p["hint1"])
        self.assertEqual(p["patch3"]["role_model_bindings"]["SCHEDULER"], "profile:pool-alpha:alpha-v4-pro")
        self.assertEqual(p["patch3"]["role_model_bindings"]["SCHEDULER"], p["previewApply"]["role_model_bindings"]["SCHEDULER"])
        self.assertEqual(p["applyPatch"]["role_model_bindings"]["SCHEDULER"], "profile:pool-alpha:alpha-v4-pro")

    def test_scheduler_reset_preserves_other_bindings(self):
        p = self.payload
        reset = json.loads(p["bindingsReset"])
        self.assertNotIn("SCHEDULER", reset)
        self.assertEqual(reset["EXEC-E1"], "custom-exec-model")
        self.assertIsNone(p["patch4"]["role_model_bindings"]["SCHEDULER"])
        self.assertIn("自动", p["hint2"])
        self.assertTrue(p["preserved"])
        self.assertGreater(p["schedOptionCount"], 1)

    def test_scheduler_uses_optgroups_and_excludes_legacy_models(self):
        p = self.payload
        self.assertGreater(p["schedOptgroupCount"], 0)
        self.assertTrue(p["schedLabelOk"])
        self.assertTrue(p["schedHasV4Pro"])
        self.assertTrue(p["schedHasV41Flash"])
        self.assertFalse(p["schedHasV3Pro"])

    def test_scheduler_refreshes_on_pool_disable_and_model_exclude(self):
        p = self.payload
        self.assertTrue(p["alphaOmittedAfterDisable"])
        self.assertTrue(p["betaOmittedAfterExclude"])
        self.assertTrue(p["legacyPreserved"])
        self.assertTrue(p["legacyNotSelectable"])


if __name__ == "__main__":
    unittest.main()
