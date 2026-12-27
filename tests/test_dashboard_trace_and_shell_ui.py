"""Unit tests for Clean Precision Editorial shell CSS and Chrome Tracing UI."""

import ast
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from synodx.dashboard_control_center_layout import render_control_center_panel_html
from synodx.dashboard_plan_review_ui import (
    get_plan_review_client_js,
    render_plan_review_pane_html,
)
from synodx.dashboard_session_routes import _project_plan
from synodx.dashboard_shell_styles import get_editorial_shell_css
from synodx.dashboard_simple_mode_ui import get_simple_mode_client_js
from synodx.dashboard_swimlane_client import get_dashboard_client_js
from synodx.dashboard_trace_ui import (
    S5_EVIDENCE_KEYS,
    TRACE_SOURCES,
    get_trace_timeline_client_js,
    render_trace_timeline_pane_html,
)
from synodx.dashboard_ui_assets import _SHELL_JS
from synodx.plan_cross_review_engine import (
    finalize_plan_review,
    freeze_plan_candidate,
    seal_r1_and_start_r2,
    start_blind_round1,
    submit_r1_review,
)
from synodx.trace_lane_registry import load_merged_plan_review_ledger
from tests.test_frontend_layout_fullpage import _run_full

_REPO_ROOT = Path(__file__).resolve().parent.parent
_VOID_TAGS = frozenset({"input", "br", "hr", "img", "meta", "link"})
_NODE = shutil.which("node")

_NODE_BROWSER = r"""
const vm = require("node:vm"), assert = require("node:assert/strict"), wait = () => new Promise(r => setImmediate(r));
const calls = [], streams = [], nodes = {}, store = new Map(), approvals = [], timers = [], timeouts = [];
let scrollCalls = 0, timerId = 0, handle = () => null;
function mountHtml(html) {
  for (const m of String(html || "").matchAll(/<(\w+)([^>]*?)\bid="([^"]+)"([^>]*)>/g)) {
    const el = $(m[3]), attrs = m[2] + " " + m[4], dt = attrs.match(/data-turn="([^"]+)"/);
    el.hidden = /\bhidden\b/.test(attrs); if (dt) el.dataset.turn = dt[1];
  }
  for (const m of String(html || "").matchAll(/<select[^>]*?\bid="([^"]+)"[^>]*>([\s\S]*?)<\/select>/g)) {
    const sel = $(m[1]); sel.options = [...m[2].matchAll(/<option[^>]*?value="([^"]*)"[^>]*>([\s\S]*?)<\/option>/g)].map(o => Object.assign(element(null), {value:o[1], textContent:o[2]}));
    if (sel.options.length && !sel.value) sel.value = sel.options[0].value;
  }
}
function element(id) {
  const listeners = {}, classes = new Set(); let rawHtml = "";
  return {id, dataset:{}, textContent:"", value:"", options:[], children:[], rows:[], style:{},
    get innerHTML() { return rawHtml; }, set innerHTML(v) { rawHtml = String(v ?? ""); if (rawHtml.includes('id="')) mountHtml(rawHtml); },
    classList:{contains:c=>classes.has(c), add:c=>classes.add(c), remove:c=>classes.delete(c), toggle(c, y) { const on = y === undefined ? !classes.has(c) : !!y; on ? classes.add(c) : classes.delete(c); return on; }},
    getAttribute(k) { return k==="data-turn" ? this.dataset.turn : this[k]; }, setAttribute(k,v) { this[k]=v; }, removeAttribute(k) { delete this[k]; }, hasAttribute(k) { return k in this; },
    closest:()=>null, querySelector:()=>null, querySelectorAll(s) { return s===".mob-route-recover" && nodes["mob-route-recover"] ? [nodes["mob-route-recover"]] : []; }, scrollIntoView() { scrollCalls++; }, focus() {},
    replaceChildren(...items) { this.options=items; this.children=items; this.value=""; },
    appendChild(item) { this.options.push(item); this.children.push(item); if (item.selected || !this.value) this.value=item.value; },
    addEventListener(t, fn) { (listeners[t] ??= []).push(fn); }, dispatchEvent(e) { for (const fn of listeners[e.type] || []) fn(e); return true; }, emit(type, target=this) { this.dispatchEvent({type,target}); }};
}
const $ = id => nodes[id] ??= element(id);
const getById = id => $(id);
const tabs = ["swimlane","simple","mobile","config"].map(n => Object.assign(element(n), {dataset:{tab:"view-"+n}}));
const document = Object.assign(element("document"), {
  readyState:"complete", body:element("body"), documentElement:element("html"), getElementById:getById, createElement:element, createElementNS:(_,t)=>element(t),
  querySelector:s=>s.startsWith("meta") ? null : s==='[data-tab="view-mobile"]' ? tabs[2] : s===".tab-btn.active" ? (tabs.find(t=>t.classList.contains("active")) || tabs[0]) : s===".tab-pane:not(.hidden)" ? tabs.map(t=>$(t.dataset.tab)).find(p=>!p.classList.contains("hidden")) : getById(s.replace(/^#/,"")),
  querySelectorAll:s=>s==="[data-tab]" ? tabs : s==="[data-approve-action]" ? approvals : []});
const storage = {getItem:k=>store.get(k)??null, setItem:(k,v)=>store.set(k,v), removeItem:k=>store.delete(k)}, history = {replaced:"", replaceState(_s,_t,u) { this.replaced=u; }};
class CustomEvent { constructor(type, options) { this.type=type; this.detail=options?.detail; } }
class Event { constructor(type, options) { this.type=type; this.detail=options?.detail; } }
function EventSource(url) { const s=element(url); s.close=()=>{ s.closed=true; }; streams.push(s); return s; }
const window = Object.assign(element("window"), {document, CustomEvent, Event, EventSource, URLSearchParams, history, AbortController, TextDecoder, Option:function(t,v){return Object.assign(element(null),{textContent:t,value:v});}, navigator:{}, localStorage:storage, sessionStorage:storage, crypto:{randomUUID:()=>"k-"+(++timerId)},
  matchMedia:()=>({matches:false,addEventListener(){}}), location:{search:"",pathname:"/",hash:""}, innerWidth:1200,
  setTimeout(fn,ms) { const item={id:++timerId,fn,ms,active:true}; timeouts.push(item); return item.id; }, clearTimeout(id) { const item=timeouts.find(t=>t.id===id); if (item) item.active=false; },
  setInterval(fn,ms) { const item={id:++timerId,fn,ms,active:true}; timers.push(item); return item.id; }, clearInterval(id) { const item=timers.find(t=>t.id===id); if (item) item.active=false; }});
window.window = window;
const select = $("project-switcher"); select.value="A"; select.options=[{value:"A"},{value:"B"}];
const response = (data,status=200) => ({ok:status===200,status,json:async()=>data});
window.fetch = async (url, init={}) => {
  const body = init.body && JSON.parse(init.body), id = new URL(url,"http://test").searchParams.get("project");
  calls.push({url,method:init.method,body,id,signal:init.signal}); const result = handle(url,id,body); if (result) return result;
  const pid = id || select.value || "A";
  return response({project_id:pid});
};
const run = () => vm.runInNewContext(script, window);
""".strip("\n")

_F2A01_SCENARIO = r"""
const payloadA = {spans:[{span_id:"span-a", source:"cli_dispatch", name:"Alpha span", start_ms:0, end_ms:10}], tracks:[{track_id:"cli_dispatch", label:"CLI"}], flows:[], diagnostics:{corrupt:0}, pagination:{}};
let mode = "A", releaseB = null;
handle = (url, id) => {
  if (!url.includes("/trace/timeline")) return null;
  if (mode === "A") return response(payloadA);
  return new Promise(resolve => { releaseB = () => resolve(response({error:"down"}, 503)); });
};
run(); await wait();
window.__coopTraceUI.setViewMode("legacy");
const okResult = await window.__coopTraceUI.reload("proj-a");
assert(okResult && okResult.ok === true && okResult.project_id === "proj-a");
assert.match($("trace-tracks-canvas").innerHTML, /Alpha span/);
mode = "B";
const pendingB = window.__coopTraceUI.reload("proj-b");
assert.doesNotMatch($("trace-tracks-canvas").innerHTML, /Alpha span/);
assert(releaseB, "project B fetch should be pending");
releaseB();
const failedResult = await pendingB;
await wait();
assert.equal(failedResult, null);
assert.doesNotMatch($("trace-tracks-canvas").innerHTML, /Alpha span/);
assert.match($("trace-tracks-canvas").innerHTML, /trace-empty-state/);
console.log("ok");
"""

_F2A02_SCENARIO = r"""
const traceCalls = [];
let bAttempts = 0;
handle = (url, id) => {
  if (!url.includes("/trace/timeline")) return null;
  traceCalls.push(url);
  if (url.includes("project=proj-b")) {
    bAttempts += 1;
    if (bAttempts === 1) return response({error: "down"}, 503);
    return response({spans:[{span_id:"span-b", source:"cli_dispatch", name:"Beta span", start_ms:0, end_ms:10}], tracks:[{track_id:"cli_dispatch", label:"CLI"}], flows:[], diagnostics:{}, pagination:{}});
  }
  return response({spans:[{span_id:"span-a", source:"cli_dispatch", name:"Alpha span", start_ms:0, end_ms:10}], tracks:[{track_id:"cli_dispatch", label:"CLI"}], flows:[], diagnostics:{}, pagination:{}});
};
select.value = "";
run(); await wait(); await wait(); await wait();
window.__coopTraceUI.setViewMode("legacy");
select.value = "proj-a";
await window.__coopTraceUI.reload("proj-a");
assert.equal(traceCalls.filter(u => u.includes("project=proj-a")).length, 1);
select.value = "proj-b";
select.emit("change");
await wait(); await wait(); await wait();
assert.equal(traceCalls.filter(u => u.includes("project=proj-b")).length, 1);
assert.doesNotMatch($("trace-tracks-canvas").innerHTML, /Alpha span/);
window.__coopActivateTab("view-simple");
window.__coopActivateTab("view-swimlane");
await wait(); await wait(); await wait();
assert.equal(traceCalls.filter(u => u.includes("project=proj-b")).length, 2);
assert.match($("trace-tracks-canvas").innerHTML, /Beta span/);
window.__coopActivateTab("view-simple");
window.__coopActivateTab("view-swimlane");
await wait(); await wait(); await wait();
assert.equal(traceCalls.filter(u => u.includes("project=proj-b")).length, 3);
console.log("ok");
"""

_F2A03_SCENARIO = r"""
$("topbar-scheduler-shortcut").textContent = "Scheduler: …";
window.location.search = "?project=proj-a";
select.value = "proj-a";
run(); await wait(); await wait();
const shortcut = $("topbar-scheduler-shortcut");
window.dispatchEvent(new CustomEvent("coop:scheduler-status-updated", {detail: {project_id: "proj-a", project_mode: "paused", mode: "active", dispatch_state: "paused"}}));
assert.equal(shortcut.textContent, "Scheduler: paused · paused");
window.dispatchEvent(new CustomEvent("coop:scheduler-status-updated", {detail: {project_id: "proj-b", project_mode: "active", dispatch_state: "running"}}));
assert.equal(shortcut.textContent, "Scheduler: paused · paused");
select.value = "proj-b";
select.emit("change");
assert.equal(shortcut.textContent, "Scheduler: …");
window.dispatchEvent(new CustomEvent("coop:scheduler-status-updated", {detail: {project_id: "proj-a", project_mode: "paused", dispatch_state: "paused"}}));
assert.equal(shortcut.textContent, "Scheduler: …");
window.dispatchEvent(new CustomEvent("coop:scheduler-status-updated", {detail: {project_id: "proj-b", mode: "active", dispatch_state: "running"}}));
assert.equal(shortcut.textContent, "Scheduler: active · running");
console.log("ok");
"""

_F2A04_SCENARIO = r"""
handle = (url, id) => {
  if (!url.includes("/snapshot")) return null;
  if ((id || "") === "A") return response({project_id:"A", simple_mode_view:{safety_alerts:[], needs_me:[{id:"1"},{id:"2"}]}});
  return response({error:"down"}, 503);
};
select.value = "A";
run(); await wait(); await wait(); await wait();
const count = $("workbench-needs-count");
assert.equal(count.textContent, "待我处理：2");
select.value = "B";
window.dispatchEvent(new CustomEvent("coop:project-changed", {detail:{project_id:"B"}}));
assert.equal(count.textContent, "待我处理：?");
await wait(); await wait();
assert.equal(count.textContent, "待我处理：?");
select.value = "A";
window.dispatchEvent(new CustomEvent("coop:project-changed", {detail:{project_id:"A"}}));
await wait(); await wait(); await wait();
assert.equal(count.textContent, "待我处理：2");
window.__coopAlertStore.failLoad("A", 1e9);
assert.equal(count.textContent, "待我处理：?");
console.log("ok");
"""


def _run_node(script: str, scenario: str) -> str:
    """Execute a browser-like Node scenario against rendered client JS."""
    source = (
        "const script = " + json.dumps(script) + ";\n" + _NODE_BROWSER
        + "\n(async()=>{\n" + scenario + "\n})().catch(e=>{console.error(e && e.stack || e);process.exitCode=1;});"
    )
    proc = subprocess.run(
        [_NODE, "-"], input=source, text=True, encoding="utf-8", capture_output=True, timeout=30
    )
    if proc.returncode:
        raise AssertionError(proc.stderr or proc.stdout)
    return proc.stdout.strip()


_T3_BROWSER = r"""
const vm = require("node:vm"), assert = require("node:assert/strict"), wait = () => new Promise(r => setImmediate(r));
const calls = [], nodes = {}, sourceBoxes = [], winListeners = {};
let handle = () => null, timerId = 0;
const SELECT_IDS = new Set(["trace-order-select", "trace-layout-mode", "plan-review-select", "project-switcher"]);
const flowTab = makeEl("button", "flow-tab-plan-review");
flowTab.addEventListener("click", () => { flowTab.dataset.switched = "1"; });
function makeEl(tag, id) {
  const listeners = {}, classes = new Set(), attrs = {}; let rawHtml = "", text = "", value = "";
  const el = {
    tag: tag || "div", id: id || "", hidden: false, disabled: false, checked: false, parentNode: null,
    children: [], options: [], dataset: {}, style: {},
    get value() { return value; }, set value(v) { value = String(v ?? ""); },
    get innerHTML() { return rawHtml; },
    set innerHTML(v) {
      rawHtml = String(v ?? "");
      if (el.tag === "select") {
        el.options = [...rawHtml.matchAll(/<option[^>]*?value="([^"]*)"([^>]*)>([\s\S]*?)<\/option>/g)]
          .map(m => ({ value: m[1], textContent: m[3], selected: /\bselected\b/.test(m[2]) }));
        if (el.options.length) {
          const picked = el.options.find(o => o.selected) || el.options[0];
          value = picked.value;
        }
      }
    },
    get textContent() { return text; },
    set textContent(v) { text = String(v ?? ""); },
    classList: {
      contains: c => classes.has(c), add: (...cs) => cs.forEach(c => c && classes.add(c)),
      remove: (...cs) => cs.forEach(c => classes.delete(c)),
      toggle(c, f) { const on = f === undefined ? !classes.has(c) : !!f; on ? classes.add(c) : classes.delete(c); return on; }
    },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    setAttribute(k, v) { attrs[k] = String(v); if (k === "id") el.id = String(v); },
    removeAttribute(k) { delete attrs[k]; },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k); },
    addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
    dispatchEvent(ev) { ev.target = ev.target || el; for (const fn of listeners[ev.type] || []) fn(ev); return true; },
    emit(type, target) { return el.dispatchEvent({ type: type, target: target || el }); },
    querySelectorAll(sel) { return sel === ".trace-source-filter" ? sourceBoxes : []; },
    querySelector() { return null; },
    closest(sel) { return sel && sel[0] === "." && classes.has(sel.slice(1)) ? el : null; },
    appendChild(child) { el.children.push(child); return child; },
    remove() {}, click() { el.emit("click"); }, focus() {}
  };
  return el;
}
const $ = id => nodes[id] || (nodes[id] = makeEl(SELECT_IDS.has(id) ? "select" : "div", id));
function addSourceBox(src, checked) {
  const box = makeEl("label", "");
  box.setAttribute("data-source", src); box.value = src; box.checked = checked !== false;
  sourceBoxes.push(box); return box;
}
const docListeners = {};
const document = Object.assign(makeEl("document", ""), {
  readyState: "complete", cookie: "", body: makeEl("body", ""), documentElement: makeEl("html", ""),
  getElementById: id => $(id),
  querySelector: sel => sel === '[data-flow-view="plan-review"]' ? flowTab : null,
  querySelectorAll: () => [],
  addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
  removeEventListener(type, fn) { docListeners[type] = (docListeners[type] || []).filter(f => f !== fn); },
  dispatchEvent(ev) { for (const fn of docListeners[ev.type] || []) fn(ev); return true; },
  createElement: tag => makeEl(tag, "")
});
const storage = { getItem: () => null, setItem() {}, removeItem() {} };
class CustomEvent { constructor(type, options) { this.type = type; this.detail = options && options.detail; } }
class Event { constructor(type, options) { this.type = type; this.detail = options && options.detail; } }
const window = Object.assign(makeEl("window", ""), {
  addEventListener(type, fn) { (winListeners[type] = winListeners[type] || []).push(fn); },
  dispatchEvent(ev) { for (const fn of winListeners[ev.type] || []) fn(ev); return true; },
  removeEventListener() {}, document, CustomEvent, Event, URLSearchParams,
  URL: { createObjectURL: () => "blob:mock", revokeObjectURL() {} }, AbortController, TextDecoder,
  navigator: {}, localStorage: storage, sessionStorage: storage, history: { replaceState() {} },
  location: { search: "", pathname: "/", hash: "" }, innerWidth: 1200,
  setTimeout() { return ++timerId; }, clearTimeout() {}, setInterval() { return ++timerId; },
  clearInterval() {}, matchMedia: () => ({ matches: false, addEventListener() {} })
});
window.window = window;
const response = (data, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => data, blob: async () => ({}) });
window.fetch = async (url, init = {}) => {
  calls.push({ url: String(url), method: init.method || "GET", signal: init.signal,
               headers: init.headers || null });
  const result = handle(String(url), init);
  if (result) return result;
  const query = new URLSearchParams(String(url).split("?")[1] || "");
  return response({ project_id: query.get("project") || query.get("project_id") || "A" });
};
const run = script => {
  vm.runInNewContext(script, window);
  if (legacyMode && window.__coopTraceUI) window.__coopTraceUI.setViewMode("legacy");
};
const settle = async (n = 8) => { for (let i = 0; i < n; i += 1) await wait(); };
const callsMatching = part => calls.filter(item => item.url.includes(part));
const lastUrl = part => { const hits = callsMatching(part); return hits.length ? hits[hits.length - 1].url : ""; };
const paramsOf = url => new URLSearchParams(String(url).split("?")[1] || "");
function statValue(html, key) {
  const hit = String(html).match(new RegExp('data-stat="' + key + '"[\\s\\S]*?<strong class="trace-stats-value">([^<]*)</strong>'));
  return hit ? hit[1] : "";
}
""".strip("\n")


def _run_t3_node(script: str, scenario: str, legacy: bool = True) -> str:
    """Execute a T3 scenario against a lightweight trace/plan Node browser harness."""
    source = (
        "const legacyMode = " + json.dumps(legacy) + ";\n" +
        "const script = " + json.dumps(script) + ";\n" + _T3_BROWSER
        + "\n(async()=>{\n" + scenario + "\n})().catch(e=>{console.error(e && e.stack || e);process.exitCode=1;});"
    )
    proc = subprocess.run(
        [_NODE, "-"], input=source, text=True, encoding="utf-8", capture_output=True, timeout=30
    )
    if proc.returncode:
        raise AssertionError(proc.stderr or proc.stdout)
    return proc.stdout.strip()


class _TagBalanceParser(HTMLParser):
    """Minimal HTML parser verifying balanced non-void element tags."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _VOID_TAGS:
            self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID_TAGS:
            return
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f"unexpected </{tag}> with stack {self.stack[-3:]}")
            return
        self.stack.pop()


class DashboardShellStylesTest(unittest.TestCase):
    """Checks for get_editorial_shell_css() visual tokens and layout rules."""

    def test_editorial_tokens_themes_and_motion(self) -> None:
        css = get_editorial_shell_css()
        for token in (
            ":root",
            '[data-theme="dark"]',
            "body.dark",
            "#f6f7f9",
            "#ffffff",
            "#f1f3f6",
            "#111827",
            "#4b5563",
            "#e2e8f0",
            "#0284c7",
            "#0b0f17",
            "#121826",
            "#1a2234",
            "#f1f5f9",
            "#94a3b8",
            "#263248",
            "--space-1: 4px",
            "--space-2: 8px",
            "--space-3: 12px",
            "--space-4: 16px",
            "--space-5: 24px",
            "prefers-reduced-motion: reduce",
            "tabular-nums",
            "min-height: 52px",
            ".project-quick-bar { display: none; }",
            ".kpi-grid",
        ):
            self.assertIn(token, css)

    def test_safety_bubble_and_mobile_safe_area(self) -> None:
        css = get_editorial_shell_css()
        for snippet in (
            "#simple-safety-alerts",
            "position: fixed;",
            "z-index: 1200;",
            "env(safe-area-inset-bottom, 0px)",
            "74px + env(safe-area-inset-bottom, 0px)",
            '#simple-safety-alerts[data-empty="1"]',
            "display: none !important;",
            ".safety-bubble-trigger",
            'data-alert-state="error"',
            "\u5b89\u5168\u72b6\u6001\u6682\u4e0d\u53ef\u6838\u9a8c",
            ".safety-bubble-popover",
            'data-expanded="1"',
            'data-expanded="0"',
        ):
            self.assertIn(snippet, css)

    def test_layouts_trace_styles_and_balanced_braces(self) -> None:
        css = get_editorial_shell_css()
        for selector in (
            ".master-detail-grid",
            "300px",
            "max-width: 900px",
            ".settings-shell",
            "220px",
            ".settings-pane",
            ".is-active",
            ".trace-shell",
            ".trace-toolbar",
            ".trace-tracks",
            ".trace-track-row",
            ".trace-bar",
            ".trace-inspector",
            "box-sizing: border-box",
            "overflow-x: clip",
        ):
            self.assertIn(selector, css)
        self.assertEqual(css.count("{"), css.count("}"))

    def test_52px_topbar_expert_menu_and_flow_view_tokens(self) -> None:
        css = get_editorial_shell_css()
        for snippet in (
            "max-height: 60px;",
            "overflow: visible;",
            "#topbar-expert-menu",
            ".topbar-expert-trigger",
            ".topbar-expert-popover",
            "z-index: 1100;",
            "#topbar-scheduler-shortcut",
            "#project-todo-pill",
            ".flow-subtabs",
            ".flow-link-btn",
            ".mobile-subtabs",
            ".mobile-subtab.is-active",
            ".mobile-subview.hidden",
            ".workbench-decision-bar",
            "body.ui-simple #topbar-expert-menu",
            "body.ui-simple #topbar-scheduler-shortcut",
            "body.ui-simple #archify-spec-link",
            "body.ui-simple #btn-trace-open-cost-diagnostics",
        ):
            self.assertIn(snippet, css)
        self.assertEqual(css.count("{"), css.count("}"))

    def test_sr_only_density_and_span_table_css(self) -> None:
        css = get_editorial_shell_css()
        for snippet in (
            ".sr-only",
            "clip: rect(0, 0, 0, 0);",
            '.trace-bar[data-density="compact"] .trace-bar-label',
            '.trace-bar[data-density="compact"] .trace-bar-dur',
            '.trace-bar[data-density="label"] .trace-bar-dur',
            '.trace-bar[data-density="full"] .trace-bar-dur',
            "text-overflow: ellipsis;",
            ".trace-compact-gap",
            "#trace-layout-mode",
            "#trace-span-table-wrap",
            "overflow-x: auto;",
            "max-width: 100%;",
            "min-width: 0;",
            ".trace-span-table",
            ".trace-span-row.is-selected",
            ".trace-badge.is-err",
            ".trace-task-context",
            ".trace-jump-btn",
            "#trace-jump-notice",
        ):
            self.assertIn(snippet, css)
        self.assertEqual(css.count("{"), css.count("}"))


class DashboardTraceUiTest(unittest.TestCase):
    """Checks for render_trace_timeline_pane_html() and client JS contracts."""

    def test_trace_pane_html_structure_and_fields(self) -> None:
        markup = render_trace_timeline_pane_html()
        for required in (
            'id="trace-timeline-panel"',
            'id="trace-tracks-canvas"',
            'id="trace-span-inspector"',
            'id="trace-export-btn"',
            'id="trace-diagnostics"',
            'id="trace-drift-banner"',
            'id="trace-zoom-out"',
            'id="trace-zoom-reset"',
            'id="trace-zoom-in"',
            'id="trace-refresh"',
            'id="trace-load-more"',
            "configured_model",
            "selected_model",
            "observed_model_id",
            "s5_evidence",
            "token_usage",
            "cost_estimate",
            "scheduling_decision",
            "unknown",
            "corrupt",
            "unreadable",
            "unlinked",
        ):
            self.assertIn(required, markup)
        for source in TRACE_SOURCES:
            self.assertIn(f'value="{source}"', markup)
        for ev_key in S5_EVIDENCE_KEYS:
            self.assertIn(f'data-evidence="{ev_key}"', markup)
        self.assertNotIn("$0.00", markup)

    def test_trace_pane_html_balanced_tags(self) -> None:
        parser = _TagBalanceParser()
        parser.feed(render_trace_timeline_pane_html())
        self.assertEqual(parser.errors, [])
        self.assertEqual(parser.stack, [])

    def test_trace_client_js_api_and_data_contracts(self) -> None:
        js = get_trace_timeline_client_js()
        for token in (
            "window.__coopTraceUI",
            "AbortController",
            "reqSeq",
            "/api/v1/trace/timeline",
            "/api/v1/trace/export",
            "limit=",
            "cursor=",
            "drifted",
            "coop-trace-",
            "X-Synodx-Session-Token",
            "Authorization",
            "Bearer ",
            "synodx_device_token",
            "configured_model",
            "selected_model",
            "observed_model_id",
            "s5_evidence",
            "token_usage",
            "cost_estimate",
            "scheduling_decision",
            "relation_type",
            "from_endpoint_id",
            "to_endpoint_id",
            "evidence_version",
            "function esc(",
        ):
            self.assertIn(token, js)
        self.assertNotIn("$0.00", js)

    def test_trace_client_js_has_no_unsafe_injection_patterns(self) -> None:
        js = get_trace_timeline_client_js()
        banned_patterns = (
            r"\beval\s*\(",
            r"\bnew\s+Function\s*\(",
            r"\bdocument\.write\s*\(",
            r"\binsertAdjacentHTML\s*\(",
            r"\.outerHTML\b",
            r"<\s*/?\s*script\b",
            r"javascript:",
            r"\bon[a-z]+\s*=",
        )
        for pattern in banned_patterns:
            self.assertIsNone(re.search(pattern, js, re.IGNORECASE), pattern)
        self.assertNotIn(
            "onclick=",
            render_trace_timeline_pane_html().lower(),
        )

    def test_trace_pane_has_layout_mode_table_and_task_context(self) -> None:
        markup = render_trace_timeline_pane_html()
        for token in (
            'id="trace-layout-mode"',
            'aria-label="Trace Layout Mode"',
            '<option value="timeline" selected>真实时间轴</option>',
            '<option value="compact">紧凑序列</option>',
            'id="trace-span-table-wrap"',
            'id="trace-task-context"',
            'class="trace-inspector-subtitle',
        ):
            self.assertIn(token, markup)

    def test_trace_client_js_named_helpers_and_jump_guards(self) -> None:
        js = get_trace_timeline_client_js()
        for token in (
            "function computeBarDensity(", "function computeCompactLayout(",
            "function formatExecutionAndVerdict(", "function renderSpanTable(",
            "function renderInspectorTaskContext(", "function jumpToPlanReview(",
            "data-density=", "data-track-id=", "trace-jump-plan-review",
            "trace-jump-notice", "plan_anchor_digest", "complete_scan",
            "ambiguous_plan_id", "unverified_plan_id_uniqueness",
            "semantic_anchor", "plan_sha256", "已提交", "评审中 / 未知",
            "任务详情（Task Context）", "空闲 ", "display_title",
        ):
            self.assertIn(token, js)
        self.assertNotIn('loadPlan(planId, "")', js)

    def test_layer6_isolation_and_function_line_limits(self) -> None:
        targets = (
            _REPO_ROOT / "synodx" / "dashboard_shell_styles.py",
            _REPO_ROOT / "synodx" / "dashboard_trace_ui.py",
            _REPO_ROOT / "tests" / "test_dashboard_trace_and_shell_ui.py",
        )
        for path in targets:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            if path.parent.name == "synodx":
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            self.assertFalse(alias.name.startswith("synodx"))
                    if isinstance(node, ast.ImportFrom):
                        mod = node.module or ""
                        self.assertFalse(mod.startswith("synodx"))
                        self.assertEqual(node.level, 0)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    span = (node.end_lineno or node.lineno) - node.lineno + 1
                    self.assertLessEqual(span, 100, f"{path.name}:{node.name} is {span} lines")
                    if path.name.startswith("test_") and node.name.startswith("test_"):
                        self.assertLessEqual(span, 60, f"{node.name} is {span} lines")


@unittest.skipUnless(_NODE, "node runtime is required")
class DashboardRuntimeRegressionTests(unittest.TestCase):
    """Node runtime regressions for WP-F2A R2 audit findings."""

    def test_f2a01_project_switch_clears_trace_canvas_before_fetch(self) -> None:
        self.assertEqual(_run_node(get_trace_timeline_client_js(), _F2A01_SCENARIO), "ok")

    def test_f2a02_single_trace_fetch_and_retry_on_reentry(self) -> None:
        script = "\n".join((get_dashboard_client_js(), get_trace_timeline_client_js(), _SHELL_JS))
        self.assertEqual(_run_node(script, _F2A02_SCENARIO), "ok")

    def test_f2a03_scheduler_shortcut_event_isolation_and_project_reset(self) -> None:
        self.assertEqual(_run_node(get_dashboard_client_js(), _F2A03_SCENARIO), "ok")

    def test_f2a04_workbench_needs_count_resets_on_clear_and_fail(self) -> None:
        self.assertEqual(_run_node(get_simple_mode_client_js(), _F2A04_SCENARIO), "ok")


_T3_UNTIMED_SCENARIO = r"""
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans: [
      {span_id:"span-untimed", source_kind:"project_stage", label:"Stage Untimed", ts_ms:0},
      {span_id:"span-relative", source_kind:"cli_dispatch", label:"Relative Span", start_ms:0, end_ms:10},
      {span_id:"span-2026", source_kind:"cli_dispatch", label:"Real Span", start_ms:1780272000000, end_ms:1780272001000}
    ],
    tracks: [{track_id:"cli_dispatch", label:"CLI"}, {track_id:"project_stage", label:"Stage"}],
    flows: [], diagnostics: {}, pagination: {has_more:false, next_cursor:null}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{completed_tasks:1}, watched_exec_runs:{total:0}});
  return null;
};
run(script); await wait();
await window.__coopTraceUI.reload("proj-a");
const canvasHtml = $("trace-tracks-canvas").innerHTML;
const strip = $("trace-untimed-strip");
assert.match(canvasHtml, /Relative Span/);
assert.doesNotMatch(canvasHtml, /Stage Untimed/);
assert.equal(strip.hidden, false);
assert.match(strip.innerHTML, /Stage Untimed/);
assert.match(strip.innerHTML, /trace-untimed-chip/);
const tableHtml = $("trace-span-table-wrap").innerHTML;
assert.match(tableHtml, /Stage Untimed/);
assert.match(tableHtml, /无时序/);
const chip = { getAttribute: k => k === "data-span-id" ? "span-untimed" : null, closest: sel => sel === ".trace-untimed-chip" ? chip : null };
strip.emit("click", chip);
assert.match($("trace-span-inspector").innerHTML, /Stage Untimed/);
assert.match($("trace-span-inspector").innerHTML, /id="trace-task-context"/);
console.log("ok");
"""

_T3_2026_SCENARIO = r"""
const base = Date.UTC(2026, 5, 1, 12, 0, 0);
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans: [
      {span_id:"stage-0", source_kind:"project_stage", label:"Stage Zero", ts_ms:0},
      {span_id:"s1", source_kind:"cli_dispatch", label:"Span One", start_ms:base, end_ms:base + 1000},
      {span_id:"s2", source_kind:"cli_dispatch", label:"Span Two", start_ms:base + 4000, end_ms:base + 6000},
      {span_id:"s3", source_kind:"cli_dispatch", label:"Span Three", start_ms:base + 9000, end_ms:base + 10000}
    ],
    tracks: [{track_id:"cli_dispatch", label:"CLI"}], flows: [], diagnostics: {}, pagination: {}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{completed_tasks:2}, watched_exec_runs:{total:0}});
  return null;
};
run(script); await wait();
await window.__coopTraceUI.reload("proj-a");
const canvasHtml = $("trace-tracks-canvas").innerHTML;
assert.match(canvasHtml, /trace-time-axis/);
assert.doesNotMatch(canvasHtml, new RegExp(String(base)));
assert.match(canvasHtml, /跨度/);
assert.match(canvasHtml, /(ms|s|m|h)/);
const lefts = [...canvasHtml.matchAll(/<button type="button" class="trace-bar[^"]*"[^>]*style="left:([\d.]+)%/g)]
  .map(m => Number(m[1]));
assert.equal(lefts.length, 3);
assert.ok(Math.min(...lefts) < 5, "first span should start near left edge: " + lefts.join(","));
assert.ok(lefts.some(v => v > 20 && v < 99), "spans should spread across canvas: " + lefts.join(","));
assert.ok(!lefts.every(v => v > 95));
assert.match($("trace-untimed-strip").innerHTML, /Stage Zero/);
console.log("ok");
"""

_T3_SUBROW_SCENARIO = r"""
const base = Date.UTC(2026, 5, 1, 12, 0, 0);
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans: [
      {span_id:"span-a", source_kind:"cli_dispatch", endpoint_id:"ep-a", label:"Long A", start_ms:base, duration_ms:10000},
      {span_id:"span-b", source_kind:"cli_dispatch", endpoint_id:"ep-b", label:"Near B", start_ms:base + 20, duration_ms:8000},
      {span_id:"span-c", source_kind:"cli_dispatch", endpoint_id:"ep-c", label:"Late C", start_ms:base + 9000, duration_ms:1000}
    ],
    tracks: [{track_id:"cli_dispatch", label:"CLI"}],
    flows: [{relation_type:"reviews", from_endpoint_id:"ep-a", to_endpoint_id:"ep-b", evidence_version:"v1"}],
    diagnostics: {}, pagination: {}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{completed_tasks:1}, watched_exec_runs:{total:0}});
  return null;
};
run(script); await wait();
await window.__coopTraceUI.reload("proj-a");
let canvasHtml = $("trace-tracks-canvas").innerHTML;
const bars = [...canvasHtml.matchAll(/class="trace-bar[^"]*"[^>]*data-span-id="([^"]+)"[^>]*data-sub-row="(\d+)"[^>]*style="left:([\d.]+)%;width:([\d.]+)%;top:(\d+)px;"/g)]
  .map(m => ({id:m[1], subRow:Number(m[2]), left:Number(m[3]), width:Number(m[4]), top:Number(m[5])}));
assert.equal(bars.length, 3, canvasHtml);
const barA = bars.find(b => b.id === "span-a"), barB = bars.find(b => b.id === "span-b"), barC = bars.find(b => b.id === "span-c");
assert.equal(barA.subRow, 0);
assert.equal(barB.subRow, 1);
// 第 3 条的外置标签与第 2 条像素区间碰撞，换到第 3 子行共 3 行。
assert.equal(barC.subRow, 2);
assert.equal(barB.top, 46);
assert.equal(barC.top, 84);
assert.match(canvasHtml, /data-sub-rows="3"/);
assert.match(canvasHtml, /height:114px/);
for (let i = 0; i < bars.length; i += 1) {
  for (let j = i + 1; j < bars.length; j += 1) {
    if (bars[i].subRow !== bars[j].subRow) continue;
    const separated = bars[i].left + bars[i].width <= bars[j].left + 0.06 || bars[j].left + bars[j].width <= bars[i].left + 0.06;
    assert.ok(separated, "overlap on subRow " + bars[i].subRow + ": " + JSON.stringify([bars[i], bars[j]]));
  }
}
const barStub = { getAttribute: k => k === "data-span-id" ? "span-a" : null, closest: sel => sel === ".trace-bar" ? barStub : null };
$("trace-tracks-canvas").emit("click", barStub);
canvasHtml = $("trace-tracks-canvas").innerHTML;
assert.match(canvasHtml, /trace-flow-svg/);
assert.match(canvasHtml, /class="trace-flow-path"/);
assert.match(canvasHtml, /19\.0/);
assert.match(canvasHtml, /57\.0/);
console.log("ok");
"""

_T3_QUERY_SCENARIO = r"""
addSourceBox("cli_dispatch", true); addSourceBox("watched_exec", true);
for (const s of ["mobile_turn","session_ledger","plan_review","project_stage","trellis_spec"]) addSourceBox(s, true);
let timelineIndex = 0;
handle = url => {
  if (url.includes("/trace/timeline")) {
    timelineIndex += 1;
    return response({
      spans: [{span_id:"sp-" + timelineIndex, source_kind:"cli_dispatch", label:"Span", ts_ms:1780272000000, duration_ms:10}],
      tracks: [{track_id:"cli_dispatch", label:"CLI"}], flows: [], diagnostics: {},
      pagination: {next_cursor:"cur-2", has_more:true}
    });
  }
  if (url.includes("/trace/export")) return response({traceEvents:[], rawEvents:true});
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{completed_tasks:1}, watched_exec_runs:{total:0}});
  return null;
};
run(script); await wait();
await window.__coopTraceUI.reload("proj-a");
let p = paramsOf(lastUrl("/trace/timeline"));
assert.equal(p.get("project"), "proj-a");
assert.equal(p.get("project_id"), "proj-a");
assert.equal(p.get("limit"), "50");
assert.equal(p.get("order"), "latest");
assert.ok(p.get("sources").split(",").includes("watched_exec"));
assert.equal(p.get("cursor"), null);
const traceCall = callsMatching("/trace/timeline").slice(-1)[0];
const statCall = callsMatching("/analytics").slice(-1)[0];
assert.ok(statCall.url.includes("window_days=7"));
assert.ok(statCall.url.includes("project_id=proj-a"));
assert.equal(traceCall.signal, statCall.signal, "stats should share reload abort signal");
const watchedBox = sourceBoxes.find(b => b.getAttribute("data-source") === "watched_exec");
watchedBox.checked = false;
watchedBox.emit("change");
await settle();
p = paramsOf(lastUrl("/trace/timeline"));
assert.equal(p.get("order"), "latest");
assert.equal(p.get("limit"), "50");
assert.ok(!p.get("sources").split(",").includes("watched_exec"));
assert.equal(p.get("cursor"), null);
const orderSelect = $("trace-order-select");
orderSelect.value = "asc";
orderSelect.emit("change");
await settle();
p = paramsOf(lastUrl("/trace/timeline"));
assert.equal(p.get("order"), "asc");
assert.equal(p.get("limit"), "50");
assert.ok(!p.get("sources").split(",").includes("watched_exec"));
assert.equal(p.get("cursor"), null);
const beforeMore = callsMatching("/trace/timeline").length;
$("trace-load-more").emit("click");
await settle();
assert.ok(callsMatching("/trace/timeline").length > beforeMore);
p = paramsOf(lastUrl("/trace/timeline"));
assert.equal(p.get("order"), "asc");
assert.equal(p.get("cursor"), "cur-2");
assert.ok(!p.get("sources").split(",").includes("watched_exec"));
assert.equal(p.get("limit"), "50");
await window.__coopTraceUI.exportJson("proj-a");
const exportUrl = lastUrl("/trace/export");
assert.ok(exportUrl.startsWith("/api/v1/trace/export?"));
p = paramsOf(exportUrl);
assert.equal(p.get("project"), "proj-a");
assert.equal(p.get("project_id"), "proj-a");
assert.equal(p.get("limit"), null);
assert.equal(p.get("order"), "asc");
assert.ok(!p.get("sources").split(",").includes("watched_exec"));
assert.equal(p.get("cursor"), null);
console.log("ok");
"""

_T3_STATS_SCENARIO = r"""
const timeline = {spans:[{span_id:"s1", source_kind:"cli_dispatch", label:"S", ts_ms:1780272000000, duration_ms:10}], tracks:[], flows:[], diagnostics:{}, pagination:{}};
let mode = "owner";
handle = url => {
  if (url.includes("/trace/timeline")) return response(timeline);
  if (url.includes("/analytics")) {
    if (mode === "owner") return response({
      project_id: paramsOf(url).get("project_id") || "proj-a",
      task_summary: {completed_tasks:3, succeeded_tasks:2, failed_tasks:1, task_success_rate:0.6667, p50_task_duration_ms:1234.5, in_progress_tasks:1, cancelled_tasks:1, known_free_call_share:0.5, free_share_known_count:1, free_share_total_known:2, audit_calls:2, audit_succeeded:2, audit_failed:0},
      watched_exec_runs: {total:4, succeeded:3, failed:1, timed_out:0, cancelled:0, p50_duration_ms:42},
      cost_summary: {known_count:2, total_count:3, cost_source:"partial"},
      token_summary: {token_covered_count:1, total_count:3, usage_source:"runtime_reported"}
    });
    if (mode === "retry") return response({
      project_id: paramsOf(url).get("project_id") || "proj-a",
      task_summary: {completed_tasks:1, succeeded_tasks:1, failed_tasks:0, task_success_rate:1.0, p50_task_duration_ms:250, in_progress_tasks:2, cancelled_tasks:0, known_free_call_share:0, free_share_known_count:0, free_share_total_known:1, audit_calls:0, audit_succeeded:0, audit_failed:0},
      watched_exec_runs: {total:0, succeeded:0, failed:0, timed_out:0, cancelled:0, p50_duration_ms:null},
      cost_summary: {known_count:1, total_count:1, cost_source:"pricing_table"},
      token_summary: {token_covered_count:0, total_count:1, usage_source:"unknown"}
    });
    if (mode === "viewer") return response({
      project_id: paramsOf(url).get("project_id") || "proj-a",
      redacted: true, viewer: true,
      task_summary: {completed_tasks:5, succeeded_tasks:4, failed_tasks:1, task_success_rate:0.8, p50_task_duration_ms:null, in_progress_tasks:0, cancelled_tasks:2, known_free_call_share:null, free_share_known_count:0, free_share_total_known:0, audit_calls:0, audit_succeeded:0, audit_failed:0},
      watched_exec_runs: {total:2, succeeded:1, failed:1, timed_out:0, cancelled:0, p50_duration_ms:null},
      cost_summary: {cost_coverage_bucket:"partial", total_count:3, redacted:true},
      token_summary: {token_coverage_bucket:"full", total_count:3, redacted:true}
    });
    if (mode === "forbidden") return response({error:"forbidden"}, 403);
    if (mode === "network") throw new Error("network_down");
  }
  return null;
};
run(script); await wait();
await window.__coopTraceUI.reload("proj-a");
const box = $("trace-completion-stats");
assert.equal(box.getAttribute("data-stats-state"), "ready");
const ownerHtml = box.innerHTML;
assert.equal(statValue(ownerHtml, "completed_tasks"), "3");
assert.equal(statValue(ownerHtml, "task_success_rate"), "2 / 1 (66.7%)");
assert.equal(statValue(ownerHtml, "p50_task_duration_ms"), "1.23s");
assert.equal(statValue(ownerHtml, "in_progress_tasks"), "1");
assert.equal(statValue(ownerHtml, "cancelled_tasks"), "1");
assert.equal(statValue(ownerHtml, "known_free_call_share"), "50.0% (1/2)");
assert.equal(statValue(ownerHtml, "audit_calls"), "2 (ok 2 / fail 0)");
assert.equal(statValue(ownerHtml, "watched_exec_runs_total"), "4");
assert.equal(statValue(ownerHtml, "cost_token_coverage"), "cost=2/3 (partial) · token=1/3 (runtime_reported)");
assert.ok(!ownerHtml.includes("$0.0000"));
mode = "retry";
await window.__coopTraceUI.reload("proj-a");
assert.equal(statValue(box.innerHTML, "completed_tasks"), "1");
assert.equal(statValue(box.innerHTML, "in_progress_tasks"), "2");
assert.equal(statValue(box.innerHTML, "task_success_rate"), "1 / 0 (100.0%)");
mode = "viewer";
await window.__coopTraceUI.reload("proj-a");
const viewerHtml = box.innerHTML;
assert.equal(statValue(viewerHtml, "completed_tasks"), "5");
assert.equal(statValue(viewerHtml, "p50_task_duration_ms"), "—");
assert.equal(statValue(viewerHtml, "known_free_call_share"), "—");
assert.equal(statValue(viewerHtml, "in_progress_tasks"), "0");
assert.equal(statValue(viewerHtml, "watched_exec_runs_total"), "2");
assert.equal(statValue(viewerHtml, "cost_token_coverage"), "cost=partial [redacted] · token=full [redacted]");
assert.match(viewerHtml, /redacted/);
assert.ok(!viewerHtml.includes("$0.0000"));
for (const failureMode of ["forbidden", "network"]) {
  mode = failureMode;
  await window.__coopTraceUI.reload("proj-a");
  assert.equal(box.getAttribute("data-stats-state"), "error", failureMode);
  assert.equal(statValue(box.innerHTML, "completed_tasks"), "—", failureMode);
  assert.equal(statValue(box.innerHTML, "task_success_rate"), "—", failureMode);
  assert.ok(!box.innerHTML.includes("$0.0000"), failureMode);
}
console.log("ok");
"""

_T3_LIVE_SCENARIO = r"""
const sha = "a".repeat(64);
handle = url => {
  if (url.includes("/trace/timeline")) return response({spans:[{span_id:"s1", source_kind:"cli_dispatch", label:"S", ts_ms:1780272000000, duration_ms:10}], tracks:[], flows:[], diagnostics:{}, pagination:{}});
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{completed_tasks:1}, watched_exec_runs:{total:0}});
  if (url.includes("/api/v1/plan-reviews?")) return response({
    schema:"plan-cross-review-projection/1", project_id:"proj-a",
    plans:[{plan_id:"plan-1", title:"Plan One", plan_sha256:sha, state:"r1_blind", blind_r1_redacted:true, r1_sealed:false}],
    complete_scan:true, conflicting_plan_ids:[], conflicting_plan_count:0,
    pagination:{offset:0,limit:32,total_plans:1,scanned_dirs:1,total_request_dirs:1,complete_scan:true,has_more:false,next_offset:null},
    diagnostics:{warnings:[]}
  });
  if (url.includes("/api/v1/plan-reviews/")) return response({plan_id:"plan-1", plan_sha256:sha, state:"r1_blind", blind_r1_redacted:true, r1_sealed:false});
  return null;
};
run(script); await wait();
await window.__coopTraceUI.reload("proj-a");
await window.__coopPlanReviewUI.reload("proj-a");
await settle();
const count = part => callsMatching(part).length;
const before = {trace: count("/trace/timeline"), stats: count("/analytics"), list: count("/api/v1/plan-reviews?"), detail: count("/api/v1/plan-reviews/")};
window.dispatchEvent(new CustomEvent("coop:telemetry-updated", {detail:{project_id:"proj-b", revision:"x"}}));
await settle();
assert.equal(count("/trace/timeline"), before.trace);
assert.equal(count("/api/v1/plan-reviews?"), before.list);
window.dispatchEvent(new CustomEvent("coop:telemetry-updated", {detail:{project_id:"proj-a", revision:"r1"}}));
await settle();
assert.equal(count("/trace/timeline"), before.trace + 1);
assert.equal(count("/analytics"), before.stats + 1);
assert.equal(count("/api/v1/plan-reviews?"), before.list + 1);
assert.equal(count("/api/v1/plan-reviews/"), before.detail + 1);
const afterTelemetry = {trace: count("/trace/timeline"), stats: count("/analytics"), list: count("/api/v1/plan-reviews?"), detail: count("/api/v1/plan-reviews/")};
window.dispatchEvent(new CustomEvent("coop:turns-updated"));
await settle();
assert.equal(count("/trace/timeline"), afterTelemetry.trace + 1);
assert.equal(count("/analytics"), afterTelemetry.stats + 1);
assert.equal(count("/api/v1/plan-reviews?"), afterTelemetry.list + 1);
assert.equal(count("/api/v1/plan-reviews/"), afterTelemetry.detail + 1);
$("plan-review-panel").hidden = true;
const beforeHidden = {trace: count("/trace/timeline"), list: count("/api/v1/plan-reviews?")};
window.dispatchEvent(new CustomEvent("coop:turns-updated"));
await settle();
assert.equal(count("/trace/timeline"), beforeHidden.trace + 1);
assert.equal(count("/api/v1/plan-reviews?"), beforeHidden.list);
$("plan-review-panel").hidden = false;
console.log("ok");
"""

_T3_PLAN_PAGINATION_SCENARIO = r"""
const sha1="1".repeat(64), sha2="2".repeat(64), sha3="3".repeat(64), sha4="4".repeat(64);
handle = url => {
  if (url.includes("/api/v1/plan-reviews?")) {
    if (url.includes("offset=2")) return response({
      schema:"plan-cross-review-projection/1", project_id:"proj-a",
      plans:[{plan_id:"plan-3", title:"Plan 3", plan_sha256:sha3},{plan_id:"plan-4", title:"Plan 4", plan_sha256:sha4}],
      complete_scan:true, conflicting_plan_ids:[], conflicting_plan_count:0,
      pagination:{offset:2,limit:32,total_plans:4,scanned_dirs:4,total_request_dirs:4,complete_scan:true,has_more:false,next_offset:null}, diagnostics:{warnings:[]}
    });
    return response({
      schema:"plan-cross-review-projection/1", project_id:"proj-a",
      plans:[{plan_id:"plan-1", title:"Plan 1", plan_sha256:sha1},{plan_id:"plan-2", title:"Plan 2", plan_sha256:sha2}],
      complete_scan:true, conflicting_plan_ids:[], conflicting_plan_count:0,
      pagination:{offset:0,limit:32,total_plans:4,scanned_dirs:4,total_request_dirs:4,complete_scan:true,has_more:true,next_offset:2}, diagnostics:{warnings:[]}
    });
  }
  if (url.includes("/api/v1/plan-reviews/")) return response({plan_id:"plan-1", plan_sha256:sha1, state:"r1_blind", blind_r1_redacted:true, r1_sealed:false, complete_scan:true});
  return null;
};
run(script); await wait();
const moreBtn = $("plan-review-load-more");
moreBtn.hidden = true;
const banner = $("plan-review-diagnostic-banner");
banner.hidden = false;
await window.__coopPlanReviewUI.reload("proj-a");
await settle();
const firstList = callsMatching("/api/v1/plan-reviews?")[0].url;
assert.ok(firstList.includes("/api/v1/plan-reviews?project=proj-a"), firstList);
assert.ok(firstList.includes("offset=0") && firstList.includes("limit=32"), firstList);
const firstDetail = callsMatching("/api/v1/plan-reviews/")[0].url;
assert.ok(firstDetail.includes("plan_sha256=" + sha1), firstDetail);
assert.equal(moreBtn.hidden, false);
assert.equal(moreBtn.textContent, "加载更多计划");
assert.match($("plan-review-pagination-info").textContent, /已加载 2 \/ 4/);
assert.match($("plan-review-pagination-info").textContent, /扫描进度 4\/4/);
assert.equal(banner.hidden, true);
await window.__coopPlanReviewUI.loadMorePlans();
const listCalls = callsMatching("/api/v1/plan-reviews?");
const moreUrl = listCalls[listCalls.length - 1].url;
assert.ok(moreUrl.includes("offset=2") && moreUrl.includes("limit=32"), moreUrl);
assert.ok(moreUrl.includes("project=proj-a"), moreUrl);
assert.equal(moreBtn.hidden, true);
assert.match($("plan-review-pagination-info").textContent, /已加载 4 \/ 4/);
const selHtml = $("plan-review-select").innerHTML;
assert.ok(selHtml.includes("plan-3") && selHtml.includes("plan-4"), selHtml);
console.log("ok");
"""

_T3_PLAN_DIAGNOSTICS_SCENARIO = r"""
const shaA = "a".repeat(64), shaB = "b".repeat(64), shaC = "c".repeat(64);
let mode = "conflict";
handle = url => {
  if (url.includes("/api/v1/plan-reviews?")) {
    if (mode === "conflict") return response({
      schema:"plan-cross-review-projection/1", project_id:"proj-a", plan_count:2,
      plans:[
        {plan_id:"plan-dup", title:"Dup", plan_sha256:shaA, state:"r1_blind", conflicting:true, blind_r1_redacted:true, r1_sealed:false},
        {plan_id:"plan-dup", title:"Dup", plan_sha256:shaB, state:"approved", conflicting:true, has_approval_receipt:true}
      ],
      complete_scan:true, conflicting_plan_ids:["plan-dup"], conflicting_plan_count:1,
      pagination:{offset:0,limit:32,total_plans:2,scanned_dirs:2,total_request_dirs:2,complete_scan:true,has_more:false,next_offset:null},
      diagnostics:{warnings:["plan_id_version_conflict"],version_conflict_count:1}
    });
    if (mode === "trunc") return response({
      schema:"plan-cross-review-projection/1", project_id:"proj-a", plan_count:1,
      plans:[{plan_id:"plan-trunc", title:"Trunc", plan_sha256:shaC, state:"approved", conflicting:false}],
      complete_scan:false, conflicting_plan_ids:[], conflicting_plan_count:0,
      pagination:{offset:0,limit:32,total_plans:1,scanned_dirs:2,total_request_dirs:3,complete_scan:false,has_more:false,next_offset:null},
      diagnostics:{truncated:true,warnings:["plan_ledger_scan_truncated","unverified_plan_id_uniqueness"]}
    });
    if (mode === "missing") return response({
      schema:"plan-cross-review-projection/1", project_id:"proj-a", plan_count:1,
      plans:[{plan_id:"plan-missing", title:"Missing", plan_sha256:shaA, state:"approved"}],
      complete_scan:false,
      pagination:{offset:0,limit:32,total_plans:1,scanned_dirs:1,total_request_dirs:2,complete_scan:false,has_more:false,next_offset:null},
      diagnostics:{warnings:[]}
    });
  }
  if (url.includes("/api/v1/plan-reviews/")) {
    if (mode === "conflict") {
      if (url.includes("plan_sha256=" + shaB)) return response({
        plan_id:"plan-dup", plan_sha256:shaB, state:"approved", blind_r1_redacted:false, r1_sealed:true,
        approval_receipt:{schema:"plan-approval-receipt/1", status:"approved", receipt_digest:"digest-xyz-1234567890"},
        r1_submitted_count:2, open_blockers_count:0, complete_scan:true, ambiguous_plan_id:false
      });
      return response({
        schema:"plan-cross-review-detail/1", plan_id:"plan-dup", plan:null, complete_scan:true,
        ambiguous_plan_id:true, conflicting_version_count:2, conflicting_plan_sha256s:[shaA,shaB],
        diagnostics:{warnings:["plan_id_version_conflict"]}
      });
    }
    if (mode === "trunc") return response({
      schema:"plan-cross-review-detail/1", plan_id:"plan-trunc", plan:null, complete_scan:false,
      unverified_plan_id_uniqueness:true, ambiguous_plan_id:false, matched_version_count:1,
      matched_plan_sha256s:[shaC], diagnostics:{warnings:["plan_ledger_scan_truncated","unverified_plan_id_uniqueness"]}
    });
    if (mode === "missing") return response({
      error:"plan_not_found_in_scanned_window", code:"plan_not_found_in_scanned_window",
      plan_id:"plan-missing", scan_incomplete:true, complete_scan:false,
      diagnostics:{warnings:["plan_ledger_scan_truncated"]}
    }, 404);
  }
  return null;
};
run(script); await wait();
const banner = $("plan-review-diagnostic-banner");
banner.hidden = true;
await window.__coopPlanReviewUI.reload("proj-a");
await settle();
assert.equal(banner.hidden, false);
assert.match(banner.innerHTML, /ambiguous_plan_id/);
assert.match(banner.innerHTML, /plan_sha256/);
assert.match(banner.innerHTML, /同名/);
const firstDetail = lastUrl("/api/v1/plan-reviews/");
assert.ok(firstDetail.includes("plan_sha256=" + shaA), firstDetail);
const selHtml = $("plan-review-select").innerHTML;
assert.ok(selHtml.includes("plan-dup::" + shaA), selHtml);
assert.ok(selHtml.includes("plan-dup::" + shaB), selHtml);
const sel = $("plan-review-select");
sel.value = "plan-dup::" + shaB;
sel.emit("change");
await settle();
const exactDetail = lastUrl("/api/v1/plan-reviews/");
assert.ok(exactDetail.includes("plan_sha256=" + shaB), exactDetail);
const receiptHtml = $("plan-review-receipt").innerHTML;
assert.match(receiptHtml, /approved/);
assert.match(receiptHtml, /plan-approval-receipt\/1/);
assert.match(receiptHtml, /digest-xyz-1234567890/);
mode = "trunc";
await window.__coopPlanReviewUI.reload("proj-a");
await settle();
assert.equal(banner.hidden, false);
assert.match(banner.innerHTML, /unverified_plan_id_uniqueness/);
assert.match(banner.innerHTML, /plan_ledger_scan_truncated/);
assert.match(banner.innerHTML, /scan_incomplete/);
assert.match(banner.innerHTML, /complete_scan=false/);
const truncDetail = lastUrl("/api/v1/plan-reviews/");
assert.ok(truncDetail.includes("plan_sha256=" + shaC), truncDetail);
mode = "missing";
await window.__coopPlanReviewUI.reload("proj-a");
await settle();
assert.equal(banner.hidden, false);
assert.match(banner.innerHTML, /scan_incomplete/);
assert.match($("plan-review-r1-list").innerHTML, /404/);
console.log("ok");
"""

_REAL_PLAN_SHA = "a" * 64
_REAL_BLIND_SHA = "b" * 64
_REAL_BASE_COMMIT = "c" * 40
_REAL_GOAL_DIGEST = "goal-t3-r2-real"


def _r1_submission(seat: str, family: str, plan_sha: str, verdict: str = "PASS",
                   findings: list | None = None) -> dict:
    return {
        "seat": seat,
        "origin_family": family,
        "actor_id": "actor-" + seat.lower(),
        "capability_tier": "tier_s1",
        "plan_sha256": plan_sha,
        "verdict": verdict,
        "findings": findings or [],
    }


def _real_plan_projections() -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "project"
        root.mkdir()
        ledger = root / "plan-review-ledger.json"
        receipt = root / "plan-approval-receipt.json"
        now = 1000
        approved_id = "plan-real-approved"
        freeze_plan_candidate(
            ledger, plan_id=approved_id, plan_sha256=_REAL_PLAN_SHA,
            base_commit=_REAL_BASE_COMMIT, goal_digest=_REAL_GOAL_DIGEST,
            acceptance_criteria=["criterion-1"],
            required_seats=["REVIEW-1", "REVIEW-2", "SUP-1"],
            tainted_families=["author-family"], cross_review_mode="on_disagreement",
            now_ts=now,
        )
        start_blind_round1(ledger, plan_id=approved_id, now_ts=now + 1)
        finding = {
            "finding_id": "R1-MINOR-REAL-1", "severity": "Minor",
            "category": "contract", "claim": "REAL_ENGINE_CLAIM_T3",
            "evidence": "line 1", "suggested_fix": "keep contract",
        }
        submit_r1_review(
            ledger, plan_id=approved_id,
            submission=_r1_submission("REVIEW-1", "family-a", _REAL_PLAN_SHA, "PASS", [finding]),
            now_ts=now + 2,
        )
        submit_r1_review(
            ledger, plan_id=approved_id,
            submission=_r1_submission("REVIEW-2", "family-b", _REAL_PLAN_SHA),
            now_ts=now + 3,
        )
        submit_r1_review(
            ledger, plan_id=approved_id,
            submission=_r1_submission("SUP-1", "family-c", _REAL_PLAN_SHA),
            now_ts=now + 4,
        )
        seal_r1_and_start_r2(ledger, plan_id=approved_id, now_ts=now + 5)
        finalize_plan_review(
            ledger, plan_id=approved_id, receipt_path=receipt, now_ts=now + 6)
        blind_id = "plan-real-blind"
        freeze_plan_candidate(
            ledger, plan_id=blind_id, plan_sha256=_REAL_BLIND_SHA,
            base_commit=_REAL_BASE_COMMIT, goal_digest=_REAL_GOAL_DIGEST,
            acceptance_criteria=["criterion-1"],
            required_seats=["REVIEW-1", "REVIEW-2"],
            tainted_families=["author-family"], cross_review_mode="on_disagreement",
            now_ts=now + 10,
        )
        start_blind_round1(ledger, plan_id=blind_id, now_ts=now + 11)
        secret_finding = {
            "finding_id": "R1-BLOCK-REAL-1", "severity": "Blocker",
            "category": "contract", "claim": "BLIND_ENGINE_SECRET_T3",
            "evidence": "line 9", "suggested_fix": "seal first",
        }
        submit_r1_review(
            ledger, plan_id=blind_id,
            submission=_r1_submission(
                "REVIEW-1", "family-a", _REAL_BLIND_SHA,
                "CHANGES_REQUESTED", [secret_finding]),
            now_ts=now + 12,
        )
        merged = load_merged_plan_review_ledger(root, primary_ledger_path=ledger)
        by_id = {entry["plan_id"]: entry for entry in merged["entries"]}
        return {
            "owner_approved": _project_plan(by_id[approved_id], approved_id, "owner"),
            "viewer_approved": _project_plan(by_id[approved_id], approved_id, "viewer"),
            "owner_blind": _project_plan(by_id[blind_id], blind_id, "owner"),
            "viewer_blind": _project_plan(by_id[blind_id], blind_id, "viewer"),
        }


def _plan_projection_scenario(projections: dict) -> str:
    return "const P = " + json.dumps(projections, ensure_ascii=False) + ";\n" + r"""
let current = P.owner_approved;
handle = url => {
  if (url.includes('/api/v1/plan-reviews?')) return response({
    schema:'plan-cross-review-projection/1', project_id:'proj-a', plans:[current],
    complete_scan:true, conflicting_plan_ids:[], conflicting_plan_count:0,
    pagination:{offset:0,limit:32,total_plans:1,scanned_dirs:1,total_request_dirs:1,complete_scan:true,has_more:false,next_offset:null},
    diagnostics:{warnings:[]}
  });
  if (url.includes('/api/v1/plan-reviews/')) return response(current);
  return null;
};
run(script); await wait();
await window.__coopPlanReviewUI.reload('proj-a'); await settle();
assert.equal($('plan-review-state').textContent, 'approved');
assert.equal($('plan-review-blind-banner').getAttribute('data-blind-isolated'), 'false');
assert.equal($('plan-review-r1-count').textContent, '3');
const r1Owner = $('plan-review-r1-list').innerHTML;
assert.match(r1Owner, /REVIEW-1/); assert.match(r1Owner, /REVIEW-2/); assert.match(r1Owner, /SUP-1/);
assert.match(r1Owner, /PASS/); assert.match(r1Owner, /REAL_ENGINE_CLAIM_T3/);
const r2Owner = $('plan-review-r2-list').innerHTML;
assert.match(r2Owner, /approved/); assert.match(r2Owner, /majority_override_blocked/);
assert.match(r2Owner, /open_blocker_ids: 0/);
const receiptOwner = $('plan-review-receipt').innerHTML;
assert.match(receiptOwner, /plan-approval-receipt\/1/);
assert.match(receiptOwner, /approved/);
assert.match(receiptOwner, /data-receipt-digest=/);
current = P.viewer_approved;
await window.__coopPlanReviewUI.reload('proj-a'); await settle();
assert.equal($('plan-review-state').textContent, 'approved');
assert.equal($('plan-review-blind-banner').getAttribute('data-blind-isolated'), 'false');
assert.equal($('plan-review-r1-count').textContent, '3');
assert.match($('plan-review-receipt').innerHTML, /receipt_present_redacted/);
assert.match($('plan-review-receipt').innerHTML, /plan-approval-receipt\/1/);
assert.doesNotMatch($('plan-review-r1-list').innerHTML, /REAL_ENGINE_CLAIM_T3/);
current = P.owner_blind;
await window.__coopPlanReviewUI.reload('proj-a'); await settle();
assert.equal($('plan-review-state').textContent, 'r1_blind');
assert.equal($('plan-review-blind-banner').getAttribute('data-blind-isolated'), 'true');
assert.match(lastUrl('/api/v1/plan-reviews/'), new RegExp('plan_sha256=' + P.owner_blind.semantic_anchor.plan_sha256));
const r1Blind = $('plan-review-r1-list').innerHTML;
assert.match(r1Blind, /Blind R1/); assert.doesNotMatch(r1Blind, /BLIND_ENGINE_SECRET_T3/);
assert.equal($('plan-review-r1-count').textContent, '1');
current = P.viewer_blind;
await window.__coopPlanReviewUI.reload('proj-a'); await settle();
assert.equal($('plan-review-blind-banner').getAttribute('data-blind-isolated'), 'true');
assert.ok(!lastUrl('/api/v1/plan-reviews/').includes('plan_sha256='));
current = {plan_id:'plan-fail-closed', state:'approved', r1_submissions:[]};
await window.__coopPlanReviewUI.reload('proj-a'); await settle();
assert.equal($('plan-review-blind-banner').getAttribute('data-blind-isolated'), 'true');
console.log('ok');
"""


_T3_PLAN_REFRESH_SELECTION_SCENARIO = r"""
const shas = i => (String(i % 100).padStart(2, "0")).repeat(32);
let deleted = false;
function planOf(i) {
  return {plan_id:"p" + i, plan_sha256:shas(i), state:"approved", blind_isolated:false,
    convergence:{converged_status:"approved", open_blocker_ids:[], majority_override_blocked:false},
    r1_submissions:[], required_seats:["REVIEW-1","REVIEW-2"]};
}
handle = url => {
  if (url.includes("/api/v1/plan-reviews?")) {
    const p = paramsOf(url);
    if (p.get("offset") === "32") return response({
      plans:[planOf(32)],
      pagination:{offset:32,limit:32,total_plans:33,has_more:false,next_offset:null}, complete_scan:true, diagnostics:{warnings:[]}
    });
    return response({
      plans:Array.from({length:32}, (_, i) => planOf(i)),
      pagination:{offset:0,limit:32,total_plans:33,has_more:true,next_offset:32}, complete_scan:true, diagnostics:{warnings:[]}
    });
  }
  if (url.includes("/api/v1/plan-reviews/")) {
    const pid = decodeURIComponent(url.split("/api/v1/plan-reviews/")[1].split("?")[0]);
    if (deleted && pid === "p32") return response({error:"plan_review_not_found", code:"plan_review_not_found"}, 404);
    return response(planOf(Number(pid.slice(1))));
  }
  return null;
};
run(script); await wait();
await window.__coopPlanReviewUI.reload("proj-a"); await settle();
assert.match(lastUrl("/api/v1/plan-reviews/"), /\/p0\?/);
await window.__coopPlanReviewUI.loadMorePlans(); await settle();
const p32sha = shas(32);
const sel = $("plan-review-select");
assert.ok(sel.innerHTML.includes("p32::" + p32sha), sel.innerHTML);
sel.value = "p32::" + p32sha; sel.emit("change"); await settle();
assert.ok(lastUrl("/api/v1/plan-reviews/").includes("/p32?"));
assert.ok(lastUrl("/api/v1/plan-reviews/").includes("plan_sha256=" + p32sha));
const detailBefore = callsMatching("/api/v1/plan-reviews/").length;
const listBefore = callsMatching("/api/v1/plan-reviews?").length;
window.dispatchEvent(new CustomEvent("coop:telemetry-updated", {detail:{project_id:"proj-a", revision:"r1"}}));
await settle();
assert.equal(callsMatching("/api/v1/plan-reviews?").length, listBefore + 1);
assert.equal(callsMatching("/api/v1/plan-reviews/").length, detailBefore + 1);
assert.ok(lastUrl("/api/v1/plan-reviews?").includes("offset=0"), lastUrl("/api/v1/plan-reviews?"));
assert.ok(lastUrl("/api/v1/plan-reviews/").includes("/p32?"), lastUrl("/api/v1/plan-reviews/"));
assert.ok(lastUrl("/api/v1/plan-reviews/").includes("plan_sha256=" + p32sha));
assert.equal(sel.value, "p32::" + p32sha);
deleted = true;
window.dispatchEvent(new CustomEvent("coop:turns-updated"));
await settle();
assert.ok(lastUrl("/api/v1/plan-reviews/").includes("/p32?"));
assert.match($("plan-review-r1-list").innerHTML, /404/);
assert.equal(sel.value, "p32::" + p32sha);
console.log("ok");
"""


_T3_PLAN_LIVE_REFRESH_RACE_SCENARIO = r"""
const shas = i => (String(i % 100).padStart(2, "0")).repeat(32);
let holdList = false, releaseList = null;
function planOf(i) {
  return {plan_id:"p" + i, plan_sha256:shas(i), state:"approved", blind_isolated:false,
    convergence:{converged_status:"approved", open_blocker_ids:[], majority_override_blocked:false},
    r1_submissions:[], required_seats:["REVIEW-1","REVIEW-2"]};
}
handle = url => {
  if (url.includes("/api/v1/plan-reviews?")) {
    const p = paramsOf(url);
    if (p.get("offset") === "32") return response({
      plans:[planOf(32)],
      pagination:{offset:32,limit:32,total_plans:33,has_more:false,next_offset:null}, complete_scan:true, diagnostics:{warnings:[]}
    });
    const body = {
      plans:Array.from({length:32}, (_, i) => planOf(i)),
      pagination:{offset:0,limit:32,total_plans:33,has_more:true,next_offset:32}, complete_scan:true, diagnostics:{warnings:[]}
    };
    if (holdList) {
      holdList = false;
      return new Promise(resolve => { releaseList = () => resolve(response(body)); });
    }
    return response(body);
  }
  if (url.includes("/api/v1/plan-reviews/")) {
    const pid = decodeURIComponent(url.split("/api/v1/plan-reviews/")[1].split("?")[0]);
    return response(planOf(Number(pid.slice(1))));
  }
  return null;
};
run(script); await wait();
await window.__coopPlanReviewUI.reload("proj-a"); await settle();
await window.__coopPlanReviewUI.loadMorePlans(); await settle();
const sel = $("plan-review-select");
const p32sha = shas(32), p1sha = shas(1);
sel.value = "p32::" + p32sha; sel.emit("change"); await settle();
assert.ok(lastUrl("/api/v1/plan-reviews/").includes("/p32?"), lastUrl("/api/v1/plan-reviews/"));
const p32DetailCount = callsMatching("/api/v1/plan-reviews/").filter(c => c.url.includes("/p32?")).length;
holdList = true;
window.dispatchEvent(new CustomEvent("coop:telemetry-updated", {detail:{project_id:"proj-a", revision:"r1"}}));
await settle();
assert.ok(releaseList, "live refresh list request should be pending");
sel.value = "p1::" + p1sha; sel.emit("change"); await settle();
const p1Calls = callsMatching("/api/v1/plan-reviews/").filter(c => c.url.includes("/p1?"));
assert.equal(p1Calls.length, 1, "p1 detail should be requested exactly once");
assert.equal(p1Calls[0].signal.aborted, false);
releaseList(); await settle();
assert.equal(sel.value, "p1::" + p1sha, "user selection p1 must not be overwritten by stale prevId p32");
assert.ok(lastUrl("/api/v1/plan-reviews/").includes("/p1?"), lastUrl("/api/v1/plan-reviews/"));
assert.equal(callsMatching("/api/v1/plan-reviews/").filter(c => c.url.includes("/p1?")).length, 1);
assert.equal(callsMatching("/api/v1/plan-reviews/").filter(c => c.url.includes("/p32?")).length, p32DetailCount);
assert.equal(p1Calls[0].signal.aborted, false, "p1 detail request must not be cancelled by list response");
assert.ok(sel.innerHTML.includes("p1::" + p1sha), sel.innerHTML);
console.log("ok");
"""


_T3_LOAD_MORE_PRESERVES_STATS_SCENARIO = r"""
let releaseStats = null, statsSignal = null, appendSignal = null;
handle = (url, init) => {
  if (url.includes("/trace/timeline")) {
    if (url.includes("cursor=cur-2")) {
      appendSignal = init && init.signal;
      return response({spans:[{span_id:"s2", source_kind:"cli_dispatch", label:"Second", ts_ms:1780272000005, duration_ms:10}], tracks:[], flows:[], diagnostics:{}, pagination:{has_more:false, next_cursor:null}});
    }
    return response({spans:[{span_id:"s1", source_kind:"cli_dispatch", label:"First", ts_ms:1780272000000, duration_ms:10}], tracks:[], flows:[], diagnostics:{}, pagination:{next_cursor:"cur-2", has_more:true}});
  }
  if (url.includes("/analytics")) {
    statsSignal = init && init.signal;
    return new Promise(resolve => { releaseStats = () => resolve(response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{completed_tasks:7}, watched_exec_runs:{total:0}})); });
  }
  return null;
};
run(script); await wait();
const pending = window.__coopTraceUI.reload("proj-a");
await settle();
assert.ok(statsSignal, "stats request signal should exist");
assert.equal(statsSignal.aborted, false);
assert.equal($("trace-completion-stats").getAttribute("data-stats-state"), "loading");
assert.equal($("trace-load-more").disabled, false);
$("trace-load-more").emit("click");
await settle();
assert.ok(appendSignal, "append request should use its own signal");
assert.notEqual(appendSignal, statsSignal, "append must use independent abort controller");
assert.equal(statsSignal.aborted, false, "load more must not abort pending stats");
assert.equal(appendSignal.aborted, false);
assert.ok(callsMatching("/trace/timeline").some(c => c.url.includes("cursor=cur-2")));
releaseStats(); await settle();
assert.equal($("trace-completion-stats").getAttribute("data-stats-state"), "ready");
assert.equal(statValue($("trace-completion-stats").innerHTML, "completed_tasks"), "7");
assert.match($("trace-tracks-canvas").innerHTML, /Second/);
await pending;
console.log("ok");
"""

_T3_DENSITY_SCENARIO = r"""
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans:[
      {span_id:"s1", source_kind:"cli_dispatch", display_title:"语义窄条", label:"456.", start_ms:0, duration_ms:78750},
      {span_id:"s2", source_kind:"cli_dispatch", display_title:"语义宽条", label:"WIDE", start_ms:0, duration_ms:1000000},
      {span_id:"s3", source_kind:"cli_dispatch", display_title:"语义中条", label:"MID", start_ms:0, duration_ms:100000}
    ],
    tracks:[{track_id:"cli_dispatch", label:"CLI Execution", display_label:"开发实现"}],
    flows:[], diagnostics:{}, pagination:{}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  return null;
};
run(script); await wait();
const dens = window.__coopTraceUI.computeBarDensity;
assert.equal(dens(63), "compact");
assert.equal(dens(64), "label");
assert.equal(dens(147), "label");
assert.equal(dens(148), "full");
await window.__coopTraceUI.reload("proj-a");
let html = $("trace-tracks-canvas").innerHTML;
let found = [...html.matchAll(/data-density="([^"]+)"/g)].map(m => m[1]);
assert.ok(found.includes("compact"), html);
assert.ok(found.includes("full"), html);
assert.match(html, /class="trace-track-label" data-track-id="cli_dispatch" title="[^"]*开发实现[^"]*CLI Execution/);
assert.match(html, /语义窄条/);
$("trace-zoom-in").emit("click");
html = $("trace-tracks-canvas").innerHTML;
found = [...html.matchAll(/data-density="([^"]+)"/g)].map(m => m[1]);
assert.ok(found.includes("label"), html);
$("trace-zoom-reset").emit("click");
$("trace-zoom-out").emit("click");
$("trace-zoom-out").emit("click");
html = $("trace-tracks-canvas").innerHTML;
const densities = [...html.matchAll(/<button type="button" class="trace-bar[^"]*"[^>]*data-span-id="([^"]+)"[^>]*data-density="([^"]+)"/g)]
  .reduce((acc, m) => { acc[m[1]] = m[2]; return acc; }, {});
assert.equal(densities.s1, "compact", "zoom < 100% must not downgrade compact bar: " + html);
assert.equal(densities.s2, "full", "zoom < 100% must keep full bar: " + html);
assert.equal(densities.s3, "label", "zoom < 100% must not downgrade label bar: " + html);
console.log("ok");
"""

_T3_FIVE_HOUR_SCENARIO = r"""
const base = Date.UTC(2026, 5, 1, 12, 0, 0);
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans:[
      {span_id:"big", source_kind:"cli_dispatch", display_title:"长任务", label:"LONG", start_ms:base, duration_ms:5*3600*1000},
      {span_id:"tiny", source_kind:"cli_dispatch", display_title:"极短任务", label:"456.", status:"ok", audit_verdict:"BLOCK", role_label:"开发实现", selected_model:"m1", start_ms:base+1000, duration_ms:1}
    ],
    tracks:[{track_id:"cli_dispatch", label:"CLI Execution", display_label:"开发实现"}],
    flows:[], diagnostics:{}, pagination:{}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  return null;
};
run(script); await wait();
await window.__coopTraceUI.reload("proj-a");
const html = $("trace-tracks-canvas").innerHTML;
const tiny = html.match(/data-span-id="tiny"[\s\S]*?<\/button>/);
assert.ok(tiny, html);
assert.match(tiny[0], /data-density="compact"/);
assert.match(tiny[0], /trace-bar-label sr-only/);
assert.match(tiny[0], /trace-bar-dur sr-only/);
assert.match(tiny[0], /title="[^"]*任务包：极短任务/);
assert.match(tiny[0], /title="[^"]*执行状态：执行完成/);
assert.match(tiny[0], /title="[^"]*治理结论：阻断/);
assert.match(tiny[0], /title="[^"]*职责：开发实现/);
assert.match(tiny[0], /title="[^"]*模型：m1/);
console.log("ok");
"""

_T3_COMPACT_SCENARIO = r"""
const base = Date.UTC(2026, 5, 1, 12, 0, 0);
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans:[
      {span_id:"a", source_kind:"cli_dispatch", display_title:"任务A", label:"A", start_ms:base, duration_ms:1000},
      {span_id:"b", source_kind:"cli_dispatch", display_title:"任务B", label:"B", start_ms:base+4*3600*1000, duration_ms:1000}
    ],
    tracks:[{track_id:"cli_dispatch", label:"CLI Execution", display_label:"开发实现"}],
    flows:[], diagnostics:{}, pagination:{}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  return null;
};
run(script); await wait();
await window.__coopTraceUI.reload("proj-a");
const mode = $("trace-layout-mode");
mode.value = "compact";
mode.emit("change");
let html = $("trace-tracks-canvas").innerHTML;
assert.match(html, /空闲 4\.0h/);
assert.match(html, /data-density="full"/);
assert.match(html, /width:156px/);
assert.match(html, /class="trace-tracks-inner" style="width:\d+px;"/);
const tableHtml = $("trace-span-table-wrap").innerHTML;
assert.match(tableHtml, /id="trace-span-table"/);
assert.match(tableHtml, /任务A/);
assert.match(tableHtml, /任务B/);
mode.value = "timeline";
mode.emit("change");
assert.doesNotMatch($("trace-tracks-canvas").innerHTML, /空闲 4\.0h/);
console.log("ok");
"""

_SS2_STATUS_SCENARIO = r"""
const SS2_CASES = [
  ["running", "running", "运行中", "is-info"],
  ["paused", "warn", "已暂停", "is-warn"],
  ["failed", "error", "执行失败", "is-err"],
  ["ok", "ok", "执行完成", "is-ok"],
  ["timed_out", "error", "超时", "is-err"],
  ["blocked", "warn", "已阻断", "is-warn"],
  ["not_started", "unknown", "未开始", "is-unknown"],
  ["stale", "unknown", "已过期", "is-unknown"],
  ["skipped_by_policy", "unknown", "策略跳过", "is-unknown"],
  ["not_applicable", "unknown", "不适用", "is-unknown"],
  ["unknown", "unknown", "未知", "is-unknown"]
];
const ss2Base = Date.UTC(2026, 5, 1, 12, 0, 0);
const ss2Spans = SS2_CASES.map((c, i) => ({
  span_id: "st-" + c[0], source_kind: "session_ledger", label: "Status " + c[0],
  status: c[0], start_ms: ss2Base + i * 1000, duration_ms: 1000
}));
ss2Spans.push(
  {span_id:"plan-paused", source_kind:"plan_review", label:"Plan Paused", status:"paused", audit_verdict:"PASS", start_ms:ss2Base + 20000, duration_ms:1000},
  {span_id:"plan-unknown", source_kind:"plan_review", label:"Plan Unknown", status:"unknown", start_ms:ss2Base + 21000, duration_ms:1000},
  {span_id:"untimed-paused", source_kind:"session_ledger", label:"Untimed Paused", status:"paused"},
  {span_id:"untimed-unknown", source_kind:"session_ledger", label:"Untimed Unknown", status:"unknown"}
);
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans: ss2Spans,
    tracks: [{track_id:"session_ledger", label:"Session Ledger"}, {track_id:"plan_cross_review", label:"Plan Cross Review"}],
    flows: [], diagnostics: {}, pagination: {}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  return null;
};
run(script); await wait();
await window.__coopTraceUI.reload("proj-a");
const ss2Api = window.__coopTraceUI;
const ss2Canvas = $("trace-tracks-canvas").innerHTML;
const ss2Bars = {};
for (const m of ss2Canvas.matchAll(/data-span-id="([^"]+)"[^>]*data-status="([^"]+)"/g)) ss2Bars[m[1]] = m[2];
const ss2Strip = $("trace-untimed-strip").innerHTML;
const ss2Chips = {};
for (const m of ss2Strip.matchAll(/data-span-id="([^"]+)"[^>]*data-status="([^"]+)"/g)) ss2Chips[m[1]] = m[2];
const ss2Table = $("trace-span-table-wrap").innerHTML;
const ss2RowStub = sid => { const stub = {getAttribute: k => k === "data-span-id" ? sid : null, closest: s => s === ".trace-span-row" ? stub : null}; return stub; };
function ss2CheckSites(span, norm, text, cls) {
  const sid = span.span_id, snippet = 'trace-badge ' + cls + '">' + text + '<';
  assert.equal(ss2Bars[sid], norm, sid);
  const row = ss2Table.match(new RegExp('data-span-id="' + sid + '"[\\s\\S]*?</tr>'));
  assert.ok(row && row[0].includes(snippet), "table " + sid);
  $("trace-span-table-wrap").emit("click", ss2RowStub(sid));
  const ctxHtml = ss2Api.renderInspectorTaskContext(span);
  const inspHtml = $("trace-span-inspector").innerHTML;
  assert.ok(ctxHtml.includes(snippet), "ctx " + sid);
  assert.ok(inspHtml.includes(snippet) && inspHtml.includes('id="trace-task-context"'), "insp " + sid);
}
for (const [raw, norm, text, cls] of SS2_CASES) {
  assert.equal(ss2Api.normalizeStatus(raw), norm, raw);
  const span = ss2Spans.find(s => s.span_id === "st-" + raw);
  const ev = ss2Api.formatExecutionAndVerdict(span);
  assert.equal(ev.execution, text, raw);
  assert.equal(ev.executionClass, cls, raw);
  ss2CheckSites(span, norm, text, cls);
}
const planPaused = ss2Spans.find(s => s.span_id === "plan-paused");
assert.equal(ss2Api.normalizeStatus(planPaused.status), "warn");
assert.equal(ss2Api.formatExecutionAndVerdict(planPaused).execution, "已提交");
assert.equal(ss2Api.formatExecutionAndVerdict(planPaused).executionClass, "is-warn");
ss2CheckSites(planPaused, "warn", "已提交", "is-warn");
const planUnknown = ss2Spans.find(s => s.span_id === "plan-unknown");
assert.equal(ss2Api.normalizeStatus(planUnknown.status), "unknown");
assert.equal(ss2Api.formatExecutionAndVerdict(planUnknown).execution, "评审中 / 未知");
assert.equal(ss2Api.formatExecutionAndVerdict(planUnknown).executionClass, "is-unknown");
ss2CheckSites(planUnknown, "unknown", "评审中 / 未知", "is-unknown");
assert.equal(ss2Chips["untimed-paused"], "warn");
assert.equal(ss2Chips["untimed-unknown"], "unknown");
assert.ok(!/data-status="is-/.test(ss2Canvas + ss2Strip), "data-status must never contain is-*");
console.log("ok");
"""

_T3_TABLE_LINK_SCENARIO = r"""
const base = Date.UTC(2026, 5, 1, 12, 0, 0);
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans:[
      {span_id:"blocked", source_kind:"cli_dispatch", display_title:"阻断任务", label:"EXEC", status:"ok", ok:true, audit_verdict:"BLOCK", role_label:"开发实现", selected_model:"m1", slice_id:"s1", slice_title:"语义切片", start_ms:base, duration_ms:1000},
      {span_id:"review", source_kind:"plan_review", display_title:"评审任务", label:"R1", status:"failed", audit_verdict:"CHANGES_REQUESTED", start_ms:base+2000, duration_ms:1000}
    ],
    tracks:[{track_id:"cli_dispatch", label:"CLI Execution"},{track_id:"plan_cross_review", label:"Plan Cross Review"}],
    flows:[], diagnostics:{}, pagination:{}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  return null;
};
run(script); await wait();
await window.__coopTraceUI.reload("proj-a");
let tableHtml = $("trace-span-table-wrap").innerHTML;
assert.match(tableHtml, /data-span-id="blocked"[\s\S]*?执行完成[\s\S]*?阻断/);
assert.match(tableHtml, /data-span-id="review"[\s\S]*?已提交[\s\S]*?需修改/);
const ev = window.__coopTraceUI.formatExecutionAndVerdict({source_kind:"cli_dispatch", status:"ok", audit_verdict:"BLOCK"});
assert.equal(ev.execution, "执行完成");
assert.equal(ev.verdict, "阻断");
const evChanges = window.__coopTraceUI.formatExecutionAndVerdict({source_kind:"cli_dispatch", status:"ok", ok:true, audit_verdict:"CHANGES_REQUESTED"});
assert.equal(evChanges.execution, "执行完成");
assert.equal(evChanges.verdict, "需修改");
const evPending = window.__coopTraceUI.formatExecutionAndVerdict({source_kind:"plan_review", status:"ok"});
assert.equal(evPending.execution, "评审中 / 未知");
assert.equal(evPending.verdict, "");
assert.equal(evPending.ok, true);
const row = {getAttribute: k => k === "data-span-id" ? "blocked" : null, closest: s => s === ".trace-span-row" ? row : null};
$("trace-span-table-wrap").emit("click", row);
assert.match($("trace-tracks-canvas").innerHTML, /class="trace-bar is-selected" data-span-id="blocked"/);
const bar = {getAttribute: k => k === "data-span-id" ? "review" : null, closest: s => s === ".trace-bar" ? bar : null};
$("trace-tracks-canvas").emit("click", bar);
assert.match($("trace-span-table-wrap").innerHTML, /class="trace-span-row is-selected" data-span-id="review"/);
window.dispatchEvent(new CustomEvent("coop:telemetry-updated", {detail:{project_id:"proj-a"}}));
await settle();
assert.match($("trace-span-table-wrap").innerHTML, /class="trace-span-row is-selected" data-span-id="review"/);
console.log("ok");
"""

_T3_JUMP_SCENARIO = r"""
const sha = "a".repeat(64), sha2 = "b".repeat(64);
let mode = "approvedTop";
const loads = [];
window.__coopPlanReviewUI = {loadPlan: (id, s) => loads.push([id, s])};
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans:[{span_id:"p", source_kind:"cli_dispatch", label:"EXEC", status:"ok", start_ms:1780272000000, duration_ms:1000}],
    tracks:[{track_id:"cli_dispatch", label:"CLI"}], flows:[], diagnostics:{}, pagination:{}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  if (url.includes("/api/v1/plan-reviews/")) {
    if (mode === "approvedTop") return response({plan_id:"plan-1", plan_sha256:sha, complete_scan:true, ambiguous_plan_id:false, state:"approved"});
    if (mode === "semantic") return response({plan_id:"plan-1", semantic_anchor:{plan_sha256:sha2}, complete_scan:true, state:"r1_blind"});
    if (mode === "conflict") return response({plan:null, plan_id:"plan-1", ambiguous_plan_id:true, complete_scan:true});
    if (mode === "incomplete") return response({plan:{}, plan_id:"plan-1", complete_scan:false, unverified_plan_id_uniqueness:true});
    if (mode === "mismatch") return response({plan:{}, plan_id:"plan-other", plan_sha256:sha, complete_scan:true});
    if (mode === "noSha") return response({plan:{}, plan_id:"plan-1", complete_scan:true});
    if (mode === "httpFail") return response({error:"down"}, 503);
  }
  return null;
};
run(script); await wait();
await window.__coopTraceUI.reload("proj-a");
assert.equal(await window.__coopTraceUI.jumpToPlanReview({plan_id:"plan-1", plan_anchor_digest:sha2}), true);
assert.deepEqual(loads[loads.length-1], ["plan-1", sha2]);
assert.equal(flowTab.dataset.switched, "1");
assert.ok(!callsMatching("/api/v1/plan-reviews/").some(c => c.url.includes("plan_sha256=")));
mode = "semantic";
assert.equal(await window.__coopTraceUI.jumpToPlanReview({plan_id:"plan-1"}), true);
assert.deepEqual(loads[loads.length-1], ["plan-1", sha2]);
for (const m of ["conflict", "incomplete", "mismatch", "noSha", "httpFail"]) {
  mode = m;
  assert.equal(await window.__coopTraceUI.jumpToPlanReview({plan_id:"plan-1"}), false, m);
  assert.ok($("trace-jump-notice").textContent.length > 0, m);
}
mode = "approvedTop";
const stale = window.__coopTraceUI.jumpToPlanReview({plan_id:"plan-1"});
const fresh = window.__coopTraceUI.jumpToPlanReview({plan_id:"plan-1", plan_anchor_digest:sha});
assert.equal(await fresh, true);
assert.equal(await stale, false);
console.log("ok");
"""

_T3_JUMP_PROJECT_SWITCH_SCENARIO = r"""
const planLoads = [];
window.__coopPlanReviewUI = {loadPlan: (id, sha) => planLoads.push([id, sha])};
let releaseJump = null;
const spanA = {span_id:"sA", source_kind:"cli_dispatch", label:"Span A", plan_id:"plan-1", start_ms:1780272000000, duration_ms:1000};
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans:[spanA], tracks:[{track_id:"cli_dispatch", label:"CLI"}], flows:[], diagnostics:{}, pagination:{}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  if (url.includes("/api/v1/plan-reviews/")) {
    return new Promise(resolve => { releaseJump = () => resolve(response({plan_id:"plan-1", plan_sha256:"a".repeat(64), complete_scan:true})); });
  }
  return null;
};
$("project-switcher").value = "A";
run(script); await wait();
await window.__coopTraceUI.reload("A");
const rowA = {getAttribute: k => k === "data-span-id" ? "sA" : null, closest: s => s === ".trace-span-row" ? rowA : null};
$("trace-span-table-wrap").emit("click", rowA);
const pending = window.__coopTraceUI.jumpToPlanReview(spanA);
await settle();
assert.ok(releaseJump, "detail request should be pending");
const classicTab = makeEl("button", "");
classicTab.setAttribute("data-flow-view", "swimlane");
classicTab.classList.add("flow-subtab");
document.dispatchEvent({type:"click", target:classicTab});
$("project-switcher").value = "B";
window.dispatchEvent(new CustomEvent("coop:project-changed", {detail:{project_id:"B"}}));
releaseJump();
assert.equal(await pending, false);
await settle();
assert.ok(!flowTab.dataset.switched, "must not switch to plan-review tab after project switch");
assert.equal(planLoads.length, 0, "must not call loadPlan after project switch");
console.log("ok");
"""

_T3_JUMP_SPAN_SWITCH_SCENARIO = r"""
const planLoads = [];
window.__coopPlanReviewUI = {loadPlan: (id, sha) => planLoads.push([id, sha])};
let releaseJump = null;
const spanA = {span_id:"sA", source_kind:"cli_dispatch", label:"Span A", plan_id:"plan-1", start_ms:1780272000000, duration_ms:1000};
const spanB = {span_id:"sB", source_kind:"cli_dispatch", label:"Span B", plan_id:"plan-2", start_ms:1780272001000, duration_ms:1000};
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans:[spanA, spanB], tracks:[{track_id:"cli_dispatch", label:"CLI"}], flows:[], diagnostics:{}, pagination:{}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  if (url.includes("/api/v1/plan-reviews/")) {
    return new Promise(resolve => { releaseJump = () => resolve(response({plan_id:"plan-1", plan_sha256:"a".repeat(64), complete_scan:true})); });
  }
  return null;
};
$("project-switcher").value = "A";
run(script); await wait();
await window.__coopTraceUI.reload("A");
const rowStub = sid => { const stub = {getAttribute: k => k === "data-span-id" ? sid : null, closest: s => s === ".trace-span-row" ? stub : null}; return stub; };
$("trace-span-table-wrap").emit("click", rowStub("sA"));
const pending = window.__coopTraceUI.jumpToPlanReview(spanA);
await settle();
assert.ok(releaseJump, "detail request should be pending");
$("trace-span-table-wrap").emit("click", rowStub("sB"));
releaseJump();
assert.equal(await pending, false);
await settle();
assert.ok(!flowTab.dataset.switched, "span switch must abort plan tab jump");
assert.equal(planLoads.length, 0, "span switch must abort loadPlan");
assert.equal($("trace-jump-notice").hidden, true);
console.log("ok");
"""

_T3_JUMP_SSE_NOTICE_SCENARIO = r"""
const planLoads = [];
window.__coopPlanReviewUI = {loadPlan: (id, sha) => planLoads.push([id, sha])};
let releaseJump = null;
const spanA = {span_id:"sA", source_kind:"cli_dispatch", label:"Span A", plan_id:"plan-1", start_ms:1780272000000, duration_ms:1000};
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans:[spanA], tracks:[{track_id:"cli_dispatch", label:"CLI"}], flows:[], diagnostics:{}, pagination:{}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  if (url.includes("/api/v1/plan-reviews/")) {
    return new Promise(resolve => { releaseJump = () => resolve(response({plan:null, plan_id:"plan-1", ambiguous_plan_id:true, complete_scan:true})); });
  }
  return null;
};
$("project-switcher").value = "A";
run(script); await wait();
await window.__coopTraceUI.reload("A");
const rowA = {getAttribute: k => k === "data-span-id" ? "sA" : null, closest: s => s === ".trace-span-row" ? rowA : null};
$("trace-span-table-wrap").emit("click", rowA);
const pending = window.__coopTraceUI.jumpToPlanReview(spanA);
await settle();
assert.ok(releaseJump, "detail request should be pending");
window.dispatchEvent(new CustomEvent("coop:telemetry-updated", {detail:{project_id:"A"}}));
await settle();
const staleNotice = $("trace-jump-notice");
delete nodes["trace-jump-notice"];
const freshNotice = $("trace-jump-notice");
freshNotice.hidden = true;
releaseJump();
assert.equal(await pending, false);
await settle();
assert.equal(staleNotice.hidden, true, "detached inspector notice must not be written");
assert.equal(staleNotice.textContent, "");
assert.equal(freshNotice.hidden, false, "current inspector notice must be visible");
assert.match(freshNotice.textContent, /冲突/);
assert.equal(planLoads.length, 0);
console.log("ok");
"""

_T3_JUMP_STALE_SELECTION_SCENARIO = r"""
const planLoads = [];
window.__coopPlanReviewUI = {loadPlan: (id, sha) => planLoads.push([id, sha])};
let releaseJump = null;
let spans = [{span_id:"sA", source_kind:"cli_dispatch", label:"Span A", plan_id:"plan-1", start_ms:1780272000000, duration_ms:1000}];
handle = url => {
  if (url.includes("/trace/timeline")) return response({spans:spans, tracks:[{track_id:"cli_dispatch", label:"CLI"}], flows:[], diagnostics:{}, pagination:{}});
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  if (url.includes("/api/v1/plan-reviews/")) return new Promise(resolve => { releaseJump = () => resolve(response({plan_id:"plan-1", plan_sha256:"a".repeat(64), complete_scan:true})); });
  return null;
};
$("project-switcher").value = "A";
run(script); await wait();
await window.__coopTraceUI.reload("A");
const rowStub = sid => { const stub = {getAttribute: k => k === "data-span-id" ? sid : null, closest: s => s === ".trace-span-row" ? stub : null}; return stub; };
$("trace-span-table-wrap").emit("click", rowStub("sA"));
const pending = window.__coopTraceUI.jumpToPlanReview({span_id:"sA", plan_id:"plan-1"});
await settle();
assert.ok(releaseJump, "detail request should be pending");
// Full reload replaces the span set and drops the selected span.
spans = [{span_id:"sB", source_kind:"cli_dispatch", label:"Span B", start_ms:1780272001000, duration_ms:1000}];
await window.__coopTraceUI.reload("A");
assert.doesNotMatch($("trace-span-table-wrap").innerHTML, /is-selected/);
releaseJump();
assert.equal(await pending, false, "stale selection must invalidate the jump");
await settle();
assert.ok(!flowTab.dataset.switched, "must not switch tab after stale selection");
assert.equal(planLoads.length, 0, "must not call loadPlan after stale selection");
console.log("ok");
"""

_T3_JUMP_RESIZE_SCENARIO = r"""
const planLoads = [];
window.__coopPlanReviewUI = {loadPlan: (id, sha) => planLoads.push([id, sha])};
let releaseJump = null, mode = "ok";
const spanA = {span_id:"sA", source_kind:"cli_dispatch", label:"Span A", plan_id:"plan-1", start_ms:1780272000000, duration_ms:1000};
handle = url => {
  if (url.includes("/trace/timeline")) return response({spans:[spanA], tracks:[{track_id:"cli_dispatch", label:"CLI"}], flows:[], diagnostics:{}, pagination:{}});
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  if (url.includes("/api/v1/plan-reviews/")) return new Promise(resolve => { releaseJump = () => resolve(mode === "conflict"
    ? response({plan:null, plan_id:"plan-1", ambiguous_plan_id:true, complete_scan:true})
    : response({plan_id:"plan-1", plan_sha256:"a".repeat(64), complete_scan:true})); });
  return null;
};
$("project-switcher").value = "A";
run(script); await wait();
await window.__coopTraceUI.reload("A");
const rowA = {getAttribute: k => k === "data-span-id" ? "sA" : null, closest: s => s === ".trace-span-row" ? rowA : null};
$("trace-span-table-wrap").emit("click", rowA);
const pending = window.__coopTraceUI.jumpToPlanReview(spanA);
await settle();
assert.ok(releaseJump, "detail request should be pending");
// resize -> reconcileTabs -> coop:tab-activated(view-swimlane) keeps the view.
window.dispatchEvent(new CustomEvent("coop:tab-activated", {detail:{tab_id:"view-swimlane"}}));
releaseJump();
assert.equal(await pending, true, "resize must not cancel an in-flight jump");
await settle();
assert.equal(flowTab.dataset.switched, "1", "jump should complete after resize");
assert.equal(planLoads.length, 1, "loadPlan should run after resize");
// Conflict notice must still show when the jump completes after resize.
mode = "conflict";
releaseJump = null;
const pending2 = window.__coopTraceUI.jumpToPlanReview(spanA);
await settle();
window.dispatchEvent(new CustomEvent("coop:tab-activated", {detail:{tab_id:"view-swimlane"}}));
releaseJump();
assert.equal(await pending2, false, "conflict response must fail the jump");
await settle();
assert.equal($("trace-jump-notice").hidden, false, "conflict notice must stay visible after resize");
assert.match($("trace-jump-notice").textContent, /冲突/);
// A real tab switch still invalidates the jump.
mode = "ok";
releaseJump = null;
const pending3 = window.__coopTraceUI.jumpToPlanReview(spanA);
await settle();
window.dispatchEvent(new CustomEvent("coop:tab-activated", {detail:{tab_id:"view-simple"}}));
releaseJump();
assert.equal(await pending3, false, "real tab switch must invalidate the jump");
console.log("ok");
"""

_T3_INSPECTOR_MINORS_SCENARIO = r"""
const planSpan = {span_id:"rev-plan", source_kind:"plan_review", display_title:"计划评审", label:"Plan", status:"failed", audit_verdict:"CHANGES_REQUESTED", start_ms:1780272000000, duration_ms:1000};
const execSpan = {span_id:"exec", source_kind:"cli_dispatch", display_title:"执行", label:"EXEC", status:"ok", ok:true, role_label:"开发实现", raw_detail:{role:"EXEC-E2"}, wp_id:"wp-1", pool:"pool-1", source_record_id:"rec-1", start_ms:1780272001000, duration_ms:1000};
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans:[planSpan, execSpan], tracks:[{track_id:"cli_dispatch", label:"CLI"}], flows:[], diagnostics:{}, pagination:{}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  return null;
};
run(script); await wait();
await window.__coopTraceUI.reload("proj-a");
const barStub = sid => { const stub = {getAttribute: k => k === "data-span-id" ? sid : null, closest: s => s === ".trace-bar" ? stub : null}; return stub; };
$("trace-tracks-canvas").emit("click", barStub("rev-plan"));
let inspector = $("trace-span-inspector").innerHTML;
assert.doesNotMatch(inspector, /错误原因/);
$("trace-tracks-canvas").emit("click", barStub("exec"));
inspector = $("trace-span-inspector").innerHTML;
assert.match(inspector, /data-field="技术标识"[\s\S]*?EXEC-E2/);
assert.doesNotMatch(inspector, /data-field="技术标识"[\s\S]*?开发实现/);
console.log("ok");
"""

_T3_VIEWER_NO_PLAN_SCENARIO = r"""
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans:[{span_id:"v", source_kind:"cli_dispatch", display_title:"Viewer任务", label:"EXEC", status:"ok", audit_verdict:"PASS", start_ms:1780272000000, duration_ms:1000}],
    tracks:[{track_id:"cli_dispatch", label:"CLI Execution", display_label:"开发实现"}], flows:[], diagnostics:{}, pagination:{}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  return null;
};
run(script); await wait();
await window.__coopTraceUI.reload("proj-a");
const bar = {getAttribute: k => k === "data-span-id" ? "v" : null, closest: s => s === ".trace-bar" ? bar : null};
$("trace-tracks-canvas").emit("click", bar);
const html = $("trace-span-inspector").innerHTML;
assert.match(html, /Viewer任务/);
assert.match(html, /任务详情（Task Context）/);
assert.doesNotMatch(html, /trace-jump-plan-review/);
assert.match(html, /绑定方案/);
console.log("ok");
"""


_T3_DENSE_SHORT_SPANS_SCENARIO = r"""
const base = Date.UTC(2026, 5, 1, 12, 0, 0);
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans: [
      {span_id:"long-anchor", source_kind:"cli_dispatch", endpoint_id:"ep-long", label:"Anchor", start_ms:base, duration_ms:1000},
      {span_id:"short-a", source_kind:"cli_dispatch", endpoint_id:"ep-a", label:"Short A", start_ms:base + 100, duration_ms:1},
      {span_id:"short-b", source_kind:"cli_dispatch", endpoint_id:"ep-b", label:"Short B", start_ms:base + 108, duration_ms:1}
    ],
    tracks: [{track_id:"cli_dispatch", label:"CLI"}],
    flows: [{relation_type:"reviews", from_endpoint_id:"ep-a", to_endpoint_id:"ep-b", evidence_version:"v1"}],
    diagnostics: {}, pagination: {}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{completed_tasks:1}, watched_exec_runs:{total:0}});
  return null;
};
run(script); await wait();
await window.__coopTraceUI.reload("proj-a");
const canvasHtml = $("trace-tracks-canvas").innerHTML;
const bars = [...canvasHtml.matchAll(/class="trace-bar[^"]*"[^>]*data-span-id="([^"]+)"[^>]*data-sub-row="(\d+)"[^>]*style="left:([\d.]+)%;width:([\d.]+)%;top:(\d+)px;"/g)]
  .map(m => ({id:m[1], subRow:Number(m[2]), left:Number(m[3]), width:Number(m[4]), top:Number(m[5])}));
assert.equal(bars.length, 3);
const a = bars.find(b => b.id === "short-a"), b = bars.find(b => b.id === "short-b");
assert.ok(a && b, canvasHtml);
assert.notEqual(a.subRow, b.subRow, "dense short spans must occupy different sub-rows: " + JSON.stringify([a, b]));
// 最小宽 12px / 800px = 1.50%（旧 14px / 800px = 1.74% 已失效）。
assert.ok(a.width >= 1.5 - 1e-6, "min visual width 12/800=1.50%: " + a.width);
for (let i = 0; i < bars.length; i += 1) {
  for (let j = i + 1; j < bars.length; j += 1) {
    if (bars[i].subRow !== bars[j].subRow) continue;
    const separated = bars[i].left + bars[i].width <= bars[j].left + 0.06 || bars[j].left + bars[j].width <= bars[i].left + 0.06;
    assert.ok(separated, "overlap on subRow: " + JSON.stringify([bars[i], bars[j]]));
  }
}
const barStub = { getAttribute: k => k === "data-span-id" ? "short-a" : null, closest: sel => sel === ".trace-bar" ? barStub : null };
$("trace-tracks-canvas").emit("click", barStub);
const withFlow = $("trace-tracks-canvas").innerHTML;
const pathMatch = withFlow.match(/class="trace-flow-path" d="M ([\d.]+) ([\d.]+) C/);
assert.ok(pathMatch, withFlow);
const x1 = ((a.left + a.width / 2) * 10).toFixed(1);
const y1 = Number(a.subRow * 38 + 19).toFixed(1);
assert.equal(pathMatch[1], x1);
assert.equal(pathMatch[2], y1);
console.log("ok");
"""


_T3_SSE_SCENARIO = r"""
handle = (url, id) => url.includes("/snapshot") ? response({project_id: id || "A"}) : null;
run(); await wait(); await wait();
let captured = null;
window.addEventListener("coop:telemetry-updated", event => { captured = event.detail; });
assert.ok(streams.length > 0, "event stream should be created");
streams[streams.length - 1].dispatchEvent({type:"delta", data: JSON.stringify({event_type:"telemetry_updated", project_id:"proj-x", revision:"rev-123"})});
await wait();
assert.ok(captured, "telemetry event detail should be captured");
assert.equal(captured.project_id, "proj-x");
assert.equal(captured.revision, "rev-123");
console.log("ok");
"""


_T3_LANE_AND_CONTAINING_BLOCK_SCENARIO = r"""
run(script); await wait();
const api = window.__coopTraceUI;
const canvas = $("trace-tracks-canvas");
canvas.clientWidth = 1000;
window.innerWidth = 1440;
assert.equal(api.traceGutterPx(), 148);
assert.equal(api.unzoomedLaneWidthPx(canvas), 852);
canvas.querySelector = sel => sel === ".trace-track-lane" ? {clientWidth: 111} : null;
assert.equal(api.unzoomedLaneWidthPx(canvas), 852, "must ignore lane clientWidth");
window.innerWidth = 600;
assert.equal(api.traceGutterPx(), 0);
assert.equal(api.unzoomedLaneWidthPx(canvas), 1000);
window.innerWidth = 1440;
assert.equal(api.unzoomedLaneWidthPx(null), 800, "fallback 948-148");
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans:[{span_id:"lane-span", source_kind:"cli_dispatch", display_title:"Lane", label:"L", start_ms:0, duration_ms:1000}],
    tracks:[{track_id:"cli_dispatch", label:"CLI Execution", display_label:"开发实现"}],
    flows:[], diagnostics:{}, pagination:{}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  return null;
};
await api.reload("proj-a");
assert.match($("trace-tracks-canvas").innerHTML, /class="trace-tracks-inner" style="width:1000px;"/);
$("trace-zoom-in").emit("click");
assert.match($("trace-tracks-canvas").innerHTML,
  new RegExp('class="trace-tracks-inner" style="width:' + (Math.round(852 * 1.5) + 148) + 'px;"'));
console.log("ok");
"""

_T3_HALF_OPEN_PIXEL_SCENARIO = r"""
run(script); await wait();
const api = window.__coopTraceUI;
const place = api.extLabelPlacement;
assert.equal(place(160, 0, 160, 0, 0, 800).extSide, "none", "wide bar inline");
assert.equal(place(80, 0, 80, 720, 0, 800).extSide, "right", "right preferred");
assert.equal(place(80, 720, 800, 0, 714, 800).extSide, "left", "right-edge flip");
const fallback = place(80, 70, 150, 44, 64, 200);
assert.equal(fallback.extSide, "none");
assert.equal(fallback.inlineFallback, true, "extreme fallback");
const intervals = [[0, 100], [100, 200], [99, 200]];
let call = 0;
const forced = () => {
  const pair = intervals[call++];
  return {extSide:"none", extBoxPx:0, extLeftPx:pair[0],
    packLeftPx:pair[0], packRightPx:pair[1], inlineFallback:false};
};
const packed = api.packTrackSpans([
  {span_id:"a", start_ms:0, duration_ms:1},
  {span_id:"b", start_ms:1, duration_ms:1},
  {span_id:"c", start_ms:2, duration_ms:1},
], 0, 3, 1000, forced);
assert.equal(JSON.stringify(packed.items.map(i => i.subRow)), "[0,0,1]", "half-open 0px tolerance");
assert.equal(packed.items[1].packLeftPx, 100);
const clamped = api.packTrackSpans(
  [{span_id:"edge", start_ms:0, duration_ms:100000}], 0, 1000, 800);
assert.equal(clamped.items[0].barRightPx, 800, "right edge clamped");
assert.ok(clamped.items[0].barLeftPx >= 0);
console.log("ok");
"""

_T3_EXT_LABEL_BRANCHES_SCENARIO = r"""
run(script); await wait();
const api = window.__coopTraceUI;
$("trace-tracks-canvas").clientWidth = 1000;
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans:[
      {span_id:"right-narrow", source_kind:"cli_dispatch", display_title:"窄条右置", label:"R", start_ms:0, duration_ms:10},
      {span_id:"left-narrow", source_kind:"cli_dispatch", display_title:"窄条左翻", label:"L", start_ms:9900, duration_ms:100},
      {span_id:"wide-inline", source_kind:"cli_dispatch", display_title:"宽条内嵌", label:"W", start_ms:0, duration_ms:10000},
    ],
    tracks:[{track_id:"cli_dispatch", label:"CLI Execution", display_label:"开发实现"}],
    flows:[], diagnostics:{}, pagination:{}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  return null;
};
await api.reload("proj-a");
const html = $("trace-tracks-canvas").innerHTML;
const ext = [...html.matchAll(/<span class="(trace-ext-label[^"]*)"[^>]*data-span-id="([^"]+)"[^>]*>/g)]
  .map(m => ({cls:m[1], id:m[2], raw:m[0]}));
assert.equal(ext.length, 2, html);
for (const item of ext) {
  assert.match(item.raw, /aria-hidden="true"/, item.raw);
  assert.doesNotMatch(item.raw, /tabindex/, item.raw);
  assert.match(item.raw, /data-ext-for=/);
}
assert.ok(ext.some(e => e.id === "right-narrow" && !e.cls.includes("is-left")), ext);
assert.ok(ext.some(e => e.id === "left-narrow" && e.cls.includes("is-left")), ext);
const bars = [...html.matchAll(/<button type="button" class="trace-bar[^"]*" data-span-id="([^"]+)"[^>]*data-has-ext-label="([^"]+)"[^>]*>/g)]
  .reduce((acc,m)=>{acc[m[1]]=m[2];return acc;},{});
assert.equal(bars["right-narrow"], "1");
assert.equal(bars["left-narrow"], "1");
assert.equal(bars["wide-inline"], undefined, "wide bar keeps inline label");
assert.match(html, /<span class="trace-bar-label">宽条内嵌<\/span>/);
console.log("ok");
"""

_T3_POOL_MODEL_SCENARIO = r"""
run(script); await wait();
const api = window.__coopTraceUI;
assert.equal(api.poolAndModelText(
  {pool:"gemini-web-pool", selected_model:"carbon"}), "gemini-web-pool · carbon");
assert.equal(api.poolAndModelText(
  {pool:"codebuddy-pool", model:"hy4flash-free"}), "codebuddy-pool · hy4flash-free");
assert.equal(api.poolAndModelText({selected_model:"carbon"}), "carbon", "viewer has no pool");
assert.equal(api.poolAndModelText({pool:"only-pool"}), "only-pool");
assert.equal(api.poolAndModelText(null), "unknown");
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans:[{span_id:"op-span", source_kind:"cli_dispatch", display_title:"Operator", label:"O",
      pool:"gemini-web-pool", selected_model:"carbon", start_ms:0, duration_ms:1000}],
    tracks:[{track_id:"cli_dispatch", label:"CLI Execution", display_label:"开发实现"}],
    flows:[], diagnostics:{}, pagination:{}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  return null;
};
await api.reload("proj-a");
const table = $("trace-span-table-wrap").innerHTML;
assert.match(table, /<th>源池 \/ 模型<\/th>/);
assert.match(table, /gemini-web-pool · carbon/);
const barStub = {getAttribute:k=>k==="data-span-id"?"op-span":null,
  closest:s=>s===".trace-bar"?barStub:null};
$("trace-tracks-canvas").emit("click", barStub);
assert.match($("trace-span-inspector").innerHTML, /gemini-web-pool · carbon/);
console.log("ok");
"""

_T3_TITLE_TOOLTIP_SANITIZE_SCENARIO = r"""
run(script); await wait();
const api = window.__coopTraceUI;
const nullTitle = {span_id:"sid-null", display_title:null, label:"未清洗<原始>", selected_model:"m"};
assert.equal(api.barTitle(nullTitle), "sid-null");
const tipNull = api.buildSpanTooltip(nullTitle);
assert.match(tipNull, /^任务包：sid-null/);
assert.doesNotMatch(tipNull, /未清洗/);
assert.doesNotMatch(tipNull, /语义名：/);
const emptyTitle = {span_id:"sid-empty", display_title:"", label:"raw-label", selected_model:"m"};
assert.equal(api.barTitle(emptyTitle), "sid-empty");
const tipEmpty = api.buildSpanTooltip(emptyTitle);
assert.doesNotMatch(tipEmpty, /raw-label/);
assert.doesNotMatch(tipEmpty, /语义名：/);
assert.match(tipEmpty, /模型：m/);
const named = {span_id:"sid-named", display_title:"干净标题", label:"原始语义名", selected_model:"m", pool:"p"};
assert.equal(api.barTitle(named), "干净标题");
const tipNamed = api.buildSpanTooltip(named);
assert.match(tipNamed, /语义名：原始语义名/);
assert.match(tipNamed, /源池：p/);
const same = {span_id:"sid-same", display_title:"同名", label:"同名", selected_model:"m"};
assert.doesNotMatch(api.buildSpanTooltip(same), /语义名：/);
assert.equal(api.barTitle({span_id:"sid-no", label:"fallback-label"}), "fallback-label");
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans:[{span_id:"null-span", source_kind:"cli_dispatch", display_title:null, label:"未清洗原文", start_ms:0, duration_ms:1000}],
    tracks:[{track_id:"cli_dispatch", label:"CLI Execution", display_label:"开发实现"}],
    flows:[], diagnostics:{}, pagination:{}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  return null;
};
await api.reload("proj-a");
const html = $("trace-tracks-canvas").innerHTML;
assert.match(html, /title="任务包：null-span/);
assert.doesNotMatch(html, /未清洗原文/);
assert.doesNotMatch(html, /语义名：/);
console.log("ok");
"""

_T3_PER_TRACK_COMPACT_SCENARIO = r"""
run(script); await wait();
const api = window.__coopTraceUI;
const groups = [
  {key:"a", label:"A", trackLabel:"A", spans:[
    {span_id:"a-late", start_ms:3600000, duration_ms:1000},
    {span_id:"a-early", start_ms:0, duration_ms:1000},
  ]},
  {key:"b", label:"B", trackLabel:"B", spans:[
    {span_id:"b-only", start_ms:7200000, duration_ms:1000},
  ]},
  {key:"c", label:"C", trackLabel:"C", spans:[]},
];
const layout = api.computeCompactLayout(groups, 800, 1, 7201000, 148);
assert.equal(layout.groups[0].items[0].sid, "a-early");
assert.equal(layout.groups[0].items[0].leftPx, 0);
assert.equal(layout.groups[1].items[0].leftPx, 0, "per-track independent left=0");
assert.ok(layout.totalWidthPx >= 800, JSON.stringify(layout));
assert.equal(layout.innerWidthPx, layout.totalWidthPx + 148);
assert.ok(layout.groups[0].items[1].gapText.includes("空闲"));
const canvas = $("trace-tracks-canvas");
canvas.clientWidth = 1000;
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans:[
      {span_id:"x1", source_kind:"cli_dispatch", display_title:"X1", label:"X", start_ms:0, duration_ms:1000},
      {span_id:"x2", source_kind:"cli_dispatch", display_title:"X2", label:"Y", start_ms:3600000, duration_ms:1000},
    ],
    tracks:[{track_id:"cli_dispatch", label:"CLI Execution", display_label:"开发实现"}],
    flows:[], diagnostics:{}, pagination:{}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  return null;
};
await api.reload("proj-a");
canvas.scrollLeft = 321;
const mode = $("trace-layout-mode");
mode.value = "compact";
mode.emit("change");
assert.equal(canvas.scrollLeft, 0, "scrollLeft reset on layout switch");
const html = $("trace-tracks-canvas").innerHTML;
const rowBlocks = [...html.matchAll(/<div class="trace-track-row"[^>]*>([\s\S]*?)(?=<div class="trace-track-row"|$)/g)];
for (const row of rowBlocks) {
  const first = row[1].match(/<button type="button" class="trace-bar[^"]*"[^>]*style="left:(\d+)px;/);
  if (first) assert.equal(first[1], "0", "first compact bar left=0");
}
console.log("ok");
"""

_T3_UNTIMED_TITLE_SCENARIO = r"""
run(script); await wait();
const api = window.__coopTraceUI;
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans: [
      {span_id:"u-empty", source_kind:"project_stage", display_title:"", label:"RAW-LABEL-EMPTY", name:"RAW-NAME-EMPTY", ts_ms:0},
      {span_id:"u-null", source_kind:"project_stage", display_title:null, label:"RAW-LABEL-NULL", name:"RAW-NAME-NULL", ts_ms:0},
      {span_id:"u-valid", source_kind:"project_stage", display_title:"有效标题", label:"RAW-LABEL-VALID", ts_ms:0},
      {span_id:"timed-1", source_kind:"cli_dispatch", display_title:"Timed", start_ms:0, duration_ms:1000}
    ],
    tracks:[{track_id:"project_stage", label:"Stage"}, {track_id:"cli_dispatch", label:"CLI"}],
    flows:[], diagnostics:{}, pagination:{}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  return null;
};
await api.reload("proj-a");
const strip = $("trace-untimed-strip").innerHTML;
assert.match(strip, /u-empty/);
assert.doesNotMatch(strip, /RAW-LABEL-EMPTY/);
assert.doesNotMatch(strip, /RAW-NAME-EMPTY/);
assert.match(strip, /u-null/);
assert.doesNotMatch(strip, /RAW-LABEL-NULL/);
assert.doesNotMatch(strip, /RAW-NAME-NULL/);
assert.match(strip, /有效标题/);
assert.doesNotMatch(strip, /RAW-LABEL-VALID/);
console.log("ok");
"""

_T3_CROSS_BREAKPOINT_RESIZE_SCENARIO = r"""
run(script); await wait();
const api = window.__coopTraceUI;
const canvas = $("trace-tracks-canvas");
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans:[
      {span_id:"s1", source_kind:"cli_dispatch", display_title:"One", start_ms:0, duration_ms:1000},
      {span_id:"s2", source_kind:"cli_dispatch", display_title:"Two", start_ms:2000, duration_ms:1000}
    ],
    tracks:[{track_id:"cli_dispatch", label:"CLI"}],
    flows:[], diagnostics:{}, pagination:{}
  });
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "proj-a", task_summary:{}});
  return null;
};
const widthOf = () => {
  const hit = canvas.innerHTML.match(/<div class="trace-tracks-inner" style="width:(\d+)px;">/);
  return hit ? Number(hit[1]) : -1;
};
for (const layout of ["timeline", "compact"]) {
  if (layout === "compact") {
    const mode = $("trace-layout-mode");
    mode.value = "compact";
    mode.emit("change");
  }
  window.innerWidth = 1024;
  canvas.clientWidth = 708;
  await api.reload("proj-a");
  assert.equal(widthOf(), 708, layout + " desktop width");
  window.innerWidth = 560;
  canvas.clientWidth = 560;
  window.dispatchEvent(new Event("resize"));
  await settle();
  assert.equal(widthOf(), 560, layout + " mobile width after resize");
}
console.log("ok");
"""


@unittest.skipUnless(_NODE, "node runtime is required")
class TraceAndPlanWpT3aNodeTests(unittest.TestCase):
    """WP-T3a Node regressions for trace waterfall, stats, plan review and live refresh."""

    def test_untimed_spans_are_isolated_but_relative_span_stays_on_canvas(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(), _T3_UNTIMED_SCENARIO), "ok")

    def test_2026_spans_use_human_axis_and_have_no_epoch_stretch(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(), _T3_2026_SCENARIO), "ok")

    def test_subrow_packing_prevents_overlap_and_flow_uses_subrow_coordinates(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(), _T3_SUBROW_SCENARIO), "ok")

    def test_build_trace_query_is_shared_by_all_five_entrypoints(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(), _T3_QUERY_SCENARIO), "ok")

    def test_completion_stats_honesty_owner_viewer_and_failures(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(), _T3_STATS_SCENARIO), "ok")

    def test_live_events_refresh_trace_stats_and_plan_review(self) -> None:
        script = "\n".join((get_trace_timeline_client_js(), get_plan_review_client_js()))
        self.assertEqual(_run_t3_node(script, _T3_LIVE_SCENARIO), "ok")

    def test_plan_review_pagination_and_sha_exact_detail(self) -> None:
        self.assertEqual(_run_t3_node(get_plan_review_client_js(), _T3_PLAN_PAGINATION_SCENARIO), "ok")

    def test_plan_review_conflict_and_truncation_diagnostics(self) -> None:
        self.assertEqual(_run_t3_node(get_plan_review_client_js(), _T3_PLAN_DIAGNOSTICS_SCENARIO), "ok")

    def test_real_engine_projections_drive_owner_viewer_blind_and_approved_ui(self) -> None:
        projections = _real_plan_projections()
        self.assertIs(projections["owner_approved"]["blind_isolated"], False)
        self.assertIs(projections["viewer_approved"]["blind_isolated"], False)
        self.assertEqual(projections["owner_approved"]["convergence"]["converged_status"], "approved")
        self.assertEqual(len(projections["owner_approved"]["r1_submissions"]), 3)
        self.assertEqual(projections["viewer_approved"]["r1_count"], 3)
        self.assertTrue(projections["viewer_approved"]["has_approval_receipt"])
        self.assertIs(projections["owner_blind"]["blind_r1_redacted"], True)
        self.assertIs(projections["viewer_blind"]["blind_isolated"], True)
        self.assertEqual(
            projections["owner_blind"]["semantic_anchor"]["plan_sha256"], _REAL_BLIND_SHA)
        scenario = _plan_projection_scenario(projections)
        self.assertEqual(_run_t3_node(get_plan_review_client_js(), scenario), "ok")

    def test_same_project_live_refresh_preserves_page_two_selected_plan(self) -> None:
        self.assertEqual(
            _run_t3_node(get_plan_review_client_js(), _T3_PLAN_REFRESH_SELECTION_SCENARIO),
            "ok",
        )

    def test_live_refresh_pending_does_not_override_user_selected_plan(self) -> None:
        self.assertEqual(
            _run_t3_node(get_plan_review_client_js(), _T3_PLAN_LIVE_REFRESH_RACE_SCENARIO),
            "ok",
        )

    def test_load_more_does_not_abort_pending_completion_stats(self) -> None:
        self.assertEqual(
            _run_t3_node(get_trace_timeline_client_js(), _T3_LOAD_MORE_PRESERVES_STATS_SCENARIO),
            "ok",
        )

    def test_dense_short_spans_use_visual_min_width_and_flow_center(self) -> None:
        self.assertEqual(
            _run_t3_node(get_trace_timeline_client_js(), _T3_DENSE_SHORT_SPANS_SCENARIO),
            "ok",
        )

    def test_bar_density_boundaries_and_zoom_recompute(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(), _T3_DENSITY_SCENARIO), "ok")

    def test_five_hour_narrow_bars_visual_hide_truncated_digits(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(), _T3_FIVE_HOUR_SCENARIO), "ok")

    def test_compact_layout_folds_gaps_and_renders_span_table(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(), _T3_COMPACT_SCENARIO), "ok")

    def test_ss2_status_mapping_and_all_render_sites_share_single_truth(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(), _SS2_STATUS_SCENARIO), "ok")

    def test_verdict_separation_and_bidirectional_selection_preserve_on_sse(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(), _T3_TABLE_LINK_SCENARIO), "ok")

    def test_jump_uses_real_response_shape_and_aborts_on_conflict_or_race(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(), _T3_JUMP_SCENARIO), "ok")

    def test_jump_aborts_after_flow_switch_and_project_switch(self) -> None:
        self.assertEqual(
            _run_t3_node(get_trace_timeline_client_js(), _T3_JUMP_PROJECT_SWITCH_SCENARIO),
            "ok",
        )

    def test_jump_aborts_after_selected_span_changes(self) -> None:
        self.assertEqual(
            _run_t3_node(get_trace_timeline_client_js(), _T3_JUMP_SPAN_SWITCH_SCENARIO),
            "ok",
        )

    def test_jump_conflict_notice_targets_current_dom_after_sse_repaint(self) -> None:
        self.assertEqual(
            _run_t3_node(get_trace_timeline_client_js(), _T3_JUMP_SSE_NOTICE_SCENARIO),
            "ok",
        )

    def test_full_reload_dropping_selected_span_invalidates_jump(self) -> None:
        self.assertEqual(
            _run_t3_node(get_trace_timeline_client_js(), _T3_JUMP_STALE_SELECTION_SCENARIO),
            "ok",
        )

    def test_resize_keeps_jump_completion_and_conflict_notice(self) -> None:
        self.assertEqual(
            _run_t3_node(get_trace_timeline_client_js(), _T3_JUMP_RESIZE_SCENARIO),
            "ok",
        )

    def test_plan_review_omits_unknown_error_and_keeps_raw_role_identifier(self) -> None:
        self.assertEqual(
            _run_t3_node(get_trace_timeline_client_js(), _T3_INSPECTOR_MINORS_SCENARIO),
            "ok",
        )

    def test_viewer_span_without_plan_id_has_no_jump_button(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(), _T3_VIEWER_NO_PLAN_SCENARIO), "ok")

    def test_boot_full_page_timer_budget_remains_u32_baseline(self) -> None:
        out = json.loads(_run_full(
            "bootFullPage(); for (let i = 0; i < 20; i += 1) await wait();"
            "console.log(JSON.stringify({timerId, timeouts: timeouts.length,"
            " timers: timers.length, firstKey: window.crypto.randomUUID()}));"
        ))
        self.assertEqual(out, {
            "timerId": 4, "timeouts": 3, "timers": 1, "firstKey": "k-5"})

    def test_swimlane_sse_delta_dispatches_telemetry_updated(self) -> None:
        self.assertEqual(_run_node(get_dashboard_client_js(), _T3_SSE_SCENARIO), "ok")

    def test_t3_markup_styles_and_control_center_option(self) -> None:
        trace_html = render_trace_timeline_pane_html()
        for token in (
            'id="trace-order-select"', 'class="trace-select"', 'value="latest" selected',
            "\u6700\u65b0\u5b8c\u6210\u4f18\u5148", "\u6309\u65f6\u95f4\u5347\u5e8f",
            'id="trace-completion-stats"', 'id="trace-untimed-strip"',
            'class="trace-untimed-strip"', 'value="watched_exec"',
            'data-stat="completed_tasks"',
        ):
            self.assertIn(token, trace_html)
        for source in TRACE_SOURCES:
            self.assertIn(f'value="{source}"', trace_html)
        plan_html = render_plan_review_pane_html()
        for token in (
            'id="plan-review-pagination-info"', 'id="plan-review-load-more"',
            'id="plan-review-diagnostic-banner"', "\u52a0\u8f7d\u66f4\u591a\u8ba1\u5212",
        ):
            self.assertIn(token, plan_html)
        css = get_editorial_shell_css()
        for selector in (
            "#trace-completion-stats", ".trace-stats-chip", ".trace-untimed-strip",
            ".trace-untimed-chip", ".trace-time-axis", ".trace-track-lane", ".trace-select",
            "#plan-review-diagnostic-banner", "#plan-review-load-more", ".trace-flow-path",
            ".trace-span-bar", "min-width: 12px", "padding: 0 3px",
        ):
            self.assertIn(selector, css)
        self.assertNotIn("#ffffff", css[css.index(".trace-shell {"):].lower())
        self.assertIn(
            '<option value="watched_exec">Watched Exec</option>',
            render_control_center_panel_html(),
        )


@unittest.skipUnless(_NODE, "node runtime is required")
class TraceExternalLabelsLayoutNodeTests(unittest.TestCase):
    """WP-L2b Node regressions for external labels, pool and compact layout."""

    def test_unzoomed_lane_width_reads_only_canvas_and_timeline_containing_block(self) -> None:
        self.assertEqual(
            _run_t3_node(get_trace_timeline_client_js(), _T3_LANE_AND_CONTAINING_BLOCK_SCENARIO),
            "ok")

    def test_half_open_pixel_collision_and_right_edge_clamp(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(), _T3_HALF_OPEN_PIXEL_SCENARIO), "ok")

    def test_four_external_label_branches_render_nonfocusable_span(self) -> None:
        self.assertEqual(
            _run_t3_node(get_trace_timeline_client_js(), _T3_EXT_LABEL_BRANCHES_SCENARIO),
            "ok")

    def test_pool_and_model_text_for_operator_and_viewer(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(), _T3_POOL_MODEL_SCENARIO), "ok")

    def test_bar_title_and_tooltip_skip_unsanitized_label(self) -> None:
        self.assertEqual(
            _run_t3_node(get_trace_timeline_client_js(), _T3_TITLE_TOOLTIP_SANITIZE_SCENARIO),
            "ok")

    def test_per_track_compact_layout_and_scroll_reset(self) -> None:
        self.assertEqual(
            _run_t3_node(get_trace_timeline_client_js(), _T3_PER_TRACK_COMPACT_SCENARIO),
            "ok")

    def test_untimed_strip_honors_display_title_and_skips_raw_label_name(self) -> None:
        self.assertEqual(
            _run_t3_node(get_trace_timeline_client_js(), _T3_UNTIMED_TITLE_SCENARIO),
            "ok")

    def test_cross_breakpoint_resize_repaints_timeline_and_compact(self) -> None:
        self.assertEqual(
            _run_t3_node(get_trace_timeline_client_js(), _T3_CROSS_BREAKPOINT_RESIZE_SCENARIO),
            "ok")


_U1_BROWSER_EXTRA = r"""
const u1Timeouts = [], u1Intervals = []; let u1Now = 1000, u1Tid = 0;
let u1ReplacedUrls = [];
document.visibilityState = "visible";
window.history.replaceState = (_s, _t, url) => {
  u1ReplacedUrls.push(String(url));
  const u = new URL(String(url), "http://test");
  window.location.pathname = u.pathname;
  window.location.search = u.search;
  window.location.hash = u.hash;
};
window.setTimeout = (fn, ms) => {
  const rec = { id: ++u1Tid, fn, ms: Number(ms) || 0, at: u1Now + (Number(ms) || 0), active: true };
  u1Timeouts.push(rec); return rec.id;
};
window.clearTimeout = id => { const r = u1Timeouts.find(x => x.id === id); if (r) r.active = false; };
window.setInterval = (fn, ms) => {
  const rec = { id: ++u1Tid, fn, ms: Number(ms) || 0, active: true };
  u1Intervals.push(rec); return rec.id;
};
window.clearInterval = id => { const r = u1Intervals.find(x => x.id === id); if (r) r.active = false; };
const runActiveIntervals = async () => {
  for (const r of u1Intervals.slice()) { if (r.active) r.fn(); }
  await settle(10);
};
const fireTimeouts = async (ms) => {
  u1Now += ms;
  for (const r of u1Timeouts.slice()) {
    if (r.active && r.at <= u1Now) { r.active = false; r.fn(); }
  }
  await settle(10);
};
"""


def _u1_joint_cases() -> dict:
    """Exact 13 v1.2 joint example cases (SHA-256 5cd6b82598fc...)."""
    n_blocked = [
        {"node_id": "a1", "label": "甲 · 尝试 1", "group_id": "a", "group_kind": "wp", "group_label": "WP-A", "status": "ok", "span_ids": ["s1"]},
        {"node_id": "b1", "label": "乙 · 执行", "group_id": "b", "group_kind": "wp", "group_label": "WP-B", "status": "ok", "span_ids": ["s2"]},
        {"node_id": "a-review", "label": "甲 · 评审要求返修", "group_id": "a", "group_kind": "wp", "group_label": "WP-A", "status": "failed", "span_ids": ["s3"]},
        {"node_id": "a2", "label": "甲 · 尝试 2", "group_id": "a", "group_kind": "wp", "group_label": "WP-A", "status": "ok", "span_ids": ["s4"]},
        {"node_id": "a-pass", "label": "甲 · 复审通过", "group_id": "a", "group_kind": "wp", "group_label": "WP-A", "status": "ok", "span_ids": ["s5"]},
        {"node_id": "b-sup", "label": "乙 · 等待监督", "group_id": "b", "group_kind": "wp", "group_label": "WP-B", "status": "awaiting_approval", "span_ids": []},
        {"node_id": "join", "label": "集成等待乙", "group_id": "int", "group_kind": "integration", "group_label": "集成", "status": "blocked", "span_ids": []},
    ]
    n_done = n_blocked[:5] + [
        {"node_id": "b-sup", "label": "乙 · 监督支持", "group_id": "b", "group_kind": "wp", "group_label": "WP-B", "status": "ok", "span_ids": ["s6"]},
        {"node_id": "join", "label": "集成完成", "group_id": "int", "group_kind": "integration", "group_label": "集成", "status": "ok", "span_ids": ["s7"]},
    ]
    e_blocked = [
        {"flow_id": "f1", "from_endpoint_id": "a1", "to_endpoint_id": "a-review", "relation_type": "reviews", "evidence_version": "demo-v1", "state": "satisfied"},
        {"flow_id": "f2", "from_endpoint_id": "a-review", "to_endpoint_id": "a2", "relation_type": "triggers", "evidence_version": "demo-v1", "state": "satisfied"},
        {"flow_id": "f3", "from_endpoint_id": "a2", "to_endpoint_id": "a-pass", "relation_type": "reviews", "evidence_version": "demo-v1", "state": "satisfied"},
        {"flow_id": "f4", "from_endpoint_id": "b1", "to_endpoint_id": "b-sup", "relation_type": "reviews", "evidence_version": "demo-v1", "state": "pending"},
        {"flow_id": "f5", "from_endpoint_id": "a-pass", "to_endpoint_id": "join", "relation_type": "depends_on", "evidence_version": "demo-v1", "state": "satisfied"},
        {"flow_id": "f6", "from_endpoint_id": "b-sup", "to_endpoint_id": "join", "relation_type": "depends_on", "evidence_version": "demo-v1", "state": "pending"},
    ]
    e_done = [dict(e, state="satisfied") for e in e_blocked]
    tracks = [
        {"track_id": "cli_dispatch:exec", "label": "开发实现", "plugin_id": "builtin.dispatch_telemetry", "kind": "cli_dispatch"},
        {"track_id": "cli_dispatch:review", "label": "代码评审", "plugin_id": "builtin.dispatch_telemetry", "kind": "cli_dispatch"},
        {"track_id": "cli_dispatch:supervision", "label": "独立监督", "plugin_id": "builtin.dispatch_telemetry", "kind": "cli_dispatch"},
    ]
    spans1 = [
        {"span_id": "s1", "node_id": "a1", "track_id": "cli_dispatch:exec", "source_kind": "cli_dispatch", "source_record_id": "ev-1", "project_id": "demo-a", "label": "甲 · 尝试 1", "status": "ok", "ts_ms": 1797790010000, "duration_ms": 1000, "unlinked": False},
        {"span_id": "s2", "node_id": "b1", "track_id": "cli_dispatch:exec", "source_kind": "cli_dispatch", "source_record_id": "ev-2", "project_id": "demo-a", "label": "乙 · 执行", "status": "ok", "ts_ms": 1797790010000, "duration_ms": 1800, "unlinked": False},
        {"span_id": "s3", "node_id": "a-review", "track_id": "cli_dispatch:review", "source_kind": "cli_dispatch", "source_record_id": "ev-3", "project_id": "demo-a", "label": "甲 · 评审要求返修", "status": "failed", "ts_ms": 1797790012000, "duration_ms": 1000, "unlinked": False},
        {"span_id": "s4", "node_id": "a2", "track_id": "cli_dispatch:exec", "source_kind": "cli_dispatch", "source_record_id": "ev-4", "project_id": "demo-a", "label": "甲 · 尝试 2", "status": "ok", "ts_ms": 1797790014000, "duration_ms": 1800, "unlinked": False},
        {"span_id": "s5", "node_id": "a-pass", "track_id": "cli_dispatch:review", "source_kind": "cli_dispatch", "source_record_id": "ev-5", "project_id": "demo-a", "label": "甲 · 复审通过", "status": "ok", "ts_ms": 1797790016500, "duration_ms": 1200, "unlinked": False},
    ]
    spans2 = [
        {"span_id": "s6", "node_id": "b-sup", "track_id": "cli_dispatch:supervision", "source_kind": "cli_dispatch", "source_record_id": "ev-6", "project_id": "demo-a", "label": "乙 · 监督支持", "status": "ok", "ts_ms": 1797790022000, "duration_ms": 1400, "unlinked": False},
        {"span_id": "s7", "node_id": "join", "track_id": "cli_dispatch:exec", "source_kind": "cli_dispatch", "source_record_id": "ev-7", "project_id": "demo-a", "label": "集成完成", "status": "ok", "ts_ms": 1797790024000, "duration_ms": 2000, "unlinked": False},
    ]
    pflows1 = [
        {"flow_id": "page-f1", "from_endpoint_id": "s1", "to_endpoint_id": "s3", "relation_type": "reviews", "evidence_version": "demo-v1"},
        {"flow_id": "page-f2", "from_endpoint_id": "s3", "to_endpoint_id": "s4", "relation_type": "triggers", "evidence_version": "demo-v1"},
        {"flow_id": "page-f3", "from_endpoint_id": "s4", "to_endpoint_id": "s5", "relation_type": "reviews", "evidence_version": "demo-v1"},
    ]
    t1 = {"task_key": "t-1", "run_version": "r-1", "title": "旧任务", "status": "succeeded", "started_at_ms": 1797790000000, "finished_at_ms": 1797790014000, "terminal_source": "task_receipt"}
    t2_blk = {"task_key": "t-2", "run_version": "r-1", "title": "双包并行", "status": "blocked", "started_at_ms": 1797790010000, "finished_at_ms": None, "terminal_source": None}
    t2_ok = {"task_key": "t-2", "run_version": "r-1", "title": "双包并行", "status": "succeeded", "started_at_ms": 1797790010000, "finished_at_ms": 1797790026000, "terminal_source": "task_receipt"}
    t3_b = {"task_key": "t-3", "run_version": "r-1", "title": "双包并行", "status": "succeeded", "started_at_ms": 1797790010000, "finished_at_ms": 1797790028000, "terminal_source": "task_receipt"}
    diag_t = {"nodes_total": 7, "edges_total": 6, "nodes_returned": 7, "edges_returned": 6, "truncated": False}
    diag_src = {"dispatch_telemetry": {"corrupt": 0, "unreadable": 0, "unlinked": 3}}
    v_nodes = [{"node_id": f"v{i}", "label": f"步骤 {i}", "group_id": "g0", "group_kind": "restricted", "group_label": "受限", "status": "failed" if i == 3 else "ok", "span_ids": [f"vs{i}"]} for i in range(1, 8)]
    v_edges = [
        {"flow_id": "vf1", "from_endpoint_id": "v1", "to_endpoint_id": "v3", "relation_type": "reviews", "evidence_version": "[redacted]", "state": "satisfied"},
        {"flow_id": "vf2", "from_endpoint_id": "v3", "to_endpoint_id": "v4", "relation_type": "triggers", "evidence_version": "[redacted]", "state": "satisfied"},
        {"flow_id": "vf3", "from_endpoint_id": "v4", "to_endpoint_id": "v5", "relation_type": "reviews", "evidence_version": "[redacted]", "state": "satisfied"},
        {"flow_id": "vf4", "from_endpoint_id": "v2", "to_endpoint_id": "v6", "relation_type": "reviews", "evidence_version": "[redacted]", "state": "satisfied"},
        {"flow_id": "vf5", "from_endpoint_id": "v5", "to_endpoint_id": "v7", "relation_type": "depends_on", "evidence_version": "[redacted]", "state": "satisfied"},
        {"flow_id": "vf6", "from_endpoint_id": "v6", "to_endpoint_id": "v7", "relation_type": "depends_on", "evidence_version": "[redacted]", "state": "satisfied"},
    ]
    v_spans = [
        {"span_id": "vs1", "node_id": "v1", "track_id": "vt1", "status": "ok", "ts_ms": 1797790010000, "duration_ms": 1000, "label": "步骤 1"},
        {"span_id": "vs2", "node_id": "v2", "track_id": "vt1", "status": "ok", "ts_ms": 1797790010000, "duration_ms": 1800, "label": "步骤 2"},
        {"span_id": "vs3", "node_id": "v3", "track_id": "vt2", "status": "failed", "ts_ms": 1797790012000, "duration_ms": 1000, "label": "步骤 3"},
        {"span_id": "vs4", "node_id": "v4", "track_id": "vt1", "status": "ok", "ts_ms": 1797790014000, "duration_ms": 1800, "label": "步骤 4"},
        {"span_id": "vs5", "node_id": "v5", "track_id": "vt2", "status": "ok", "ts_ms": 1797790016500, "duration_ms": 1200, "label": "步骤 5"},
    ]
    return {
        "latest_before": {"schema": "synodx-trace-tasks/1", "project_id": "demo-a", "visibility_epoch": "public-a", "projection_revision": "l-1", "items": [t1], "pagination": {"limit": 1, "offset": 0, "total": 1, "next_cursor": None, "has_more": False, "drifted": False, "drift_reason": None}},
        "blocked": {"schema": "synodx-trace-task-timeline/1", "project_id": "demo-a", "visibility_epoch": "public-a", "task": t2_blk, "projection_revision": "d-1", "dag": {"nodes": n_blocked, "edges": e_blocked, "tentative_links": [{"node_ids": ["a2", "b1"], "reason": "time_only"}]}, "tracks": tracks, "spans": spans1, "flows": pflows1, "markers": [], "pagination": {"limit": 5, "offset": 0, "total": 5, "next_cursor": None, "has_more": False, "drifted": False, "drift_reason": None}, "diagnostics": {"by_source": diag_src, "task": diag_t, "page": {"span_count": 5, "unlinked": 0}}},
        "latest_after": {"schema": "synodx-trace-tasks/1", "project_id": "demo-a", "visibility_epoch": "public-a", "projection_revision": "l-2", "items": [t2_ok], "pagination": {"limit": 1, "offset": 0, "total": 2, "next_cursor": "demo-history-next", "has_more": True, "drifted": False, "drift_reason": None}},
        "history_after": {"schema": "synodx-trace-tasks/1", "project_id": "demo-a", "visibility_epoch": "public-a", "projection_revision": "l-3", "items": [t2_ok, t1], "pagination": {"limit": 20, "offset": 0, "total": 2, "next_cursor": None, "has_more": False, "drifted": False, "drift_reason": None}},
        "completed": {"schema": "synodx-trace-task-timeline/1", "project_id": "demo-a", "visibility_epoch": "public-a", "task": t2_ok, "projection_revision": "d-2", "dag": {"nodes": n_done, "edges": e_done, "tentative_links": [{"node_ids": ["a2", "b1"], "reason": "time_only"}]}, "tracks": tracks, "spans": spans1, "flows": pflows1, "markers": [], "pagination": {"limit": 5, "offset": 0, "total": 7, "next_cursor": "demo-next-2", "has_more": True, "drifted": False, "drift_reason": None}, "diagnostics": {"by_source": diag_src, "task": diag_t, "page": {"span_count": 5, "unlinked": 0}}},
        "completed_next": {"schema": "synodx-trace-task-timeline/1", "project_id": "demo-a", "visibility_epoch": "public-a", "task": t2_ok, "projection_revision": "d-2", "dag": {"nodes": n_done, "edges": e_done, "tentative_links": [{"node_ids": ["a2", "b1"], "reason": "time_only"}]}, "tracks": tracks, "spans": spans2, "flows": [{"flow_id": "page-f6", "from_endpoint_id": "s6", "to_endpoint_id": "s7", "relation_type": "depends_on", "evidence_version": "demo-v1"}], "markers": [], "pagination": {"limit": 5, "offset": 5, "total": 7, "next_cursor": None, "has_more": False, "drifted": False, "drift_reason": None}, "diagnostics": {"by_source": diag_src, "task": diag_t, "page": {"span_count": 2, "unlinked": 0}}},
        "other_project": {"schema": "synodx-trace-tasks/1", "project_id": "demo-b", "visibility_epoch": "public-b", "projection_revision": "l-b", "items": [t3_b], "pagination": {"limit": 20, "offset": 0, "total": 1, "next_cursor": None, "has_more": False, "drifted": False, "drift_reason": None}},
        "viewer_completed": {"schema": "synodx-trace-task-timeline/1", "project_id": "demo-a", "visibility_epoch": "public-v", "task": dict(t2_ok, title="任务", terminal_source=None), "projection_revision": "v-2", "dag": {"nodes": v_nodes, "edges": v_edges, "tentative_links": []}, "tracks": [{"track_id": "vt1", "label": "轨道 1"}, {"track_id": "vt2", "label": "轨道 2"}, {"track_id": "vt3", "label": "轨道 3"}], "spans": v_spans, "flows": [{"flow_id": "vp1", "from_endpoint_id": "vs1", "to_endpoint_id": "vs3", "relation_type": "reviews", "evidence_version": "[redacted]"}, {"flow_id": "vp2", "from_endpoint_id": "vs3", "to_endpoint_id": "vs4", "relation_type": "triggers", "evidence_version": "[redacted]"}, {"flow_id": "vp3", "from_endpoint_id": "vs4", "to_endpoint_id": "vs5", "relation_type": "reviews", "evidence_version": "[redacted]"}], "markers": [], "pagination": {"limit": 5, "offset": 0, "total": 7, "next_cursor": "demo-viewer-next-2", "has_more": True, "drifted": False, "drift_reason": None}, "diagnostics": {"by_source": {}, "task": diag_t, "page": {"span_count": 5}}},
        "late_review_on_older_task": {"schema": "synodx-trace-tasks/1", "project_id": "demo-a", "visibility_epoch": "public-a", "projection_revision": "l-2b", "items": [t2_ok], "pagination": {"limit": 1, "offset": 0, "total": 2, "next_cursor": "demo-history-next-b", "has_more": True, "drifted": False, "drift_reason": None}},
    }


def _run_u1_node(scenario: str) -> str:
    """Execute a WP-U1 Node scenario with controllable clocks and 13-case fixtures."""
    prefix = "const CASES = " + json.dumps(_u1_joint_cases(), ensure_ascii=False) + ";\n" + _U1_BROWSER_EXTRA + "\n"
    return _run_t3_node(get_trace_timeline_client_js(), prefix + scenario, legacy=False)


_U1_CORE_DAG_AND_13_CASES_SCENARIO = r"""
let phase = "blocked";
handle = url => {
  if (url.includes("/trace/tasks")) {
    const p = paramsOf(url);
    if (p.get("project") === "demo-b") return response(CASES.other_project);
    if (p.get("cursor") === "demo-next-2") return response({ error: "invalid_trace_cursor" }, 400);
    if (p.get("status") === "succeeded" && p.get("limit") === "1") {
      if (phase === "blocked") return response(CASES.latest_before);
      if (phase === "late") return response(CASES.late_review_on_older_task);
      return response(CASES.latest_after);
    }
    return response(CASES.history_after);
  }
  if (url.includes("/trace/timeline")) {
    const p = paramsOf(url);
    if (p.get("scope") !== "task") return response({ error: "unexpected_legacy" }, 400);
    if (!p.get("run_version")) return response({ error: "invalid_trace_task_selector" }, 400);
    if (p.get("project") === "demo-b" && p.get("task_key") === "t-2") return response({ error: "trace_task_not_found" }, 404);
    if (p.get("cursor") === "demo-stale") return response({ error: "trace_projection_drift" }, 409);
    if (p.get("cursor") === "demo-next-2") return response(CASES.completed_next);
    if (p.get("project") === "demo-b" && p.get("task_key") === "t-3") return response(Object.assign({}, CASES.completed, { project_id: "demo-b", visibility_epoch: "public-b", task: CASES.other_project.items[0], projection_revision: "d-b1" }));
    if (p.get("task_key") === "t-2") return response(phase === "blocked" ? CASES.blocked : CASES.completed);
    return response(Object.assign({}, CASES.completed, { task: CASES.latest_before.items[0], projection_revision: "d-t1" }));
  }
  if (url.includes("/analytics")) return response({ project_id: paramsOf(url).get("project_id") || "demo-a", task_summary: { completed_tasks: 393 }, watched_exec_runs: { total: 4 } });
  return null;
};
run(script); await settle();
await window.__coopTraceUI.reload("demo-a");
await settle();
assert.match($("trace-task-header-meta").innerHTML, /旧任务/);
assert.match($("trace-task-summary").innerHTML, /14\.00s/);
await window.__coopTraceUI.selectTask("t-2", "r-1", { pinned: true });
await settle();
const dagHtml = $("trace-dag-graph-wrap").innerHTML;
assert.match(dagHtml, /marker-end="url\(#trace-arrow-/);
assert.match(dagHtml, /data-edge-id="f6"[^>]*data-edge-state="pending"/);
assert.doesNotMatch(dagHtml, /time_only/);
assert.match($("trace-tracks-canvas").innerHTML, /WP-A/);
assert.match($("trace-tracks-canvas").innerHTML, /WP-B/);
window.__coopTraceUI.selectDagNode("join");
const insp = $("trace-span-inspector").innerHTML;
assert.match(insp, /乙 · 等待监督/);
assert.match(insp, /甲 · 复审通过/);
assert.match($("trace-diag-by-source-list").innerHTML, /unlinked 3/);
assert.equal($("trace-diag-unlinked").textContent, "0");
window.__coopTraceUI.selectDagNode("a2");
assert.match($("trace-span-inspector").innerHTML, /待核对关联/);
phase = "completed";
await window.__coopTraceUI.selectTask("t-2", "r-1", { pinned: true });
await settle();
assert.match($("trace-dag-graph-wrap").innerHTML, /data-edge-id="f5"/);
await window.__coopTraceUI.reload("demo-a", { append: true });
await settle();
assert.match($("trace-tracks-canvas").innerHTML, /乙 · 监督支持/);
assert.match($("trace-tracks-canvas").innerHTML, /集成完成/);
assert.match($("trace-dag-graph-wrap").innerHTML, /data-edge-id="f5"/);
phase = "late";
window.dispatchEvent(new CustomEvent("coop:telemetry-updated", { detail: { project_id: "demo-a" } }));
await settle();
assert.equal($("trace-pinned-update-banner").hidden, true, "late review on older task must not trigger new-task banner");
await window.__coopTraceUI.reload("demo-b");
await settle();
assert.match($("trace-task-header-meta").innerHTML, /t-3|双包并行/);
assert.doesNotMatch($("trace-tracks-canvas").innerHTML, /旧任务/);
console.log("ok");
"""

_U1_VIEWER_DOWNGRADE_AND_SECURITY_SCENARIO = r"""
let role = "owner";
let dropTask = false;
let driftOnce = false;
handle = url => {
  if (url.includes("/trace/tasks")) {
    const p = paramsOf(url);
    if (dropTask && p.get("check_task_key") === "t-2") return response({ error: "trace_task_not_found" }, 404);
    if (role === "viewer") {
      return response(Object.assign({}, CASES.latest_after, {
        visibility_epoch: "public-v",
        items: [Object.assign({}, CASES.latest_after.items[0], { title: "任务", terminal_source: null })]
      }));
    }
    return response(CASES.latest_after);
  }
  if (url.includes("/trace/timeline")) {
    const p = paramsOf(url);
    if (role === "viewer") {
      if (p.get("sources")) return response({ error: "invalid_trace_query" }, 400);
      return response(CASES.viewer_completed);
    }
    if (driftOnce && p.get("cursor")) {
      driftOnce = false;
      return response({ error: "trace_projection_drift" }, 409);
    }
    return response(CASES.completed);
  }
  if (url.includes("/analytics")) return response({ project_id: paramsOf(url).get("project_id") || "demo-a", task_summary: { completed_tasks: 2 }, watched_exec_runs: { total: 0 } });
  return null;
};
run(script); await settle();
await window.__coopTraceUI.selectTask("t-2", "r-1", { projectId: "demo-a", pinned: true });
await settle();
assert.match($("trace-tracks-canvas").innerHTML, /WP-A/);
assert.ok(u1Intervals.some(x => x.active && x.ms === 15000), "15s foreground recheck interval must be active");
driftOnce = true;
await window.__coopTraceUI.reload("demo-a", { append: true });
await settle();
assert.equal($("trace-drift-banner").hidden, false, "409 same-epoch drift keeps view and shows drift banner");
assert.match($("trace-tracks-canvas").innerHTML, /WP-A/);
role = "viewer";
await runActiveIntervals();
assert.doesNotMatch($("trace-tracks-canvas").innerHTML, /WP-A/, "downgrade to viewer with 200 must wipe owner DOM");
assert.match($("trace-tracks-canvas").innerHTML, /轨道 1/, "viewer without visible WP falls back to neutral role tracks");
assert.match($("trace-task-header-meta").innerHTML, /已成功|执行完成/, "viewer terminal_source=null stays confirmed terminal");
assert.equal($("trace-diag-unlinked").textContent, "—", "omitted viewer page.unlinked must render — not 0");
assert.equal($("trace-diag-by-source").hidden, true, "viewer empty by_source must hide source diagnostics");
dropTask = true;
await runActiveIntervals();
assert.doesNotMatch($("trace-tracks-canvas").innerHTML, /步骤 1/, "404 on current displayed task must wipe sensitive state");
assert.equal($("trace-contract-banner").hidden, false);
console.log("ok");
"""

_U1_DEEPLINK_EXPORT_AND_LEGACY_REJECTION_SCENARIO = r"""
let mode = "legacy_200";
handle = url => {
  if (url.includes("/trace/tasks")) {
    if (mode === "legacy_200") return response({ schema: "synodx-trace-timeline/1", project_id: "demo-a", spans: [], tracks: [], flows: [] });
    return response(CASES.latest_after);
  }
  if (url.includes("/trace/timeline")) {
    const p = paramsOf(url);
    if (mode === "legacy_200" && p.get("scope") === "task") {
      return response({ schema: "synodx-trace-timeline/1", project_id: "demo-a", spans: [{ span_id: "bad-1", label: "Legacy Leak", ts_ms: 1000, duration_ms: 10 }], tracks: [], flows: [] });
    }
    if (p.get("scope") === "task") return response(CASES.completed);
    return response({ schema: "synodx-trace-timeline/1", project_id: "demo-a", spans: [{ span_id: "leg-1", label: "Legacy Event", ts_ms: 1797790010000, duration_ms: 500 }], tracks: [{ track_id: "cli_dispatch:exec", label: "开发实现" }], flows: [], diagnostics: {}, pagination: {} });
  }
  if (url.includes("/trace/export")) {
    const p = paramsOf(url);
    assert.equal(p.get("limit"), null, "task export must not pass limit");
    assert.equal(p.get("cursor"), null, "task export must not pass cursor");
    assert.equal(p.get("projection_revision"), "d-2");
    if (mode === "bad_export") return response({ schema: "chrome-trace-event/1", traceEvents: [] });
    return response({
      schema: "chrome-trace-event/1",
      visibility_epoch: "public-a",
      task_scope: { project_id: "demo-a", task_key: "t-2", run_version: "r-1", projection_revision: "d-2", sources: [], order: "latest" },
      traceEvents: [{ name: "s1", ph: "X", ts: 1 }]
    });
  }
  if (url.includes("/analytics")) return response({ project_id: paramsOf(url).get("project_id") || "demo-a", task_summary: { completed_tasks: 1 }, watched_exec_runs: { total: 0 } });
  return null;
};
window.location.pathname = "/sub/app/";
window.location.search = "?project=demo-a&trace_task=t-2";
window.location.hash = "#view-swimlane";
run(script); await settle();
await window.__coopTraceUI.reload("demo-a");
await settle();
assert.equal($("trace-contract-banner").hidden, false, "half deep-link missing trace_run must show error without broad task fetch");
window.location.search = "?project=demo-a&trace_task=t-2&trace_run=r-1&keep=1";
await window.__coopTraceUI.reload("demo-a");
await settle();
assert.doesNotMatch($("trace-tracks-canvas").innerHTML, /Legacy Leak/, "legacy 200 wrong schema must be rejected in task mode");
assert.equal($("trace-contract-banner").hidden, false);
mode = "good";
await window.__coopTraceUI.reload("demo-a");
await settle();
assert.match($("trace-tracks-canvas").innerHTML, /WP-A/);
assert.ok(u1ReplacedUrls.some(u => u.startsWith("/sub/app/?") && u.includes("keep=1") && u.includes("trace_task=t-2") && u.includes("trace_run=r-1") && u.endsWith("#view-swimlane")));
mode = "bad_export";
const badExp = await window.__coopTraceUI.exportJson("demo-a");
assert.equal(badExp, null, "export without task_scope must be rejected");
mode = "good";
const okExp = await window.__coopTraceUI.exportJson("demo-a");
assert.ok(okExp && okExp.startsWith("coop-trace-"));
window.__coopTraceUI.setViewMode("legacy");
await window.__coopTraceUI.reload("demo-a");
await settle();
assert.match($("trace-tracks-canvas").innerHTML, /Legacy Event/, "explicit legacy view opt-in renders raw events");
console.log("ok");
"""


_U1_VISIBILITY_TIMEOUT_AND_SCALE_SCENARIO = r"""
let hangProbe = false;
let httpErr = 0;
handle = url => {
  if (url.includes("/trace/tasks")) {
    const p = paramsOf(url);
    if (hangProbe && p.get("check_task_key")) return new Promise(() => {});
    if (httpErr === 401) return response({ error: "unauthorized" }, 401);
    if (p.get("limit") === "20") {
      assert.equal(p.get("check_task_key"), null, "history list must not mix check_task_key");
      return response(CASES.history_after);
    }
    return response(CASES.latest_after);
  }
  if (url.includes("/trace/timeline")) {
    if (httpErr === 413) return response({ error: "trace_scope_too_large" }, 413);
    if (httpErr === 503) return response({ error: "trace_source_unavailable" }, 503);
    const p = paramsOf(url);
    if (p.get("task_key") === "t-scale") {
      const nodes = Array.from({ length: 52 }, (_, i) => ({
        node_id: "n" + i, label: "节点 " + i, group_id: i < 26 ? "wp1" : "wp2",
        group_kind: "wp", group_label: i < 26 ? "WP-1" : "WP-2", status: "ok", span_ids: ["sp" + i]
      }));
      const edges = Array.from({ length: 201 }, (_, i) => ({
        flow_id: "e" + i, from_endpoint_id: "n" + (i % 51), to_endpoint_id: "n" + ((i % 51) + 1),
        relation_type: "depends_on", evidence_version: "v1", state: "satisfied"
      }));
      edges.push({ flow_id: "e-cross", from_endpoint_id: "n0", to_endpoint_id: "n51", relation_type: "depends_on", evidence_version: "v1", state: "satisfied" });
      edges.push({ flow_id: "e-cyc", from_endpoint_id: "n51", to_endpoint_id: "n0", relation_type: "depends_on", evidence_version: "v1", state: "unknown" });
      const spans = Array.from({ length: 50 }, (_, i) => ({
        span_id: "sp" + i, node_id: "n" + i, track_id: "cli_dispatch:exec", source_kind: "cli_dispatch",
        source_record_id: "r" + i, project_id: "demo-a", label: "任务 " + i, status: "ok",
        ts_ms: 1797790010000 + i * 100, duration_ms: 80
      }));
      return response({
        schema: "synodx-trace-task-timeline/1", project_id: "demo-a", visibility_epoch: "public-a",
        projection_revision: "d-scale",
        task: { task_key: "t-scale", run_version: "r-1", title: "大规模", status: "succeeded", started_at_ms: 1797790010000, finished_at_ms: 1797790020000, terminal_source: "task_receipt" },
        dag: { nodes, edges, tentative_links: [] },
        tracks: [{ track_id: "cli_dispatch:exec", label: "开发实现", plugin_id: "builtin", kind: "cli_dispatch" }],
        spans, flows: [], markers: [],
        pagination: { limit: 50, offset: 0, total: 52, next_cursor: "p2", has_more: true, drifted: false, drift_reason: null },
        diagnostics: { by_source: {}, task: { nodes_total: 52, edges_total: 203, nodes_returned: 52, edges_returned: 203, truncated: false }, page: { span_count: 50, unlinked: 0 } }
      });
    }
    return response(CASES.completed);
  }
  if (url.includes("/analytics")) return response({ project_id: paramsOf(url).get("project_id") || "demo-a", task_summary: { completed_tasks: 2 }, watched_exec_runs: { total: 0 } });
  return null;
};
run(script); await settle();
await window.__coopTraceUI.selectTask("t-scale", "r-1", { projectId: "demo-a", pinned: true });
await settle();
assert.match($("trace-dag-graph-wrap").innerHTML, /检测到异常环边/);
assert.match($("trace-dag-graph-wrap").innerHTML, /data-edge-id="e-cross"/);
window.__coopTraceUI.selectDagNode("n51");
assert.match($("trace-span-inspector").innerHTML, /trace-locate-offpage-btn/);
const grpSel = $("trace-group-mode");
grpSel.value = "track"; grpSel.emit("change");
assert.equal(window.__coopTraceUI.effectiveGroupMode(), "track");
await window.__coopTraceUI.loadHistoryTasks({ projectId: "demo-a" });
assert.match($("trace-history-list").innerHTML, /双包并行/);
document.visibilityState = "hidden";
document.dispatchEvent(new Event("visibilitychange"));
assert.equal($("trace-sensitive-mask").hidden, false, "hidden tab must mask sensitive view");
assert.equal(u1Intervals.some(x => x.active && x.ms === 15000), false, "hidden tab must pause 15s timer");
hangProbe = true;
document.visibilityState = "visible";
document.dispatchEvent(new Event("visibilitychange"));
await fireTimeouts(5000);
assert.equal($("trace-sensitive-mask").hidden, false, "5s recheck timeout must keep sensitive mask");
hangProbe = false;
httpErr = 401;
await window.__coopTraceUI.checkVisibilityAndFreshness("manual");
await settle();
assert.doesNotMatch($("trace-tracks-canvas").innerHTML, /WP-1|开发实现/, "401 must wipe DOM immediately");
httpErr = 413;
await window.__coopTraceUI.selectTask("t-2", "r-1", { projectId: "demo-a", pinned: true });
await settle();
assert.match($("trace-contract-banner-text").textContent, /413/);
httpErr = 503;
await window.__coopTraceUI.selectTask("t-2", "r-1", { projectId: "demo-a", pinned: true });
await settle();
assert.match($("trace-contract-banner-text").textContent, /503/);
console.log("ok");
"""

_U1_APPEND_EPOCH_SCENARIO_TMPL = r"""
const MODE = "__MODE__";
let headN = 0, appendN = 0;
const mkSpan = (id, label, nodeId, trackId) => ({
  span_id: id, node_id: nodeId, track_id: trackId,
  source_kind: "cli_dispatch", source_record_id: "ev-" + id, project_id: "demo-a",
  label: label, status: "ok", ts_ms: 1797790010000, duration_ms: 1000
});
const basePage = o => Object.assign({}, CASES.completed, {
  flows: [], markers: [],
  diagnostics: { by_source: { dispatch_telemetry: { corrupt: 0 } }, task: { nodes_total: 1 }, page: { span_count: 1 } },
  pagination: { limit: 5, offset: 0, total: 1, next_cursor: null, has_more: false, drifted: false, drift_reason: null }
}, o);
const ownerPage = () => basePage({
  visibility_epoch: "owner-e", projection_revision: "d-owner",
  tracks: [{ track_id: "own-track", label: "OWNER-TRACK", plugin_id: "builtin.dispatch_telemetry", kind: "cli_dispatch" }],
  spans: [mkSpan("s-owner", "OWNER-SECRET-A", "a1", "own-track")],
  pagination: { limit: 5, offset: 0, total: 1, next_cursor: "owner-cursor", has_more: true, drifted: false, drift_reason: null }
});
const freshHead = () => basePage({
  visibility_epoch: "viewer-e", projection_revision: "d-viewer-head",
  tracks: [{ track_id: "fresh-track", label: "FRESH-TRACK", plugin_id: "builtin.dispatch_telemetry", kind: "cli_dispatch" }],
  spans: [mkSpan("s-fresh", "FRESH-HEAD", "a1", "fresh-track")]
});
const leakPage = (epoch, rev) => basePage({
  visibility_epoch: epoch, projection_revision: rev,
  tracks: [{ track_id: "own-track", label: "OWNER-TRACK", plugin_id: "builtin.dispatch_telemetry", kind: "cli_dispatch" }],
  spans: [mkSpan("s-leak", "APPENDED-LEAK", "a1", "own-track")],
  pagination: { limit: 5, offset: 5, total: 2, next_cursor: null, has_more: false, drifted: false, drift_reason: null }
});
handle = url => {
  if (url.includes("/trace/timeline")) {
    const p = paramsOf(url);
    if (p.get("cursor")) {
      appendN += 1;
      if (MODE === "rev_only") return response(leakPage("owner-e", "d-drift"));
      if (MODE === "epoch_only") return response(leakPage("viewer-e", "d-owner"));
      return response(leakPage("viewer-e", "d-viewer-new"));
    }
    headN += 1;
    return response(headN === 1 ? ownerPage() : freshHead());
  }
  if (url.includes("/analytics")) return response({ project_id: paramsOf(url).get("project_id") || "demo-a", task_summary: { completed_tasks: 2 }, watched_exec_runs: { total: 0 } });
  return null;
};
run(script); await settle();
await window.__coopTraceUI.selectTask("t-2", "r-1", { projectId: "demo-a", pinned: true });
await settle();
assert.match($("trace-tracks-canvas").innerHTML, /OWNER-SECRET-A/, "owner page must render before paging");
const headBefore = headN;
$("trace-load-more").emit("click");
await settle();
const canvas = $("trace-tracks-canvas").innerHTML;
if (MODE === "rev_only") {
  assert.equal(headN, headBefore, "same-epoch revision drift must not trigger head reload");
  assert.equal(appendN, 1);
  assert.match(canvas, /OWNER-SECRET-A/, "revision drift must keep the current owner view");
  assert.equal($("trace-contract-banner").hidden, false, "revision drift must show the contract banner");
} else {
  assert.equal(headN, headBefore + 1, "epoch change must trigger exactly one head reload");
  assert.equal(appendN, 1);
  assert.doesNotMatch(canvas, /OWNER-SECRET-A/, "old owner sensitive DOM must be cleared");
  assert.doesNotMatch(canvas, /APPENDED-LEAK/, "epoch-changed page must not be appended");
  assert.match(canvas, /FRESH-HEAD/, "head reload under new permission must render");
}
console.log("ok");
"""


def _u1_append_epoch_scenario(mode: str) -> str:
    return _U1_APPEND_EPOCH_SCENARIO_TMPL.replace("__MODE__", mode)


_AX1_LEGACY_FILTER_DRIFT_SCENARIO = r"""
handle = url => {
  if (!url.includes("/trace/timeline")) return null;
  if (paramsOf(url).get("cursor")) return response({
    spans: [], tracks: [], flows: [], diagnostics: {},
    pagination: {drifted:true, drift_reason:"filter_digest_changed", has_more:false}
  });
  return response({
    spans:[{span_id:"old", source_kind:"cli_dispatch", label:"OWNER-OLD-SPAN",
            start_ms:1780272000000, duration_ms:10}],
    tracks:[{track_id:"cli_dispatch", label:"CLI"}], flows:[], diagnostics:{},
    pagination:{next_cursor:"old-cursor", has_more:true, drifted:false}
  });
};
run(script); await settle();
await window.__coopTraceUI.reload("proj-a");
assert.match($("trace-tracks-canvas").innerHTML, /OWNER-OLD-SPAN/);
const bar = {getAttribute:k => k === "data-span-id" ? "old" : null,
             closest:sel => sel === ".trace-bar" ? bar : null};
$("trace-tracks-canvas").emit("click", bar);
assert.match($("trace-span-inspector").innerHTML, /OWNER-OLD-SPAN/);
$("trace-load-more").emit("click"); await settle();
assert.ok(lastUrl("/trace/timeline").includes("cursor=old-cursor"));
assert.doesNotMatch($("trace-tracks-canvas").innerHTML, /OWNER-OLD-SPAN/);
assert.doesNotMatch($("trace-span-inspector").innerHTML, /OWNER-OLD-SPAN/);
console.log("ok");
"""

_AX1_LEGACY_VISIBILITY_SCENARIO = r"""
let mode = "ok";
handle = url => {
  if (!url.includes("/trace/timeline")) return null;
  if (mode === "network") return Promise.reject(new Error("offline"));
  if (mode !== "ok") return response({}, Number(mode));
  return response({spans:[{span_id:"old", source_kind:"cli_dispatch",
    label:"OWNER-OLD-SPAN", start_ms:1780272000000, duration_ms:10}],
    tracks:[{track_id:"cli_dispatch", label:"CLI"}], flows:[], diagnostics:{}, pagination:{}});
};
run(script); await settle();
async function loadOwner() {
  mode = "ok"; await window.__coopTraceUI.reload("proj-a");
  assert.match($("trace-tracks-canvas").innerHTML, /OWNER-OLD-SPAN/);
}
async function hideAndReturn(nextMode) {
  document.visibilityState = "hidden"; document.dispatchEvent(new Event("visibilitychange"));
  assert.equal($("trace-sensitive-mask").hidden, false);
  mode = nextMode; document.visibilityState = "visible";
  document.dispatchEvent(new Event("visibilitychange")); await settle();
}
for (const failure of ["500", "network", "401", "403"]) {
  await loadOwner(); await hideAndReturn(failure);
  assert.doesNotMatch($("trace-tracks-canvas").innerHTML, /OWNER-OLD-SPAN/);
  assert.doesNotMatch($("trace-span-inspector").innerHTML, /OWNER-OLD-SPAN/);
}
await loadOwner(); await hideAndReturn("ok");
assert.equal($("trace-sensitive-mask").hidden, true);
assert.match($("trace-tracks-canvas").innerHTML, /OWNER-OLD-SPAN/);
for (const event of ["coop:logout", "coop:auth-changed", "coop:paired"]) {
  await loadOwner(); mode = "403";
  window.dispatchEvent(new Event(event)); await settle();
  assert.doesNotMatch($("trace-tracks-canvas").innerHTML, /OWNER-OLD-SPAN/);
  assert.doesNotMatch($("trace-span-inspector").innerHTML, /OWNER-OLD-SPAN/);
}
console.log("ok");
"""


_U1_RECHECK_BODY_TIMEOUT_SCENARIO = r"""
let bodyRelease = null, mode = "hang_body";
handle = url => {
  if (url.includes("/trace/tasks")) {
    const p = paramsOf(url);
    if (mode === "hang_body" && p.get("check_task_key")) {
      return { ok: true, status: 200, json: () => new Promise(res => { bodyRelease = () => res(CASES.latest_after); }) };
    }
    return response(CASES.latest_after);
  }
  if (url.includes("/trace/timeline")) return response(CASES.completed);
  if (url.includes("/analytics")) return response({ project_id: paramsOf(url).get("project_id") || "demo-a", task_summary: { completed_tasks: 1 }, watched_exec_runs: { total: 0 } });
  return null;
};
run(script); await settle();
await window.__coopTraceUI.selectTask("t-2", "r-1", { projectId: "demo-a", pinned: __PINNED__ });
await settle();
const pending = window.__coopTraceUI.checkVisibilityAndFreshness("manual");
await settle(2);
assert.ok(bodyRelease, "probe should be waiting on response body after headers");
await fireTimeouts(4999);
assert.equal($("trace-sensitive-mask").hidden, true, "5s guard must still be armed while body parse pending");
$("trace-copy-link-btn").click();
assert.equal($("trace-sensitive-mask").hidden, true, "copy link must not cancel the original guard deadline");
assert.ok(u1Timeouts.some(t => t.active && t.ms === 5000), "copy link must keep the original 5s guard timer active");
await fireTimeouts(1);
assert.equal($("trace-sensitive-mask").hidden, false, "timeout must mask even after headers arrived and copy link clicked");
bodyRelease();
await pending;
await settle();
assert.equal($("trace-sensitive-mask").hidden, false, "late body after timeout must stay invalidated");
const beforeRetry = callsMatching("/trace/timeline").length;
mode = "ok";
await window.__coopTraceUI.checkVisibilityAndFreshness("manual");
await settle();
assert.equal($("trace-sensitive-mask").hidden, true, "only a successful retry may unmask");
assert.equal(callsMatching("/trace/timeline").length, beforeRetry, "stale late response must not reload timeline");
assert.equal(u1Timeouts.some(t => t.active && t.ms === 5000), false, "successful retry must clear its 5s guard");
console.log("ok");
"""


def _u1_recheck_body_timeout_scenario(pinned: bool) -> str:
    return _U1_RECHECK_BODY_TIMEOUT_SCENARIO.replace("__PINNED__", "true" if pinned else "false")


_U1_STALE_SSE_AND_PIN_SWITCH_SCENARIO = r"""
let holdProbe = false, releaseProbe = null, probePayload = null;
const t3Like = Object.assign({}, CASES.latest_after.items[0], {
  task_key: "t-9", title: "更新任务", finished_at_ms: 1797790099000
});
handle = url => {
  if (url.includes("/trace/tasks")) {
    const p = paramsOf(url);
    if (holdProbe && p.get("check_task_key")) {
      return new Promise(res => { releaseProbe = () => res(response(probePayload || CASES.latest_after)); });
    }
    return response(CASES.latest_after);
  }
  if (url.includes("/trace/timeline")) {
    const p = paramsOf(url);
    if (p.get("task_key") === "t-1") {
      return response(Object.assign({}, CASES.completed, {
        task: CASES.latest_before.items[0], projection_revision: "d-t1"
      }));
    }
    return response(CASES.completed);
  }
  if (url.includes("/analytics")) return response({ project_id: paramsOf(url).get("project_id") || "demo-a", task_summary: { completed_tasks: 1 }, watched_exec_runs: { total: 0 } });
  return null;
};
run(script); await settle();
await window.__coopTraceUI.reload("demo-a");
await settle();
assert.match($("trace-task-header-meta").innerHTML, /t-2/);
holdProbe = true;
window.dispatchEvent(new CustomEvent("coop:telemetry-updated", { detail: { project_id: "demo-a" } }));
await settle();
assert.ok(releaseProbe, "SSE follow probe should be in flight");
await window.__coopTraceUI.selectTask("t-1", "r-1", { projectId: "demo-a", pinned: true });
await settle();
const t2Before = callsMatching("/trace/timeline").filter(c => c.url.includes("task_key=t-2")).length;
releaseProbe();
await settle();
assert.match($("trace-task-header-meta").innerHTML, /旧任务/, "stale SSE result must not replace pinned t-1");
assert.match($("trace-task-header-meta").innerHTML, /历史已固定/);
assert.equal(callsMatching("/trace/timeline").filter(c => c.url.includes("task_key=t-2")).length, t2Before, "stale probe must not request t-2 timeline");
await window.__coopTraceUI.selectTask("t-2", "r-1", { projectId: "demo-a", pinned: true });
await settle();
holdProbe = true; releaseProbe = null; probePayload = Object.assign({}, CASES.latest_after, { items: [t3Like] });
window.dispatchEvent(new CustomEvent("coop:telemetry-updated", { detail: { project_id: "demo-a" } }));
await settle();
assert.ok(releaseProbe, "pinned follow probe should be in flight");
$("trace-mode-follow").emit("click");
await settle();
releaseProbe();
await settle();
assert.match($("trace-task-header-meta").innerHTML, /跟随最新/, "pinned toggle must remain in follow mode");
assert.equal($("trace-pinned-update-banner").hidden, true, "stale pinned probe must not raise update banner");
console.log("ok");
"""

_U1_ZERO_SOURCE_EXPORT_BLOCK_SCENARIO = r"""
for (const s of ["cli_dispatch","watched_exec","mobile_turn","session_ledger","plan_review","project_stage","trellis_spec"]) addSourceBox(s, true);
const threeSourceDetail = Object.assign({}, CASES.completed, {
  tracks: [
    {track_id:"cli_dispatch:exec", label:"开发实现", plugin_id:"builtin.dispatch_telemetry", kind:"cli_dispatch"},
    {track_id:"watched_exec", label:"监督执行", plugin_id:"builtin.watched_exec", kind:"watched_exec"},
    {track_id:"mobile_turn", label:"移动回合", plugin_id:"builtin.mobile_turn", kind:"mobile_turn"}
  ],
  spans: [
    {span_id:"s1", node_id:"a1", track_id:"cli_dispatch:exec", source_kind:"cli_dispatch", source_record_id:"ev-1", project_id:"demo-a", label:"CLI 执行", status:"ok", ts_ms:1797790010000, duration_ms:1000},
    {span_id:"s2", node_id:"b1", track_id:"watched_exec", source_kind:"watched_exec", source_record_id:"ev-2", project_id:"demo-a", label:"监督执行", status:"ok", ts_ms:1797790011000, duration_ms:1000},
    {span_id:"s3", node_id:"a2", track_id:"mobile_turn", source_kind:"mobile_turn", source_record_id:"ev-3", project_id:"demo-a", label:"移动回合", status:"ok", ts_ms:1797790012000, duration_ms:1000}
  ],
  flows: []
});
handle = url => {
  if (url.includes("/trace/timeline")) return response(threeSourceDetail);
  if (url.includes("/trace/export")) {
    const p = paramsOf(url);
    const sourceParam = p.get("sources");
    const sources = sourceParam ? sourceParam.split(",").sort() : [];
    return response({
      schema: "chrome-trace-event/1", visibility_epoch: "public-a",
      task_scope: {
        project_id: "demo-a", task_key: p.get("task_key"), run_version: p.get("run_version"),
        projection_revision: p.get("projection_revision"), sources: sources, order: p.get("order")
      },
      traceEvents: [{name: "s1", ph: "X", ts: 1}]
    });
  }
  if (url.includes("/analytics")) return response({project_id: paramsOf(url).get("project_id") || "demo-a", task_summary: {completed_tasks: 1}, watched_exec_runs: {total: 0}});
  return null;
};
run(script); await settle();
await window.__coopTraceUI.selectTask("t-2", "r-1", {projectId: "demo-a", pinned: true});
await settle();
const exportBtn = $("trace-export-btn");
assert.equal(exportBtn.disabled, false, "all sources selected must keep export enabled");
const allExport = await window.__coopTraceUI.exportJson("demo-a");
assert.ok(allExport && allExport.startsWith("coop-trace-"), "all-selected export must keep working");
assert.equal(paramsOf(lastUrl("/trace/export")).get("sources"), null, "all-selected export keeps omitting sources");
for (const box of sourceBoxes) { box.checked = false; box.emit("change"); }
await settle();
assert.equal(exportBtn.disabled, true, "zero selected sources must disable export button");
const exportCountBefore = callsMatching("/trace/export").length;
const blocked = await window.__coopTraceUI.exportJson("demo-a");
assert.equal(blocked, null, "zero-selected export must be rejected before any request");
exportBtn.emit("click");
await settle();
assert.equal(callsMatching("/trace/export").length, exportCountBefore, "no export request may omit sources for zero selection");
assert.match($("trace-status-text").textContent, /来源/);
const cliBox = sourceBoxes.find(b => b.getAttribute("data-source") === "cli_dispatch");
cliBox.checked = true;
cliBox.emit("change");
await settle();
assert.equal(exportBtn.disabled, false, "re-checking one source must re-enable export");
const okExport = await window.__coopTraceUI.exportJson("demo-a");
assert.ok(okExport && okExport.startsWith("coop-trace-"), "partial selection export must work again");
assert.equal(paramsOf(lastUrl("/trace/export")).get("sources"), "cli_dispatch", "partial export must carry selected source filter");
console.log("ok");
"""

_U1_TASK_ORDER_DEFAULT_AND_SYNC_SCENARIO = r"""
handle = url => {
  if (url.includes("/trace/tasks")) return response(CASES.latest_after);
  if (url.includes("/trace/timeline")) {
    const p = paramsOf(url);
    if (p.get("cursor") === "demo-next-2") return response(CASES.completed_next);
    if (p.get("task_key") === "t-2") return response(CASES.completed);
    return response(Object.assign({}, CASES.completed, {
      task: CASES.latest_before.items[0], projection_revision: "d-t1"
    }));
  }
  if (url.includes("/trace/export")) {
    const p = paramsOf(url);
    return response({
      schema: "chrome-trace-event/1", visibility_epoch: "public-a",
      task_scope: {
        project_id: "demo-a", task_key: p.get("task_key"), run_version: p.get("run_version"),
        projection_revision: p.get("projection_revision"), sources: [], order: p.get("order")
      },
      traceEvents: [{ name: "s1", ph: "X", ts: 1 }]
    });
  }
  if (url.includes("/analytics")) return response({ project_id: paramsOf(url).get("project_id") || "demo-a", task_summary: { completed_tasks: 1 }, watched_exec_runs: { total: 0 } });
  return null;
};
run(script); await settle();
assert.equal($("trace-order-select").value, "latest", "control must start at latest");
await window.__coopTraceUI.selectTask("t-2", "r-1", { projectId: "demo-a", pinned: true });
await settle();
assert.equal(paramsOf(lastUrl("/trace/timeline")).get("order"), "latest", "task detail must match latest control");
assert.ok(await window.__coopTraceUI.exportJson("demo-a"), "latest export scope must be accepted");
assert.equal(paramsOf(lastUrl("/trace/export")).get("order"), "latest", "export must match latest control");
const orderSelect = $("trace-order-select");
orderSelect.value = "asc"; orderSelect.emit("change");
await settle();
assert.equal(paramsOf(lastUrl("/trace/timeline")).get("order"), "asc", "detail must follow user asc choice");
$("trace-load-more").emit("click");
await settle();
assert.equal(paramsOf(lastUrl("/trace/timeline")).get("order"), "asc", "pagination must keep user order");
assert.ok(await window.__coopTraceUI.exportJson("demo-a"), "asc export scope must be accepted");
assert.equal(paramsOf(lastUrl("/trace/export")).get("order"), "asc", "export must follow user asc choice");
console.log("ok");
"""


_AX1_LEGACY_STATS_RECHECK = r"""
let viewer = false, releaseStats = [], holdStats = false;
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans:[{span_id:"s", source_kind:"cli_dispatch", label:viewer ? "VIEWER" : "OWNER",
      start_ms:1780272000000, duration_ms:10}],
    tracks:[{track_id:"cli_dispatch",label:"CLI"}], flows:[], viewer, redacted:viewer});
  if (url.includes("/analytics")) {
    const data = {project_id:"proj-a", viewer, redacted:viewer,
      task_summary:{completed_tasks:viewer ? 1 : 4271}, watched_exec_runs:{total:0}};
    if (holdStats) return new Promise(resolve => releaseStats.push(() => resolve(response(data))));
    return response(data);
  }
  return null;
};
run(script); await settle();
await window.__coopTraceUI.reload("proj-a");
assert.match($("trace-completion-stats").innerHTML, /4271/);
document.visibilityState = "hidden"; document.dispatchEvent(new Event("visibilitychange"));
viewer = true; holdStats = true;
document.visibilityState = "visible"; document.dispatchEvent(new Event("visibilitychange"));
await settle();
assert.ok(releaseStats.length);
assert.ok(!$("trace-sensitive-mask").hidden || !$("trace-completion-stats").innerHTML.includes("4271"));
window.dispatchEvent(new CustomEvent("coop:telemetry-updated", {detail:{project_id:"proj-a"}}));
await settle(); holdStats = false;
for (const release of releaseStats) release();
await settle(20);
assert.equal($("trace-sensitive-mask").hidden, true);
assert.doesNotMatch($("trace-completion-stats").innerHTML, /4271/);
document.visibilityState = "hidden"; document.dispatchEvent(new Event("visibilitychange"));
document.visibilityState = "visible";
$("trace-mask-recheck-btn").click(); await settle(20);
assert.equal($("trace-sensitive-mask").hidden, true);
console.log("ok");
"""


_AX1_LEGACY_EXPORT_LOGOUT = r"""
let releaseBlob, signal, downloads = 0, forbidden = false;
const owner = {spans:[{span_id:"old", source_kind:"cli_dispatch", label:"OWNER-OLD-SPAN",
  start_ms:1780272000000, duration_ms:10}], tracks:[{track_id:"cli_dispatch",label:"CLI"}], flows:[]};
handle = (url, init) => {
  if (url.includes("/trace/timeline")) return response(owner);
  if (url.includes("/trace/export")) {
    signal = init.signal;
    if (forbidden) return response({}, 403);
    return {ok:true, status:200, blob:() => new Promise(resolve => { releaseBlob = resolve; })};
  }
  return null;
};
window.URL.createObjectURL = () => { downloads++; return "blob:mock"; };
run(script); await settle();
await window.__coopTraceUI.reload("proj-a");
assert.match($("trace-tracks-canvas").innerHTML, /OWNER-OLD-SPAN/);
const pending = window.__coopTraceUI.exportJson("proj-a"); await settle();
assert.ok(releaseBlob && signal && !signal.aborted);
window.dispatchEvent(new Event("coop:devices-changed"));
assert.equal(signal.aborted, true);
assert.doesNotMatch($("trace-tracks-canvas").innerHTML, /OWNER-OLD-SPAN/);
releaseBlob({}); await pending; await settle();
assert.equal(downloads, 0);
assert.doesNotMatch($("trace-tracks-canvas").innerHTML, /OWNER-OLD-SPAN/);
await window.__coopTraceUI.reload("proj-a"); forbidden = true;
assert.match($("trace-tracks-canvas").innerHTML, /OWNER-OLD-SPAN/);
await window.__coopTraceUI.exportJson("proj-a");
assert.doesNotMatch($("trace-tracks-canvas").innerHTML, /OWNER-OLD-SPAN/);
console.log("ok");
"""


@unittest.skipUnless(_NODE, "node runtime is required")
class TraceTaskTimelineU1NodeTests(unittest.TestCase):
    def test_ax1_10_legacy_recheck_stats_race_and_telemetry_inherit(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(),
                                      _AX1_LEGACY_STATS_RECHECK), "ok")

    def test_ax1_10_legacy_export_auth_guard_and_devices_changed_logout(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(),
                                      _AX1_LEGACY_EXPORT_LOGOUT), "ok")

    def test_ax1_09_legacy_append_filter_drift_discards_old_details(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(),
                                      _AX1_LEGACY_FILTER_DRIFT_SCENARIO), "ok")

    def test_ax1_10_legacy_visibility_recheck_and_auth_events_clear(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(),
                                      _AX1_LEGACY_VISIBILITY_SCENARIO), "ok")

    """WP-U1 TDD & regression tests for v1.2 task timeline, DAG, history pin and security."""

    def test_u1_export_must_ignore_late_previous_task(self) -> None:
        self.assertEqual(_run_u1_node(r"""
let release;
handle=url=>{
 if(url.includes("/trace/timeline"))return response(CASES.completed);
 if(url.includes("/trace/export"))return new Promise(res=>{release=()=>res(response({schema:"chrome-trace-event/1", visibility_epoch:"public-a",task_scope:{project_id:"demo-a",task_key:"t-2",run_version:"r-1",projection_revision:"d-2",sources:[],order:"latest"},traceEvents:[{name:"s1",ph:"X",ts:1}]}));});
 if(url.includes("/analytics"))return response({project_id:paramsOf(url).get("project_id")||"demo-a",task_summary:{completed_tasks:1}});
 return null;
};
run(script);await settle();
await window.__coopTraceUI.selectTask("t-2","r-1",{projectId:"demo-a",pinned:true});
const pending=window.__coopTraceUI.exportJson("demo-a");await settle();
handle=url=>url.includes("/trace/timeline")?new Promise(()=>{}):null;
window.__coopTraceUI.selectTask("t-1","r-1",{projectId:"demo-a",pinned:true});
release();assert.equal(await pending, null);console.log("ok");
"""), "ok")

    def test_u1_logout_clears_source_diagnostics_and_stats(self) -> None:
        self.assertEqual(_run_u1_node(r"""
handle = url => {
 if(url.includes("/trace/timeline"))return response({...CASES.completed,diagnostics:{by_source:{OWNER_PRIVATE:{corrupt:71}},page:{span_count:5}}});
 if(url.includes("/analytics"))return response({project_id:paramsOf(url).get("project_id")||"demo-a",task_summary:{completed_tasks:7821},watched_exec_runs:{total:0}});
 return null;
};
run(script);await settle();
await window.__coopTraceUI.selectTask("t-2","r-1",{projectId:"demo-a",pinned:true});await settle();
function info(){return [$("trace-diag-by-source-list").innerHTML.includes("OWNER_PRIVATE"),$("trace-completion-stats").innerHTML.includes("7821")];}
const beforeLogout = info();
assert.deepEqual(beforeLogout, [true, true]);
window.dispatchEvent(new Event("coop:logout"));await settle();
const afterLogout = info();
assert.deepEqual(afterLogout, [false, false]);
console.log("ok");
"""), "ok")

    def test_u1_default_stub_project_id_must_not_fall_back_to_legacy_timeline(self) -> None:
        self.assertEqual(_run_u1_node(r"""
run(script); await settle();
await window.__coopTraceUI.reload("proj-a");
await settle();
assert.ok(callsMatching("/trace/tasks").length > 0, "tasks endpoint must be requested");
assert.strictEqual(callsMatching("/trace/timeline").length, 0, "default stub must not fall back to legacy timeline");
window.__coopTraceUI.setViewMode("legacy");
await window.__coopTraceUI.reload("proj-a");
await settle();
assert.ok(callsMatching("/trace/timeline").length > 0, "explicit legacy mode must request timeline");
console.log("ok");
"""), "ok")

    def test_u1_markup_has_task_bar_dag_grouping_and_7d_isolation(self) -> None:
        markup = render_trace_timeline_pane_html()
        for token in (
            'id="trace-task-bar"', 'id="trace-history-drawer"', 'id="trace-task-summary"',
            'id="trace-dag-section"', 'id="trace-dag-graph-wrap"', 'id="trace-dag-mobile-list"',
            'id="trace-group-mode"', 'id="trace-pinned-update-banner"',
            'id="trace-contract-banner"', 'id="trace-sensitive-mask"',
            'id="trace-project-7d-stats"', 'id="trace-open-legacy-btn"',
        ):
            self.assertIn(token, markup)

    def test_u1_append_epoch_change_wipes_and_head_reloads(self) -> None:
        for mode in ("epoch_rev", "epoch_only", "rev_only"):
            with self.subTest(mode=mode):
                self.assertEqual(_run_u1_node(_u1_append_epoch_scenario(mode)), "ok")

    def test_u1_13_joint_cases_dag_arrows_blocking_rework_and_pin(self) -> None:
        self.assertEqual(_run_u1_node(_U1_CORE_DAG_AND_13_CASES_SCENARIO), "ok")

    def test_u1_viewer_downgrade_15s_recheck_404_wipe_and_409_drift(self) -> None:
        self.assertEqual(_run_u1_node(_U1_VIEWER_DOWNGRADE_AND_SECURITY_SCENARIO), "ok")

    def test_u1_deeplink_subpath_export_validation_and_legacy_200_reject(self) -> None:
        self.assertEqual(_run_u1_node(_U1_DEEPLINK_EXPORT_AND_LEGACY_REJECTION_SCENARIO), "ok")

    def test_u1_visibility_mask_5s_timeout_401_413_503_and_scale_dag(self) -> None:
        self.assertEqual(_run_u1_node(_U1_VISIBILITY_TIMEOUT_AND_SCALE_SCENARIO), "ok")

    def test_u1_recheck_guard_survives_headers_and_late_body_cannot_unmask(self) -> None:
        for pinned in (False, True):
            with self.subTest(pinned=pinned):
                self.assertEqual(_run_u1_node(_u1_recheck_body_timeout_scenario(pinned)), "ok")

    def test_u1_stale_sse_cannot_override_pinned_task_or_pin_toggle(self) -> None:
        self.assertEqual(_run_u1_node(_U1_STALE_SSE_AND_PIN_SWITCH_SCENARIO), "ok")

    def test_u1_task_order_control_detail_paging_export_stay_synced(self) -> None:
        self.assertEqual(_run_u1_node(_U1_TASK_ORDER_DEFAULT_AND_SYNC_SCENARIO), "ok")

    def test_u1_zero_selected_sources_disable_and_block_task_export(self) -> None:
        self.assertEqual(_run_u1_node(_U1_ZERO_SOURCE_EXPORT_BLOCK_SCENARIO), "ok")

    def test_u1_dom_id_and_js_binding_parity(self) -> None:
        html_str = render_trace_timeline_pane_html()
        js_str = get_trace_timeline_client_js()
        html_ids = set(re.findall(r'id="(trace-[^"]+)"', html_str))
        dyn_ids = set(re.findall(r'id="(trace-[^"]+)"', js_str))
        byid_refs = set(re.findall(r'byId\("(trace-[^"]+)"\)', js_str))
        qs_refs = set(re.findall(r'#(trace-[A-Za-z0-9_-]+)', js_str))
        self.assertEqual(sorted(byid_refs - (html_ids | dyn_ids)), [])
        self.assertEqual(sorted(qs_refs - (html_ids | dyn_ids)), [])
        interactive_ids = set(re.findall(
            r'<(?:button|input|select)\b[^>]*\bid="(trace-[^"]+)"', html_str))
        js_used = byid_refs | qs_refs
        self.assertEqual(sorted(interactive_ids - js_used), [])


_P2_PROJECT_IDENTITY_SCENARIO = r"""
let mode = "ok_a";
handle = url => {
  if (url.includes("/trace/timeline")) {
    return response({
      spans: [{span_id:"s1", source_kind:"cli_dispatch", label:"S1", ts_ms:1780272000000, duration_ms:10}],
      tracks: [{track_id:"cli_dispatch", label:"CLI"}], flows: [], diagnostics: {}, pagination: {}
    });
  }
  if (url.includes("/api/v1/analytics")) {
    if (mode === "ok_a") return response({project_id:"proj-a", task_summary:{completed_tasks:11}, watched_exec_runs:{total:1}});
    if (mode === "ok_b") return response({project_id:"proj-b", task_summary:{completed_tasks:22}, watched_exec_runs:{total:2}});
    if (mode === "wrong") return response({project_id:"proj-other", task_summary:{completed_tasks:99}, watched_exec_runs:{total:0}});
    if (mode === "missing") return response({task_summary:{completed_tasks:99}, watched_exec_runs:{total:0}});
    if (mode === "null") return response({project_id:null, task_summary:{completed_tasks:99}, watched_exec_runs:{total:0}});
    if (mode === "blank") return response({project_id:"   ", task_summary:{completed_tasks:99}, watched_exec_runs:{total:0}});
    if (mode === "num") return response({project_id:123, task_summary:{completed_tasks:99}, watched_exec_runs:{total:0}});
    if (mode === "bool") return response({project_id:true, task_summary:{completed_tasks:99}, watched_exec_runs:{total:0}});
    if (mode === "arr") return response({project_id:["proj-a"], task_summary:{completed_tasks:99}, watched_exec_runs:{total:0}});
    if (mode === "fb_mismatch" || mode === "fb_match" || mode === "fb_missing") return response({error:"not_found"}, 404);
  }
  if (url.includes("/api/v1/control-center/analytics")) {
    if (mode === "fb_mismatch") return response({project_id:"proj-other", task_summary:{completed_tasks:77}, watched_exec_runs:{total:0}});
    if (mode === "fb_missing") return response({task_summary:{completed_tasks:77}, watched_exec_runs:{total:0}});
    if (mode === "fb_match") return response({project_id:"proj-a", task_summary:{completed_tasks:33}, watched_exec_runs:{total:0}});
  }
  return null;
};
run(script); await settle();
const ui = window.__coopTraceUI;
assert.equal(ui.matchesRequestedProject({project_id:"proj-a"}, "proj-a"), true);
assert.equal(ui.matchesRequestedProject({}, "proj-a"), false);
for (const bad of [{project_id:"proj-other"}, {project_id:null}, {project_id:"  "}, {project_id:123}, {project_id:true}, {project_id:["proj-a"]}]) {
  assert.equal(ui.matchesRequestedProject(bad, "proj-a"), false, "strict project_id reject: " + JSON.stringify(bad));
}
await ui.reload("proj-a"); await settle();
const box = $("trace-completion-stats");
assert.equal(box.getAttribute("data-stats-state"), "ready");
assert.equal(statValue(box.innerHTML, "completed_tasks"), "11");
for (const badMode of ["wrong", "missing", "null", "blank", "num", "bool", "arr", "fb_mismatch", "fb_missing"]) {
  mode = badMode;
  await ui.loadCompletionStats("proj-a"); await settle();
  assert.equal(box.getAttribute("data-stats-state"), "error", "mode " + badMode + " must reject");
  assert.match(box.innerHTML, /项目统计归属不可核验/, "mode " + badMode + " must show mismatch message");
  assert.doesNotMatch(box.innerHTML, />99<|>77</, "mode " + badMode + " must not render foreign count");
}
mode = "fb_match";
await ui.loadCompletionStats("proj-a"); await settle();
assert.equal(box.getAttribute("data-stats-state"), "ready");
assert.equal(statValue(box.innerHTML, "completed_tasks"), "33");
mode = "ok_b";
await ui.reload("proj-b"); await settle();
assert.equal(statValue(box.innerHTML, "completed_tasks"), "22");
assert.doesNotMatch(box.innerHTML, />33<|>11</);
mode = "ok_b";
await ui.reload("proj-a"); await settle();
assert.equal(box.getAttribute("data-stats-state"), "error");
assert.match(box.innerHTML, /项目统计归属不可核验/);
assert.doesNotMatch(box.innerHTML, />22</);
console.log("ok");
"""

_P2_COST_AND_CREDIT_SCENARIO = r"""
run(script); await settle();
const ui = window.__coopTraceUI;
const freeUnk = ui.formatCostEstimate({cost_source:"free_tier_policy", cost_usd:0, usage_source:"unknown"});
assert.equal(freeUnk.text, "$0.00 (免费策略)");
assert.equal(freeUnk.unknown, false);
const freeRep = ui.formatCostEstimate({cost_source:"free_tier_policy", cost_usd:0, usage_source:"runtime_reported"});
assert.equal(freeRep.text, "$0.00 (免费策略)");
const unsplitOk = ui.formatCostEstimate({cost_source:"total_tokens_unsplit", usage_source:"runtime_reported", cost_usd:null});
assert.equal(unsplitOk.text, "总 Token 未拆分 (无单价估算)");
assert.equal(unsplitOk.unknown, true);
for (const bad of [
  {cost_source:"total_tokens_unsplit", usage_source:"runtime_reported", cost_usd:0},
  {cost_source:"total_tokens_unsplit", usage_source:"runtime_reported", cost_usd:1.5},
  {cost_source:"total_tokens_unsplit", usage_source:"runtime_reported", cost_usd:-0.1},
  {cost_source:"total_tokens_unsplit", usage_source:"runtime_reported", cost_usd:true},
  {cost_source:"total_tokens_unsplit", usage_source:"runtime_reported", cost_usd:false},
  {cost_source:"total_tokens_unsplit", usage_source:"runtime_reported", cost_usd:null, known:false}
]) {
  const res = ui.formatCostEstimate(bad);
  assert.equal(res.text, "unknown", "bad unsplit must fail-closed: " + JSON.stringify(bad));
  assert.equal(res.unknown, true);
}
assert.equal(ui.formatCostEstimate({cost_source:"pricing_table", usage_source:"runtime_reported", cost_usd:0.1234}).text, "$0.1234 (pricing_table)");
assert.equal(ui.formatCostEstimate({cost_source:"public_prior_pricing", usage_source:"runtime_reported", cost_usd:1.5}).text, "$1.5000 (public_prior_pricing)");
const partial = ui.formatCostEstimate({cost_source:"partial", cost_usd:0.0001});
assert.equal(partial.text, "$0.0001 (partial)");
assert.equal(partial.unknown, false);
assert.equal(partial.state, "partial");
for (const badPartial of [-0.1, true, null, undefined, "0.0001"]) {
  const res = ui.formatCostEstimate({cost_source:"partial", cost_usd:badPartial});
  assert.equal(res.text, "unknown", "invalid partial must fail-closed: " + String(badPartial));
  assert.equal(res.unknown, true);
}
const zeroMult = ui.formatCreditMultiplier(0);
assert.equal(zeroMult, "0x（零积分）");
assert.doesNotMatch(zeroMult, /免费/);
assert.equal(ui.formatCreditMultiplier(1.25), "1.25x");
for (const badMult of [null, undefined, -1, NaN, "0", true]) {
  assert.equal(ui.formatCreditMultiplier(badMult), "unknown");
}
ui.renderSpanTable([
  {span_id:"sp-u", source_kind:"cli_dispatch", display_title:"UnkCost", role:"EXEC-E1", status:"ok", start_ms:100, end_ms:200, credit_multiplier:0, cost_estimate:null},
  {span_id:"sp-p", source_kind:"cli_dispatch", display_title:"Priced", role:"EXEC-E2", status:"ok", start_ms:200, end_ms:300, credit_multiplier:0, cost_estimate:{cost_source:"pricing_table", usage_source:"runtime_reported", cost_usd:0.25}},
  {span_id:"sp-f", source_kind:"cli_dispatch", display_title:"Free", role:"EXEC-E3", status:"ok", start_ms:300, end_ms:400, credit_multiplier:0, cost_estimate:{cost_source:"free_tier_policy", usage_source:"unknown", cost_usd:0}}
]);
const tbl = $("trace-span-table-wrap").innerHTML;
const rowU = tbl.match(/data-span-id="sp-u"[\s\S]*?<\/tr>/)[0];
assert.match(rowU, /unknown · 0x（零积分）/);
assert.doesNotMatch(rowU, /免费/);
const rowP = tbl.match(/data-span-id="sp-p"[\s\S]*?<\/tr>/)[0];
assert.match(rowP, /\$0\.2500 \(pricing_table\) · 0x（零积分）/);
assert.doesNotMatch(rowP, /免费/);
const rowF = tbl.match(/data-span-id="sp-f"[\s\S]*?<\/tr>/)[0];
assert.match(rowF, /\$0\.00 \(免费策略\) · 0x（零积分）/);
console.log("ok");
"""

_P2_FOUR_STATE_SUMMARY_SCENARIO = r"""
run(script); await settle();
const ui = window.__coopTraceUI;
for (const usd of [0, 0.00001, 0.0012, 0.01]) {
  const tuMix = ui.formatFourStateCostSummary({
    priced_call_count: 1, free_tier_call_count: 1,
    total_tokens_unsplit_count: 1, unknown_cost_count: 1, known_cost_usd: usd
  }, "task_usage");
  assert.doesNotMatch(tuMix.text, /\$0\.00/, "task_usage mix must not contain $0.00 for " + usd);
  assert.match(tuMix.text, /部分覆盖/);
  const cbMix = ui.formatFourStateCostSummary({
    priced_count: 1, free_tier_count: 1,
    total_tokens_unsplit_count: 1, unknown_count: 1, known_cost_usd: usd
  }, "cost_breakdown");
  assert.doesNotMatch(cbMix.text, /\$0\.00/, "cost_breakdown mix must not contain $0.00 for " + usd);
  assert.match(cbMix.text, /部分覆盖/);
}
assert.equal(ui.formatFourStateCostSummary({
  priced_call_count: 0, free_tier_call_count: 3,
  total_tokens_unsplit_count: 0, unknown_cost_count: 0, known_cost_usd: 0
}, "task_usage").text, "$0.00 (免费策略)");
assert.equal(ui.formatFourStateCostSummary({
  priced_count: 0, free_tier_count: 2,
  total_tokens_unsplit_count: 0, unknown_count: 0, known_cost_usd: 0
}, "cost_breakdown").text, "$0.00 (免费策略)");
for (const [obj, kind] of [
  [{priced_call_count: 1, free_tier_call_count: 0, total_tokens_unsplit_count: 0, known_cost_usd: 0}, "task_usage"],
  [{priced_call_count: 1, free_tier_call_count: 0, total_tokens_unsplit_count: 0, unknown_cost_count: 0}, "task_usage"],
  [{priced_call_count: true, free_tier_call_count: 0, total_tokens_unsplit_count: 0, unknown_cost_count: 0, known_cost_usd: 0}, "task_usage"],
  [{priced_count: 1, free_tier_count: false, total_tokens_unsplit_count: 0, unknown_count: 0, known_cost_usd: 0}, "cost_breakdown"],
  [{priced_count: 1, free_tier_count: 0, total_tokens_unsplit_count: 0, unknown_count: 0}, "cost_breakdown"]
]) {
  const res = ui.formatFourStateCostSummary(obj, kind);
  assert.equal(res.text, "unknown", "fail-closed expected for " + JSON.stringify(obj));
  assert.equal(res.unknown, true);
}
console.log("ok");
"""

_P2_DURATION_LABELS_SCENARIO = r"""
let activeCase = "neutral";
const basePayload = (task, viewer) => ({
  schema: "synodx-trace-task-timeline/1", project_id: "demo-a",
  visibility_epoch: viewer ? "v-ep" : "o-ep", projection_revision: "rev-" + activeCase,
  task,
  dag: {nodes: [{node_id:"n1", group_id:"g1", group_kind: viewer ? "restricted" : "wp", group_label:"WP-1", title:"N1", status:"ok", span_ids:["sp-1"]}], edges: [], tentative_links: []},
  tracks: [{track_id:"t1", label:"T1", plugin_id: viewer ? "" : "p1", kind: viewer ? "" : "exec"}],
  spans: [{span_id:"sp-1", node_id:"n1", source_kind: viewer ? "" : "cli_dispatch", source_record_id: viewer ? "" : "r1", display_title:"S1", status:"ok", start_ms:1780272000000, duration_ms:2000}],
  flows: [], diagnostics: {by_source: viewer ? {} : {cli_dispatch:{corrupt:0, unreadable:0, unlinked:0}}, task:{nodes_total:1, nodes_returned:1, edges_total:0, edges_returned:0, truncated:false}, page:{span_count:1, unlinked:0}},
  pagination: {limit:50, has_more:false, next_cursor:null, drifted:false}
});
handle = url => {
  if (url.includes("/analytics")) return response({project_id:"demo-a", task_summary:{completed_tasks:1}, watched_exec_runs:{total:0}});
  if (url.includes("/trace/timeline")) {
    const baseTask = {task_key:"t-" + activeCase, run_version:"r-1", title:"Task " + activeCase, status:"succeeded"};
    if (activeCase === "neutral") return response(basePayload({...baseTask, started_at_ms:1000, finished_at_ms:5000}, false));
    if (activeCase === "merged_owner") return response(basePayload({...baseTask, started_at_ms:1000, finished_at_ms:5000, terminal_source:"result_md_declared"}, false));
    if (activeCase === "wall_owner") return response(basePayload({...baseTask, started_at_ms:1000, finished_at_ms:5000, terminal_source:"ledger_finalized"}, false));
    if (activeCase === "obs_only") return response(basePayload({...baseTask, status:"running", started_at_ms:1000, finished_at_ms:null, observed_duration_ms:4500}, false));
    if (activeCase === "merged_viewer") return response(basePayload({...baseTask, started_at_ms:1000, finished_at_ms:5000, terminal_source:"result_md_declared"}, true));
  }
  return null;
};
run(script); await settle();
const checks = [
  ["neutral", "任务时间跨度"],
  ["merged_owner", "已合入 · 观测跨度"],
  ["wall_owner", "本任务墙钟耗时"],
  ["obs_only", "观测跨度（未宣称终态）"],
  ["merged_viewer", "任务时间跨度"]
];
for (const [name, expectedLabel] of checks) {
  activeCase = name;
  await window.__coopTraceUI.selectTask("t-" + name, "r-1", {projectId:"demo-a", pinned:true, skipEpochCheck:true});
  await settle();
  const html = $("trace-task-summary").innerHTML;
  assert.match(html, new RegExp(expectedLabel.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")), name + " must show " + expectedLabel);
  if (name === "merged_viewer") assert.doesNotMatch(html, /已合入 · 观测跨度/);
}
console.log("ok");
"""

_P2_DAG_TABLE_STATS_VIEWER_SCENARIO = r"""
let viewerMode = false;
const makeTaskDetail = (viewer) => ({
  schema: "synodx-trace-task-timeline/1", project_id: "demo-a",
  visibility_epoch: viewer ? "ep-viewer" : "ep-owner", projection_revision: viewer ? "rev-v" : "rev-o",
  task: {
    task_key: "t-dag", run_version: "r-1", title: "Phase2 DAG Task", status: "succeeded",
    started_at_ms: 1780272000000, finished_at_ms: 1780272010000, terminal_source: "ledger_finalized",
    usage_summary: viewer ? undefined : {
      total_tokens: 12500, token_covered_count: 2, total_model_calls: 2,
      priced_call_count: 1, free_tier_call_count: 1, total_tokens_unsplit_count: 0, unknown_cost_count: 0,
      known_cost_usd: 0.045, known_credit_units: 1.5, credit_known_count: 2
    }
  },
  dag: {
    nodes: [
      {node_id:"n1", group_id:"wp-1", group_kind: viewer ? "restricted" : "wp", group_label:"WP-1 很长的轨道标题用于验证两行折行", title:"执行实现", role_label:"EXEC-E1", status:"ok", span_ids:["sp-1"]},
      {node_id:"n2", group_id:"wp-2", group_kind: viewer ? "restricted" : "wp", group_label:"WP-2 顾问轨道", title:"顾问评审", role_label:"ADVISORY-1", advisory_only:true, voting_weight:0, audit_verdict:"CLEAR", status:"ok", span_ids:["sp-2"]}
    ],
    edges: [{flow_id:"f1", from_endpoint_id:"n1", to_endpoint_id:"n2", relation_type:"reviews", state:"satisfied", evidence_version:"v1"}],
    tentative_links: []
  },
  tracks: [{track_id:"cli_dispatch", label:"CLI", plugin_id: viewer ? "" : "p1", kind: viewer ? "" : "exec"}],
  spans: [
    {span_id:"sp-1", node_id:"n1", source_kind: viewer ? "" : "cli_dispatch", source_record_id: viewer ? "" : "r1", display_title:"执行实现", role:"EXEC-E1", status:"ok", pool: viewer ? "" : "pool-alpha", selected_model: viewer ? "" : "model-a", plan_id: viewer ? "" : "plan-1", start_ms:1780272000000, duration_ms:3000, token_usage: viewer ? null : {usage_source:"runtime_reported", total_tokens:8000}, cost_estimate: viewer ? null : {cost_source:"pricing_table", usage_source:"runtime_reported", cost_usd:0.045}, credit_multiplier: viewer ? null : 1.5},
    {span_id:"sp-2", node_id:"n2", source_kind: viewer ? "" : "cli_dispatch", source_record_id: viewer ? "" : "r2", display_title:"顾问评审", role:"ADVISORY-1", advisory_only:true, audit_verdict:"CLEAR", status:"ok", pool: viewer ? "" : "pool-beta", selected_model: viewer ? "" : "model-free", start_ms:1780272004000, duration_ms:2000, token_usage: viewer ? null : {usage_source:"runtime_reported", total_tokens:4500}, cost_estimate: viewer ? null : {cost_source:"free_tier_policy", usage_source:"runtime_reported", cost_usd:0}, credit_multiplier: viewer ? null : 0}
  ],
  flows: [],
  diagnostics: {by_source: viewer ? {} : {cli_dispatch:{corrupt:0, unreadable:0, unlinked:0}}, task:{nodes_total:2, nodes_returned:2, edges_total:1, edges_returned:1, truncated:false}, page:{span_count:2, unlinked:0}},
  pagination: {limit:50, has_more:false, next_cursor:null, drifted:false}
});
handle = url => {
  if (url.includes("/trace/timeline")) return response(makeTaskDetail(viewerMode));
  if (url.includes("/analytics")) {
    return response({
      project_id: "demo-a",
      redacted: viewerMode, viewer: viewerMode,
      task_summary: {completed_tasks: 4, succeeded_tasks: 3, failed_tasks: 1, task_success_rate: 0.75},
      slice_task_summary: viewerMode ? undefined : {
        completed_tasks: 2, total_tasks: 2, succeeded_tasks: 2, failed_tasks: 0,
        task_success_rate: 1.0, p50_task_wall_duration_ms: 10000, audit_calls: 1
      },
      cost_breakdown: viewerMode ? undefined : {
        priced_count: 1, free_tier_count: 1, total_tokens_unsplit_count: 0, unknown_count: 0,
        known_cost_usd: 0.045, credit_known_count: 2, total_count: 2, known_credit_units: 1.5
      },
      watched_exec_runs: {total: 1}
    });
  }
  return null;
};
run(script); await settle();
const ui = window.__coopTraceUI;
assert.equal(ui.traceGutterPx(), 148);
const layout = ui.computeDagLayout({
  nodes: [{node_id:"a", group_id:"g1"}, {node_id:"b", group_id:"g2"}], edges: []
});
assert.equal(layout.positions.a.w, 232);
assert.equal(layout.positions.a.h, 76);
assert.equal(layout.positions.b.y - layout.positions.a.y, 104);
await ui.selectTask("t-dag", "r-1", {projectId:"demo-a", pinned:true});
await ui.loadCompletionStats("demo-a");
await settle();
const dagHtml = $("trace-dag-graph-wrap").innerHTML;
assert.match(dagHtml, /width:232px;height:76px/);
assert.match(dagHtml, /0 票权顾问/);
const tableHtml = $("trace-span-table-wrap").innerHTML;
const thCount = (tableHtml.match(/<th>/g) || []).length;
assert.equal(thCount, 7, "detail table must have 7 columns");
assert.match(tableHtml, /class="trace-role-cell"/);
assert.match(tableHtml, /Token \/ 成本 \/ 倍率/);
ui.selectDagNode("n1");
assert.match($("trace-span-inspector").innerHTML, /data-field="credit_multiplier"/);
assert.match($("trace-span-inspector").innerHTML, /1\.5x/);
assert.match($("trace-span-inspector").innerHTML, /trace-jump-plan-review/);
const statsHtml = $("trace-completion-stats").innerHTML;
assert.match(statsHtml, /data-stats-group="slice_task"/);
assert.match(statsHtml, /data-stats-group="dispatch_group"/);
assert.match(statsHtml, /data-stat="cost_breakdown"/);
assert.match(statsHtml, /data-stat="credit_units"/);
assert.match($("trace-task-summary").innerHTML, /trace-task-usage-chip/);
viewerMode = true;
await ui.selectTask("t-dag", "r-1", {projectId:"demo-a", pinned:true});
await ui.loadCompletionStats("demo-a");
await settle();
assert.doesNotMatch($("trace-task-summary").innerHTML, /trace-task-usage-chip/);
assert.doesNotMatch($("trace-completion-stats").innerHTML, /data-stats-group="slice_task"/);
assert.doesNotMatch($("trace-span-inspector").innerHTML, /trace-jump-plan-review/);
assert.match($("trace-span-table-wrap").innerHTML, /\[redacted\]/);
window.dispatchEvent(new Event("coop:logout")); await settle();
assert.equal($("trace-task-summary").innerHTML, "");
assert.equal($("trace-dag-graph-wrap").innerHTML, "");
console.log("ok");
"""


_P2_CONCURRENT_OWNER_STATS_VIEWER_WIPE_SCENARIO = r"""
let analyticsCount = 0;
let releaseTasks = null;
let releaseTimeline = null;
let releaseLateStats = null;
const ownerAnalytics = {
  project_id: "demo-a",
  task_summary: {completed_tasks: 4, succeeded_tasks: 4, failed_tasks: 0, task_success_rate: 1.0},
  slice_task_summary: {
    completed_tasks: 2, total_tasks: 2, succeeded_tasks: 2, failed_tasks: 0,
    task_success_rate: 1.0, p50_task_wall_duration_ms: 10000, audit_calls: 1
  },
  cost_breakdown: {
    priced_count: 2, free_tier_count: 0, total_tokens_unsplit_count: 0, unknown_count: 0,
    known_cost_usd: 123.4567, credit_known_count: 2, total_count: 2, known_credit_units: 6.7
  },
  watched_exec_runs: {total: 1}
};
const viewerTasks = {
  schema: "synodx-trace-tasks/1", project_id: "demo-a",
  visibility_epoch: "ep-viewer", projection_revision: "rev-tasks-v",
  items: [{task_key: "t-race", run_version: "r-1", title: "Viewer Race Task", status: "succeeded"}],
  pagination: {limit: 20, has_more: false, next_cursor: null}
};
const viewerDetail = {
  schema: "synodx-trace-task-timeline/1", project_id: "demo-a",
  visibility_epoch: "ep-viewer", projection_revision: "rev-detail-v",
  task: {task_key: "t-race", run_version: "r-1", title: "Viewer Race Task", status: "succeeded", started_at_ms: 1000, finished_at_ms: 5000},
  dag: {nodes: [{node_id:"n1", group_id:"g1", group_kind:"restricted", group_label:"WP-1", title:"N1", status:"ok", span_ids:["sp-1"]}], edges: [], tentative_links: []},
  tracks: [{track_id:"t1", label:"T1", plugin_id:"", kind:""}],
  spans: [{span_id:"sp-1", node_id:"n1", source_kind:"", source_record_id:"", display_title:"S1", status:"ok", start_ms:1000, duration_ms:2000}],
  flows: [],
  diagnostics: {by_source: {}, task:{nodes_total:1, nodes_returned:1, edges_total:0, edges_returned:0, truncated:false}, page:{span_count:1, unlinked:0}},
  pagination: {limit:50, has_more:false, next_cursor:null, drifted:false}
};
handle = url => {
  if (url.includes("/analytics")) {
    analyticsCount += 1;
    if (analyticsCount === 1) return response(ownerAnalytics);
    return new Promise(res => { releaseLateStats = () => res(response(ownerAnalytics)); });
  }
  if (url.includes("/trace/tasks")) {
    return new Promise(res => { releaseTasks = () => res(response(viewerTasks)); });
  }
  if (url.includes("/trace/timeline")) {
    return new Promise(res => { releaseTimeline = () => res(response(viewerDetail)); });
  }
  return null;
};
run(script); await settle();
const ui = window.__coopTraceUI;
const reloadPending = ui.reload("demo-a");
await settle();
const box = $("trace-completion-stats");
assert.equal(box.getAttribute("data-stats-state"), "ready");
assert.match(box.innerHTML, /\$123\.4567/);
assert.match(box.innerHTML, /6\.7x/);
assert.match(box.innerHTML, /data-stats-group="slice_task"/);
assert.ok(releaseTasks, "tasks request must still be pending");
const lateStatsPending = ui.loadCompletionStats("demo-a");
await settle();
assert.ok(releaseLateStats, "late owner stats request must be in flight");
releaseTasks(); await settle();
assert.ok(releaseTimeline, "viewer timeline request must be triggered");
releaseTimeline(); await reloadPending; await settle();
assert.equal(box.getAttribute("data-stats-state"), "redacted");
assert.doesNotMatch(box.innerHTML, /\$123\.4567/);
assert.doesNotMatch(box.innerHTML, /6\.7x/);
assert.doesNotMatch(box.innerHTML, /data-stats-group="slice_task"/);
releaseLateStats(); await lateStatsPending; await settle();
assert.equal(box.getAttribute("data-stats-state"), "redacted");
assert.doesNotMatch(box.innerHTML, /\$123\.4567/);
assert.doesNotMatch(box.innerHTML, /6\.7x/);
assert.doesNotMatch(box.innerHTML, /data-stats-group="slice_task"/);
console.log("ok");
"""

_P2_ZERO_CREDIT_DENOMINATOR_SCENARIO = r"""
handle = url => {
  if (url.includes("/trace/timeline")) {
    return response({
      schema: "synodx-trace-task-timeline/1", project_id: "demo-a",
      visibility_epoch: "ep-owner", projection_revision: "rev-zc",
      task: {
        task_key: "t-zc", run_version: "r-1", title: "Zero Credit Task", status: "succeeded",
        started_at_ms: 1780272000000, finished_at_ms: 1780272005000, terminal_source: "ledger_finalized",
        usage_summary: {
          total_tokens: 5000, token_covered_count: 1, total_model_calls: 2,
          priced_call_count: 1, free_tier_call_count: 0, total_tokens_unsplit_count: 0, unknown_cost_count: 1,
          known_cost_usd: 0.12, known_credit_units: 0, credit_known_count: 1
        }
      },
      dag: {nodes: [{node_id:"n1", group_id:"wp-1", group_kind:"wp", group_label:"WP-1", title:"N1", status:"ok", span_ids:["sp-1"]}], edges: [], tentative_links: []},
      tracks: [{track_id:"cli_dispatch", label:"CLI", plugin_id:"p1", kind:"exec"}],
      spans: [{span_id:"sp-1", node_id:"n1", source_kind:"cli_dispatch", source_record_id:"r1", display_title:"S1", role:"EXEC-E1", status:"ok", start_ms:1780272000000, duration_ms:1000}],
      flows: [],
      diagnostics: {by_source: {cli_dispatch:{corrupt:0, unreadable:0, unlinked:0}}, task:{nodes_total:1, nodes_returned:1, edges_total:0, edges_returned:0, truncated:false}, page:{span_count:1, unlinked:0}},
      pagination: {limit:50, has_more:false, next_cursor:null, drifted:false}
    });
  }
  if (url.includes("/analytics")) {
    return response({
      project_id: "demo-a",
      task_summary: {completed_tasks: 2, succeeded_tasks: 2, failed_tasks: 0, task_success_rate: 1.0},
      slice_task_summary: {completed_tasks: 1, total_tasks: 1, succeeded_tasks: 1, failed_tasks: 0, task_success_rate: 1.0},
      cost_breakdown: {
        priced_count: 1, free_tier_count: 0, total_tokens_unsplit_count: 0, unknown_count: 1,
        known_cost_usd: 0.12, known_credit_units: 0, credit_known_count: 1, total_count: 2
      },
      watched_exec_runs: {total: 0}
    });
  }
  return null;
};
run(script); await settle();
const ui = window.__coopTraceUI;
await ui.selectTask("t-zc", "r-1", {projectId:"demo-a", pinned:true});
await ui.loadCompletionStats("demo-a");
await settle();
const summaryHtml = $("trace-task-summary").innerHTML;
const creditChipMatch = summaryHtml.match(/data-task-stat="credits"[\s\S]*?<\/strong><\/span>/);
assert.ok(creditChipMatch, "task summary must render credits chip");
assert.match(creditChipMatch[0], /0x（零积分）（1\/2）/);
assert.doesNotMatch(creditChipMatch[0], /免费/);
const statsHtml = $("trace-completion-stats").innerHTML;
const creditVal = statValue(statsHtml, "credit_units");
assert.equal(creditVal, "0x（零积分）（1/2）");
assert.doesNotMatch(creditVal, /免费/);
console.log("ok");
"""


_P2_CROSS_PAGE_FLOW_MERGE_SCENARIO = r"""
let sawCursor = false;
const crossEdge = {
  flow_id: "flow-cross-1", relation_type: "triggers",
  from_endpoint_id: "s-1", to_endpoint_id: "s-2", evidence_version: "v1"
};
const spanRow = (sid, title, ts) => ({
  span_id: sid, node_id: "n-" + sid, track_id: "t",
  source_kind: "cli_dispatch", source_record_id: "r-" + sid,
  display_title: title, status: "ok", ts_ms: ts, duration_ms: 100
});
handle = url => {
  if (url.includes("/trace/timeline")) {
    const p = paramsOf(url);
    if (p.get("cursor")) {
      sawCursor = true;
      return response({
        schema: "trace-timeline/1", project_id: "demo-a",
        tracks: [{track_id: "t", label: "Track"}],
        spans: [spanRow("s-2", "Second", 2000)],
        flows: [], cross_page_flows: [crossEdge],
        markers: [], diagnostics: {},
        pagination: {limit: 1, offset: 1, total: 2, has_more: false,
                     next_cursor: null, drifted: false}
      });
    }
    return response({
      schema: "trace-timeline/1", project_id: "demo-a",
      tracks: [{track_id: "t", label: "Track"}],
      spans: [spanRow("s-1", "First", 1000)],
      flows: [], cross_page_flows: [crossEdge],
      markers: [], diagnostics: {},
      pagination: {limit: 1, offset: 0, total: 2, has_more: true,
                   next_cursor: "next-page", drifted: false}
    });
  }
  if (url.includes("/analytics")) return response({project_id: "demo-a"});
  return null;
};
run(script); await settle();
const ui = window.__coopTraceUI;
ui.setViewMode("legacy");
await ui.reload("demo-a"); await settle();
assert.match($("trace-tracks-canvas").innerHTML, /First/);
await ui.reload("demo-a", {append: true}); await settle();
assert.ok(sawCursor, "append must request the next page cursor");
assert.match($("trace-tracks-canvas").innerHTML, /Second/);
const table = $("trace-span-table-wrap");
const clickRow = sid => {
  const row = {
    getAttribute: key => key === "data-span-id" ? sid : "",
    closest: sel => sel === ".trace-span-row" ? row : null
  };
  table.dispatchEvent({type: "click", target: row});
};
clickRow("s-1");
const firstInspector = $("trace-span-inspector").innerHTML;
assert.match(firstInspector, /triggers/);
assert.match(firstInspector, /s-1 -&gt; s-2/);
assert.equal((firstInspector.match(/trace-flow-rel/g) || []).length, 1);
clickRow("s-2");
const secondInspector = $("trace-span-inspector").innerHTML;
assert.match(secondInspector, /triggers/);
assert.equal((secondInspector.match(/trace-flow-rel/g) || []).length, 1);
console.log("ok");
"""

_TR04_TASK_USAGE_SUBTOTAL_SCENARIO = r"""
handle = url => {
  if (url.includes("/trace/timeline")) {
    return response({
      schema: "synodx-trace-task-timeline/1", project_id: "demo-a",
      visibility_epoch: "ep-owner", projection_revision: "rev-sub",
      task: {
        task_key: "t-sub", run_version: "r-1", title: "Partial Subtotal",
        status: "succeeded", started_at_ms: 1780272000000,
        finished_at_ms: 1780272005000, terminal_source: "ledger_finalized",
        usage_summary: {
          total_tokens: null, known_total_tokens_subtotal: 140,
          total_tokens_covered_count: 1, total_model_calls: 2,
          token_covered_count: 1, priced_call_count: 1,
          free_tier_call_count: 0, total_tokens_unsplit_count: 0,
          unknown_cost_count: 1, known_cost_usd: 0.12,
          known_credit_units: 0, credit_known_count: 1
        }
      },
      dag: {nodes: [{node_id:"n1", group_id:"g1", group_kind:"unassigned",
        group_label:"Unassigned", title:"N1", status:"ok", span_ids:["sp-1"]}],
        edges: [], tentative_links: []},
      tracks: [{track_id:"cli_dispatch", label:"CLI", plugin_id:"p1", kind:"exec"}],
      spans: [{span_id:"sp-1", node_id:"n1", source_kind:"cli_dispatch",
        source_record_id:"r1", display_title:"S1", role:"EXEC-E1", status:"ok",
        start_ms:1780272000000, duration_ms:1000}],
      flows: [],
      diagnostics: {by_source: {cli_dispatch:{corrupt:0, unreadable:0, unlinked:0}},
        task: {nodes_total:1, nodes_returned:1, edges_total:0, edges_returned:0,
               truncated:false},
        page: {span_count:1, unlinked:0}},
      pagination: {limit:50, has_more:false, next_cursor:null, drifted:false}
    });
  }
  if (url.includes("/analytics")) {
    return response({project_id: "demo-a",
      task_summary: {completed_tasks: 1, succeeded_tasks: 1, failed_tasks: 0},
      watched_exec_runs: {total: 0}});
  }
  return null;
};
run(script); await settle();
await window.__coopTraceUI.selectTask("t-sub", "r-1",
  {projectId: "demo-a", pinned: true});
await settle();
const html = $("trace-task-summary").innerHTML;
const hit = html.match(
  /data-task-stat="tokens"[\s\S]*?<strong class="trace-stats-value">([^<]*)<\/strong>/);
assert.ok(hit, "task usage token chip must render");
const tokenText = hit[1];
assert.match(tokenText, /已知小计/);
assert.match(tokenText, /140/);
assert.match(tokenText, /1\/2/);
assert.doesNotMatch(tokenText, /100%/);
assert.doesNotMatch(tokenText, /^140/);
console.log("ok");
"""

_TR05_EXPORT_LEGACY_NO_PAGINATION_AND_413_SCENARIO = r"""
for (const s of ["cli_dispatch","watched_exec","mobile_turn",
  "session_ledger","plan_review","project_stage","trellis_spec"]) {
  addSourceBox(s, true);
}
let exportMode = "413", downloads = 0;
window.URL.createObjectURL = () => { downloads += 1; return "blob:mock"; };
handle = url => {
  if (url.includes("/trace/timeline")) return response({
    spans: [{span_id:"sp-a", source_kind:"cli_dispatch", label:"SPAN-A",
      ts_ms:1780272000000, duration_ms:10}],
    tracks: [{track_id:"cli_dispatch", label:"CLI"}], flows: [],
    diagnostics: {}, pagination: {}
  });
  if (url.includes("/trace/export")) {
    if (exportMode === "413") return response({error:"trace_scope_too_large"}, 413);
    if (exportMode === "403") return response({error:"forbidden"}, 403);
    return response({traceEvents: []});
  }
  if (url.includes("/analytics")) return response({
    project_id: paramsOf(url).get("project_id") || "proj-a",
    task_summary: {completed_tasks: 1}, watched_exec_runs: {total: 0}
  });
  return null;
};
run(script); await settle();
await window.__coopTraceUI.reload("proj-a"); await settle();
const orderSelect = $("trace-order-select");
orderSelect.value = "latest"; orderSelect.emit("change"); await settle();
const watchedBox = sourceBoxes.find(b => b.getAttribute("data-source") === "watched_exec");
watchedBox.checked = false; watchedBox.emit("change"); await settle();
const blocked = await window.__coopTraceUI.exportJson("proj-a");
assert.equal(blocked, null);
const exportCall = callsMatching("/trace/export").slice(-1)[0];
const p = paramsOf(exportCall.url);
assert.equal(p.get("project"), "proj-a");
assert.equal(p.get("project_id"), "proj-a");
assert.equal(p.get("order"), "latest");
assert.ok(!p.get("sources").split(",").includes("watched_exec"));
assert.equal(p.get("limit"), null);
assert.equal(p.get("cursor"), null);
assert.doesNotMatch(exportCall.url, /[?&](limit|cursor)=/);
assert.ok(exportCall.headers && typeof exportCall.headers === "object");
assert.equal(downloads, 0);
assert.match($("trace-status-text").textContent, /413/);
assert.match($("trace-status-text").textContent, /上限/);
await window.__coopTraceUI.reload("proj-a"); await settle();
assert.match($("trace-tracks-canvas").innerHTML, /SPAN-A/);
exportMode = "403";
await window.__coopTraceUI.exportJson("proj-a"); await settle();
assert.doesNotMatch($("trace-tracks-canvas").innerHTML, /SPAN-A/);
console.log("ok");
"""


@unittest.skipUnless(_NODE, "node runtime is required")
class TraceCostTruthClosureNodeTests(unittest.TestCase):
    """Step 0B TR-04/TR-05 UI truth: subtotal rendering and unpaginated export."""

    def test_tr04_task_usage_renders_local_subtotal_and_covered_denominator(self) -> None:
        self.assertEqual(
            _run_t3_node(get_trace_timeline_client_js(),
                         _TR04_TASK_USAGE_SUBTOTAL_SCENARIO, legacy=False),
            "ok")

    def test_tr05_export_legacy_omits_pagination_and_handles_413(self) -> None:
        self.assertEqual(
            _run_t3_node(get_trace_timeline_client_js(),
                         _TR05_EXPORT_LEGACY_NO_PAGINATION_AND_413_SCENARIO),
            "ok")


@unittest.skipUnless(_NODE, "node runtime is required")
class TraceCostUiPhase2NodeTests(unittest.TestCase):
    """Phase 2 Trace UI regressions: identity, four-state cost, duration, DAG, viewer."""

    def test_p2_strict_analytics_project_identity_and_dual_project_switch(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(), _P2_PROJECT_IDENTITY_SCENARIO), "ok")

    def test_p2_format_cost_estimate_four_states_and_credit_multiplier(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(), _P2_COST_AND_CREDIT_SCENARIO), "ok")

    def test_p2_format_four_state_cost_summary_production_keys(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(), _P2_FOUR_STATE_SUMMARY_SCENARIO), "ok")

    def test_p2_merge_payload_merges_cross_page_flows_for_connected_edge(self) -> None:
        self.assertEqual(
            _run_t3_node(get_trace_timeline_client_js(),
                         _P2_CROSS_PAGE_FLOW_MERGE_SCENARIO),
            "ok")

    def test_p2_four_branch_task_duration_labels_and_owner_vs_viewer(self) -> None:
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(), _P2_DURATION_LABELS_SCENARIO, legacy=False), "ok")

    def test_p2_dag_232x76_tracks_7col_inspector_dual_stats_and_viewer_downgrade(self) -> None:
        css = get_editorial_shell_css()
        self.assertIn("grid-template-columns: 148px minmax(0, 1fr);", css)
        self.assertIn("-webkit-line-clamp: 2;", css)
        self.assertEqual(_run_t3_node(get_trace_timeline_client_js(), _P2_DAG_TABLE_STATS_VIEWER_SCENARIO, legacy=False), "ok")

    def test_p2_concurrent_owner_stats_cleared_by_late_viewer_detail_and_blocks_late_stats(self) -> None:
        self.assertEqual(
            _run_t3_node(get_trace_timeline_client_js(), _P2_CONCURRENT_OWNER_STATS_VIEWER_WIPE_SCENARIO, legacy=False),
            "ok",
        )

    def test_p2_zero_credit_units_preserves_denominator_without_free_label(self) -> None:
        self.assertEqual(
            _run_t3_node(get_trace_timeline_client_js(), _P2_ZERO_CREDIT_DENOMINATOR_SCENARIO, legacy=False),
            "ok",
        )


if __name__ == "__main__":
    unittest.main()
