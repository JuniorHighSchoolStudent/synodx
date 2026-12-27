"""R13 纯真实 render_dashboard_html() 装配页（无注入伪表、跨重载故障注入、真实去重账本与真实配置重放）对抗回归。"""
import json, pathlib, re, subprocess, tempfile, unittest
from synodx.dashboard_ui_assets import render_dashboard_html
from synodx.layered_config_manager import apply_config_patch, preview_config_patch
from synodx.mobile_task_turn_approval import compute_request_payload_digest, create_idempotent_turn, deterministic_session_id, deterministic_turn_id

_HARNESS = r"""
const vm = require("node:vm"), assert = require("node:assert/strict"), wait = () => new Promise(r => setImmediate(r));
const VOID = new Set(["meta","link","input","br","hr","img"]), store = new Map(), calls = [], streams = [], timers = [], timeouts = [];
let timerId = 0, quotaBlockKey = "", removeBlockKey = "", storageBroken = false, readBroken = false, handle = () => null, document, window, $, switchTo, extraWin = {};
const toKebab = s => s.replace(/[A-Z]/g, c => "-" + c.toLowerCase()), REV_A = "a".repeat(40), REV_B = "b".repeat(40);
const sr = (default_route="direct_turn", default_preferred_pool=null, max_concurrent_projects=2) => ({default_route, default_preferred_pool, allow_auto_failover:true, max_concurrent_projects});
const response = (data, status=200) => ({ok:status>=200&&status<300, status, json:async()=>data});
const projects = ["A","B"].map(project_id => ({project_id, revision_status:"ok", live_revision:project_id==="A"?REV_A:REV_B}));
function makeEl(tag, ownerDoc) {
  const attrs = Object.create(null), classes = new Set(), cap = {}, bub = {}; let raw = "", txt = "", val = undefined;
  const ds = new Proxy(Object.create(null), {
    get: (t, k) => typeof k === "string" ? attrs["data-" + toKebab(k)] : t[k], set: (_t, k, v) => (attrs["data-" + toKebab(String(k))] = String(v), true),
    deleteProperty: (_t, k) => (delete attrs["data-" + toKebab(String(k))], true), has: (_t, k) => ("data-" + toKebab(String(k))) in attrs
  });
  const el = {
    tag: String(tag || "div").toLowerCase(), id: "", get className() { return [...classes].join(" "); }, set className(v) { classes.clear(); String(v || "").split(/\s+/).filter(Boolean).forEach(c => classes.add(c)); }, hidden: false, disabled: false, checked: false, readOnly: false, inert: false,
    type: "", style: {}, dataset: ds, children: [], options: [], rows: [], parentNode: null, ownerDocument: ownerDoc,
    get textContent() { return this.children.length ? this.children.map(c => c.textContent).join("") : txt; },
    set textContent(v) { txt = String(v ?? ""); this.children = []; this.options = []; this.rows = []; if (this.tag === "option" && val === undefined) val = txt; },
    get value() { return val !== undefined ? val : (this.tag === "select" ? (this.options[0]?.value ?? "") : ""); },
    set value(v) { val = String(v ?? ""); if (this.tag === "option") attrs.value = val; },
    _serialize() {
      const attrsHtml = Object.keys(attrs).map(k => " " + k + '="' + String(attrs[k]).replace(/&/g, "&amp;").replace(/"/g, "&quot;") + '"').join("");
      if (VOID.has(this.tag)) return "<" + this.tag + attrsHtml + ">";
      const inner = this.children.length
        ? this.children.map(c => c._serialize()).join("")
        : String(txt ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
      return "<" + this.tag + attrsHtml + ">" + inner + "</" + this.tag + ">";
    },
    get innerHTML() { return this.children.length ? this.children.map(c => c._serialize()).join("") : raw; },
    set innerHTML(v) { raw = String(v ?? ""); txt = ""; this.children.forEach(c => c.parentNode = null); this.children = []; this.options = []; this.rows = []; parseInto(raw, this, s => { txt += s; }); },
    get firstElementChild() { return this.children[0] || null; }, get lastElementChild() { return this.children.at(-1) || null; },
    get nextElementSibling() { const p = this.parentNode, i = p ? p.children.indexOf(this) : -1; return i >= 0 ? (p.children[i + 1] || null) : null; },
    classList: { contains: c => classes.has(c), add: (...cs) => cs.forEach(c => c && classes.add(c)), remove: (...cs) => cs.forEach(c => classes.delete(c)), toggle(c, f) { const on = f === undefined ? !classes.has(c) : !!f; on ? classes.add(c) : classes.delete(c); return on; } },
    setAttribute(k, v) {
      const s = String(v ?? ""); attrs[k] = s;
      if (k === "id") this.id = s; else if (k === "class") { this.className = s; classes.clear(); s.split(/\s+/).filter(Boolean).forEach(c => classes.add(c)); }
      else if (k === "value") val = s; else if (k === "checked") this.checked = true; else if (k === "disabled") this.disabled = true; else if (k === "hidden") this.hidden = true; else if (k === "type") this.type = s; else if (k === "content") this.content = s;
    },
    getAttribute(k) { return Object.hasOwn(attrs, k) ? attrs[k] : (k === "id" && this.id ? this.id : null); },
    hasAttribute(k) { return Object.hasOwn(attrs, k) || (k === "disabled" && this.disabled) || (k === "hidden" && this.hidden); },
    removeAttribute(k) { delete attrs[k]; if (k === "hidden") this.hidden = false; if (k === "disabled") this.disabled = false; },
    appendChild(c) { if (!c) return c; if (c.parentNode) c.remove(); c.parentNode = this; this.children.push(c); if (this.tag === "select" && c.tag === "option") { this.options.push(c); if (c.selected || val === undefined) val = c.value; } if (c.tag === "tr") this.rows.push(c); return c; },
    insertBefore(n, ref) { if (!ref) return this.appendChild(n); if (n.parentNode) n.remove(); const i = this.children.indexOf(ref); n.parentNode = this; i < 0 ? this.children.push(n) : this.children.splice(i, 0, n); return n; },
    remove() { const p = this.parentNode; if (!p) return; p.children = p.children.filter(x => x !== this); p.options = p.options.filter(x => x !== this); p.rows = p.rows.filter(x => x !== this); this.parentNode = null; },
    replaceChildren(...items) { this.children.forEach(c => c.parentNode = null); this.children = []; this.options = []; this.rows = []; if (this.tag === "select") val = ""; items.forEach(i => this.appendChild(i)); },
    matches: sel => matchAny(el, sel), closest(sel) { for (let cur = this; cur && cur.matches; cur = cur.parentNode) if (cur.matches(sel)) return cur; return null; },
    querySelectorAll(sel) { const out = [], walk = n => { for (const c of n.children || []) { if (matchAny(c, sel)) out.push(c); walk(c); } }; walk(this); return out; },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }, focus() {}, scrollIntoView() {},
    addEventListener(t, fn, useCap=false) { ((useCap ? cap : bub)[t] ??= []).push(fn); }, _ls(t, useCap) { return ((useCap ? cap : bub)[t] || []).slice(); },
    dispatchEvent(ev) {
      ev.target ??= this; let stop = false, imm = false; ev.stopPropagation = () => { stop = true; }; ev.stopImmediatePropagation = () => { stop = imm = true; }; ev.preventDefault ??= () => { ev.defaultPrevented = true; };
      const path = []; for (let p = this.parentNode; p; p = p.parentNode) path.push(p);
      for (const n of path.slice().reverse()) { if (stop) break; for (const fn of n._ls(ev.type, true)) { fn.call(n, ev); if (imm) break; } }
      if (!stop) for (const fn of this._ls(ev.type, true).concat(this._ls(ev.type, false))) { fn.call(this, ev); if (imm) break; }
      if (ev.bubbles !== false) for (const n of path) { if (stop) break; for (const fn of n._ls(ev.type, false)) { fn.call(n, ev); if (imm) break; } }
      if (!stop && typeof this["on" + ev.type] === "function") this["on" + ev.type](ev);
      return !ev.defaultPrevented;
    },
    click() { if (!this.disabled) this.emit("click"); }, emit(type, extra={}) { return this.dispatchEvent(Object.assign({type, bubbles:true, target:this}, extra)); }
  };
  return el;
}
function matchSimple(el, sel) {
  let rest = (sel || "").trim(); if (!el?.tag || !rest) return false;
  const notM = rest.match(/:not\(([^)]+)\)/); if (notM) { if (matchSimple(el, notM[1])) return false; rest = rest.replace(notM[0], ""); }
  const tm = /^[a-zA-Z0-9-]+/.exec(rest); if (tm) { if (el.tag !== tm[0].toLowerCase()) return false; rest = rest.slice(tm[0].length); }
  const im = /^#([\w-]+)/.exec(rest); if (im) { if (el.id !== im[1]) return false; rest = rest.slice(im[0].length); }
  let cm; while ((cm = /^\.([\w-]+)/.exec(rest))) { if (!el.classList.contains(cm[1])) return false; rest = rest.slice(cm[0].length); }
  let am; while ((am = /^\[([\w:-]+)(?:=(\^|\*)?"?([^"\]]*)"?)?\]/.exec(rest))) {
    if (!el.hasAttribute(am[1])) return false;
    if (am[3] !== undefined) { const v = String(el.getAttribute(am[1]) ?? ""); if (am[2] === "^" ? !v.startsWith(am[3]) : am[2] === "*" ? !v.includes(am[3]) : v !== am[3]) return false; }
    rest = rest.slice(am[0].length);
  }
  return rest === "";
}
function matchChain(el, chain) {
  const parts = chain.trim().split(/\s+/); if (!matchSimple(el, parts.at(-1))) return false;
  let idx = parts.length - 2; for (let cur = el.parentNode; idx >= 0 && cur?.tag; cur = cur.parentNode) if (matchSimple(cur, parts[idx])) idx--;
  return idx < 0;
}
const matchAny = (el, sel) => String(sel).split(",").some(s => s.trim() && matchChain(el, s));
function parseInto(html, root, onRootText=null) {
  const stack = [root], re = /<!--[\s\S]*?-->|<\/([a-zA-Z0-9-]+)\s*>|<([a-zA-Z0-9-]+)([^>]*)>|([^<]+)/g; let m;
  while ((m = re.exec(html))) {
    if (m[0].startsWith("<!--")) continue;
    if (m[1]) {
      const closed = stack.length > 1 ? stack.pop() : null;
      if (closed?.tag === "option") { if (!closed.hasAttribute("value")) closed.value = closed.textContent; if (closed.parentNode?.tag === "select" && (closed.selected || !closed.parentNode.value)) closed.parentNode.value = closed.value; }
    } else if (m[2]) {
      const el = makeEl(m[2], root.ownerDocument || root), attrRe = /([\w:-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g; let a;
      while ((a = attrRe.exec(m[3] || ""))) { const k = a[1], v = a[2] ?? a[3] ?? a[4] ?? ""; if (k === "selected") el.selected = true; else el.setAttribute(k, v); }
      stack.at(-1).appendChild(el); if (!VOID.has(el.tag) && !/\/\s*$/.test(m[3] || "")) stack.push(el);
    } else if (m[4]) { if (stack.at(-1) !== root && !stack.at(-1).children.length) stack.at(-1).textContent += m[4]; else if (stack.at(-1) === root && onRootText) onRootText(m[4]); }
  }
}
function buildDom(markup) {
  document = makeEl("#document", null); document.readyState = "loading"; document.hidden = false;
  document.documentElement = makeEl("html", document); document.head = makeEl("head", document); document.body = makeEl("body", document);
  document.appendChild(document.documentElement); document.documentElement.appendChild(document.head); document.documentElement.appendChild(document.body);
  const headM = markup.match(/<head[^>]*>([\s\S]*?)<\/head>/i), bodyM = markup.match(/<body[^>]*>([\s\S]*?)<\/body>/i);
  if (headM) parseInto(headM[1], document.head); if (bodyM) parseInto(bodyM[1], document.body);
  document.createElement = t => makeEl(t, document); document.createElementNS = (_ns, t) => makeEl(t, document); $ = document.getElementById = id => document.querySelector("#" + id);
  const storage = { getItem(k) { if (storageBroken || readBroken) throw new Error("SecurityError"); return store.get(k) ?? null; }, setItem(k, v) { if (storageBroken || (quotaBlockKey && k === quotaBlockKey)) throw new Error("QuotaExceededError"); store.set(k, String(v)); }, removeItem(k) { if (storageBroken) throw new Error("SecurityError"); if (removeBlockKey && k === removeBlockKey) throw new Error("QuotaExceededError"); store.delete(k); } };
  class CustomEvent { constructor(type, opts) { this.type = type; this.detail = opts?.detail; this.bubbles = !!opts?.bubbles; } }
  function EventSource(url) { const s = makeEl("es", document); s.url = url; s.close = () => { s.closed = true; }; streams.push(s); return s; }
  function Option(t, v) { const o = makeEl("option", document); o.textContent = t; o.setAttribute("value", v ?? t); return o; }
  window = Object.assign(makeEl("window", document), {
    document, CustomEvent, EventSource, Option, URLSearchParams, AbortController, TextDecoder, Event: class { constructor(type, opts) { this.type = type; this.bubbles = !!opts?.bubbles; } },
    history: {replaced: "", replaceState(_s, _t, u) { this.replaced = u; }}, navigator: {}, localStorage: storage, sessionStorage: storage, crypto: {randomUUID: () => "k-" + (++timerId)},
    matchMedia: () => ({matches: true, addEventListener() {}}), location: {search: "", pathname: "/", hash: ""}, innerWidth: 1200,
    setTimeout(fn, ms) { const it = {id: ++timerId, fn, ms, active: true}; timeouts.push(it); return it.id; }, clearTimeout(id) { const it = timeouts.find(t => t.id === id); if (it) it.active = false; },
    setInterval(fn, ms) { const it = {id: ++timerId, fn, ms, active: true}; timers.push(it); return it.id; }, clearInterval(id) { const it = timers.find(t => t.id === id); if (it) it.active = false; },
    fetch: async (url, init={}) => {
      const body = init.body ? JSON.parse(init.body) : undefined, id = new URL(url, "http://test").searchParams.get("project");
      calls.push({url, method: init.method || "GET", body, id, signal: init.signal}); const custom = handle(url, id, body, init); if (custom) return custom;
      const pid = id || $("project-switcher")?.value || "A";
      if (url.includes("/scheduler/routing")) return response({ok:true, actor_id:"owner", actor_verifiable:true, projects, project_id:pid, project_sha256:(pid==="A"?"1":"2").repeat(64), scheduler_routing:sr("direct_turn"), executor_inspection:{available_pools:["pool-"+pid], executors:[]}});
      if (url.includes("/control-center/summary")) return response({project_id:pid, project_sha256:(pid==="A"?"1":"2").repeat(64), global_sha256:"3".repeat(64), discovery:{models:[], pools:[], probes:{}}, effective_config:{include_models:["old-inc"], exclude_models:["exclude-old"], pool_gates:{P:true,Q:true}, pool_usage_weights:{P:1,Q:1}}});
      if (url.includes("/config/preview")) return response({base_sha256:(pid==="A"?"1":"2").repeat(64), target_scope:"project", next_effective:{project_id:pid}, changed_fields:[]});
      if (url.includes("/config/apply")) return response({applied:true, target_scope:"project", previous_sha256:(pid==="A"?"1":"2").repeat(64), applied_sha256:"4".repeat(64), effective_config:{effective:{project_id:pid}}});
      if (url.includes("/scheduler/dispatch")) return response({ok:true, turn:{turn_id:"t-1", status:"queued", project_id:body?.project_id, idempotency_key:body?.idempotency_key}});
      if (url.includes("/scheduler/approve")) return response({ok:true, turn:{turn_id:body.turn_id, project_id:body.project_id, approval_digest:body.approval_digest, approval_action:body.action, status:body.action==="deny"?"cancelled":"queued"}});
      if (url.includes("/turns")) return response({ok:true, actor_id:"owner", actor_verifiable:true, turns:[], pending_approvals:[]});
      if (url.includes("/inbox")) return response({ok:true, inbox_revision:1, help_requests:[], git_diff:{files:[]}});
      if (url.includes("/events")) return {ok:true, body:{getReader:()=>({read:()=>new Promise(()=>{})})}};
      if (url.includes("/snapshot")) return response({project_id:pid, projects:["A","B"], config_view:{project_sha256:(pid==="A"?"1":"2").repeat(64), effective_digest:(pid==="A"?"1":"2").repeat(64), effective:{mode:"observe", watchdog_idle_timeout_sec:220, watchdog_wall_timeout_sec:900}}, swimlane_topology:{lanes:[], nodes:[], edges:[]}, pools:[], simple_mode_view:{safety_alerts:[]}});
      return response({ok:true, project_id:pid});
    }
  }, extraWin);
  window.window = window; const sw = $("project-switcher"); if (sw) { sw.replaceChildren(new Option("A", "A"), new Option("B", "B")); sw.value = "A"; }
  switchTo = pid => { const s = $("project-switcher"); s.value = pid; s.emit("change"); };
}
function bootFullPage() { buildDom(PAGE_HTML); vm.runInNewContext(PAGE_SCRIPT, window); document.readyState = "interactive"; document.dispatchEvent(new window.Event("DOMContentLoaded")); document.readyState = "complete"; }
""".strip("\n")

def _run_full(scenario: str) -> str:
    full_html = render_dashboard_html("tok", "A")
    script = re.search(r"<script>(.*)</script>", full_html, re.S)[1]
    markup = re.sub(r"<script>[\s\S]*?</script>", "", re.sub(r"<style>[\s\S]*?</style>", "", full_html))
    res = subprocess.run(["node", "-"], input=f"const PAGE_HTML={json.dumps(markup)}, PAGE_SCRIPT={json.dumps(script)};\n{_HARNESS}\n(async()=>{{{scenario}}})().catch(e=>{{console.error(e);process.exitCode=1;}});", text=True, encoding="utf-8", capture_output=True, timeout=25)
    if res.returncode:
        raise AssertionError(res.stderr or res.stdout)
    return res.stdout.strip()

def _replay_dispatch_ledger(posts, default_route="direct_turn"):
    ledger = {}
    for p in posts:
        sid = deterministic_session_id("owner", p["project_id"], None)
        pool = ("pinned:" + p["requested_pool"]) if p["requested_pool"] not in ("__follow_default__", "auto") else p["requested_pool"]
        dg = compute_request_payload_digest(project_id=p["project_id"], actor_id="owner", session_id=sid, route=p["route"] or default_route, mode=p["mode"], prompt=p["prompt"], requested_pool=pool, expected_revision=p["expected_revision"])
        tid = deterministic_turn_id(p["project_id"], "owner", p["idempotency_key"])
        create_idempotent_turn(".", turn_id=tid, payload_digest=dg, expected_revision=p["expected_revision"], live_revision=p["expected_revision"], read_turn=lambda t, strict_corrupt=False: ledger.get(t), write_turn=lambda t=tid, d=dg: ledger.setdefault(t, {"turn_id": t, "request_payload_digest": d}))
    return ledger

class FrontendFullPageAdversarialTests(unittest.TestCase):
    def test_r4_m05_and_r12_m03_partial_persist_corrupt_v2_and_v1_migration(self):
        out = json.loads(_run_full("""
        let poolsA = ["pool-A"], txMode = "504";
        handle = (url, id) => url.includes("/scheduler/routing") && (id || "A") === "A" ? response({ok:true, actor_id:"owner", actor_verifiable:true, projects, project_id:"A", scheduler_routing:sr("direct_turn"), executor_inspection:{available_pools:poolsA}}) : url.includes("/scheduler/dispatch") ? (txMode === "504" ? response({error:"gw"}, 504) : txMode === "409" ? response({error:"pool_disabled_by_gate"}, 409) : null) : null;
        quotaBlockKey = "coop_pending_tx_v2"; bootFullPage(); await wait(); await wait();
        $("voice-turn-mode").value = "work"; $("voice-turn-mode").emit("change"); $("voice-blurt-input").value = "do A"; $("voice-blurt-input").emit("input");
        $("btn-voice-submit-help").click(); await wait(); assert.equal(calls.filter(c => c.url.includes("/scheduler/dispatch")).length, 0);
        quotaBlockKey = "coop_project_drafts_v2";
        $("mob-route-route").value = "approval_gated"; $("mob-route-route").emit("change"); $("mob-route-route").value = "direct_turn"; $("mob-route-route").emit("change");
        assert.match($("mob-route-status").textContent, /草稿未能保存/); $("btn-voice-submit-help").click(); await wait();
        quotaBlockKey = ""; bootFullPage(); await wait(); await wait(); $("btn-voice-submit-help").click(); await wait();
        readBroken = true; bootFullPage(); await wait(); await wait(); $("voice-blurt-input").value = "do A"; $("voice-blurt-input").emit("input"); $("btn-voice-submit-help").click(); await wait();
        assert.equal(calls.filter(c => c.url.includes("/scheduler/dispatch")).length, 2);
        readBroken = false; store.set("coop_pending_tx_v1", "{{{corrupt"); bootFullPage(); await wait(); await wait(); txMode = "409"; $("btn-voice-submit-help").click(); await wait();
        const savedV2 = store.get("coop_pending_tx_v2");
        for (const mutate of [m => { delete Object.values(m)[0].bodySig; }, m => { Object.values(m)[0].bodySig = "bad"; }, m => { delete Object.values(m)[0].key; }]) {
          const copy = JSON.parse(savedV2); mutate(copy); store.set("coop_pending_tx_v2", JSON.stringify(copy));
          const before = calls.filter(c => c.url.includes("/scheduler/dispatch")).length;
          bootFullPage(); await wait(); await wait(); $("btn-voice-submit-help").click(); await wait(); assert.equal(calls.filter(c => c.url.includes("/scheduler/dispatch")).length, before);
        }
        store.set("coop_pending_tx_v2", savedV2); bootFullPage(); await wait(); await wait();
        txMode = "ok"; $("btn-voice-submit-help").click(); await wait();
        const partialPosts = calls.filter(c => c.url.includes("/scheduler/dispatch")).map(c => c.body);
        calls.length = 0; store.clear();
        store.set("coop_pending_tx_v1", JSON.stringify({A: {key:"v1key", bodySig:JSON.stringify(["A","","ask","__follow_default__","v1 task"]), rev:REV_A, prompt:"v1 task"}}));
        bootFullPage(); await wait(); await wait(); assert.equal($("voice-blurt-input").value, ""); assert.equal(calls.filter(c=>c.url.includes("/scheduler/dispatch")).length,0);
        $("btn-voice-submit-help").click(); await wait(); assert.equal(store.has("coop_pending_tx_v1"), false); assert.equal(calls.filter(c=>c.url.includes("/scheduler/dispatch")).length,0); assert.match($("mob-route-status").textContent,/⛔.*缺少原操作者身份/); assert.equal($("voice-blurt-input").value, "");
        document.querySelector(".mob-clear-unattributed-tx").click(); await wait();
        assert.equal($("voice-blurt-input").value, ""); assert.equal(calls.filter(c=>c.url.includes("/scheduler/dispatch")).length,0);
        $("voice-blurt-input").value = "v1 task"; $("voice-blurt-input").emit("input");
        $("btn-voice-submit-help").click(); await wait(); const v1Posts = calls.filter(c=>c.url.includes("/scheduler/dispatch")).map(c=>[c.body.idempotency_key,c.body.route]); assert.equal(v1Posts.length,1); assert.equal(v1Posts[0][1],"direct_turn"); assert.notEqual(v1Posts[0][0],"v1key");
        bootFullPage(); await wait(); await wait(); $("voice-blurt-input").value = "v1 task"; $("voice-blurt-input").emit("input"); $("btn-voice-submit-help").click(); await wait();
        console.log(JSON.stringify({partialPosts, v1Keys: calls.filter(c => c.url.includes("/scheduler/dispatch")).map(c => c.body.idempotency_key)}));
        """))
        self.assertEqual(len(_replay_dispatch_ledger(out["partialPosts"])), 1)
        self.assertEqual((out["v1Keys"][0] != "v1key", out["v1Keys"][0] != out["v1Keys"][1]), (True, True))

    def test_r4_m11_and_r12_m01_apply_lock_and_strict_business_failures(self):
        _run_full("""
        let snapMode = "badTypes", sumMode = "empty", prevMode = "err200", appMode = "notApplied", relRtApply, relPolApply;
        const mkSnap = (m, idle, wall, sha) => ({project_id:"A", projects:["A","B"], config_view:{project_sha256:sha, effective_digest:sha, effective:{mode:m, watchdog_idle_timeout_sec:idle, watchdog_wall_timeout_sec:wall}}, swimlane_topology:{lanes:[], nodes:[], edges:[]}, pools:[], simple_mode_view:{safety_alerts:[]}});
        handle = (url) => {
          if (url.includes("/snapshot")) return snapMode === "badTypes" ? response(mkSnap("observe", true, [30], "6".repeat(64))) : response(mkSnap("observe", 220, 900, "7".repeat(64)));
          if (url.includes("/control-center/summary")) return sumMode === "empty" ? response({}) : null;
          if (url.includes("/config/preview")) return prevMode === "err200" ? response({ok:false, error:"bad_patch"}) : response({base_sha256:"7".repeat(64), target_scope:"project", next_effective:{project_id:"A"}, changed_fields:[]});
          if (url.includes("/config/apply")) return appMode === "notApplied" ? response({applied:false}) : appMode === "hangRt" ? new Promise(r => { relRtApply = () => r(response({applied:true, target_scope:"project", previous_sha256:"7".repeat(64), applied_sha256:"8".repeat(64), effective_config:{effective:{project_id:"A"}}})); }) : appMode === "hangPol" ? new Promise(r => { relPolApply = () => r(response({applied:true, target_scope:"project", previous_sha256:"7".repeat(64), applied_sha256:"9".repeat(64), effective_config:{effective:{project_id:"A"}}})); }) : null;
        };
        bootFullPage(); await wait(); await wait();
        assert.deepEqual([$("preview").disabled, $("wall").disabled, $("btn-model-policy-save").disabled, /已同步/.test($("connection").textContent)], [true, true, true, false]);
        snapMode = "ok"; sumMode = "ok"; streams[0].dispatchEvent({type:"caught_up"}); window.dispatchEvent(new window.CustomEvent("coop:remote-config-updated", {detail:{project_id:"A"}})); await wait(); await wait();
        assert.deepEqual([$("preview").disabled, $("btn-model-policy-save").disabled], [false, false]);
        $("idle").value = "151"; $("idle").emit("input"); $("preview").click(); await wait(); assert.equal($("apply").disabled, true);
        prevMode = "ok"; $("preview").click(); await wait(); assert.equal($("apply").disabled, false);
        $("apply").click(); await wait(); assert.notEqual($("impact").textContent, "已应用"); assert.equal($("idle").value, "151");
        $("cfg-include-models").value = "draft-m"; $("cfg-include-models").emit("input"); $("btn-model-policy-save").click(); await wait(); await wait();
        assert.doesNotMatch($("cc-model-policy-output").textContent, /已保存并生效/); assert.equal($("cfg-include-models").value, "draft-m");
        appMode = "hangRt"; $("preview").click(); await wait(); $("apply").click(); await wait();
        streams[0].dispatchEvent({type:"caught_up"}); await wait(); await wait(); assert.deepEqual([$("preview").disabled, $("wall").disabled], [true, true]);
        $("preview").click(); $("apply").click(); await wait();
        assert.equal(calls.filter(c => c.url.includes("/config/apply") && c.body.patch.watchdog_idle_timeout_sec === 151).length, 2);
        relRtApply(); await wait(); await wait(); assert.equal($("preview").disabled, false);
        appMode = "hangPol"; $("btn-model-policy-save").click(); await wait();
        window.dispatchEvent(new window.CustomEvent("coop:remote-config-updated", {detail:{project_id:"A"}})); await wait(); await wait();
        assert.deepEqual([$("btn-model-policy-save").disabled, $("cfg-include-models").disabled], [true, true]);
        relPolApply(); await wait(); await wait(); assert.match($("cc-model-policy-output").textContent, /已保存并生效/);
        """)

    def test_r8_m19_and_r11_m01_empty_diff_conflict_and_transient_model_draft(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, g_path, p_path = pathlib.Path(tmp) / "A", pathlib.Path(tmp) / "g.json", pathlib.Path(tmp) / "p.json"
            remote_seed = {"mode": "observe", "watchdog_idle_timeout_sec": 100, "watchdog_wall_timeout_sec": 950, "include_models": ["old-inc"], "exclude_models": ["exclude-new"], "pool_gates": {"P": False, "Q": True}, "pool_usage_weights": {"P": 7, "Q": 1}, "scheduler_routing": {"default_route": "approval_gated", "default_preferred_pool": "pool-B", "allow_auto_failover": True, "max_concurrent_projects": 2}, "model_tier_overrides": {"m": "tier_e1"}, "model_credit_multipliers": {"m": 1}}
            apply_config_patch(root, remote_seed, require_cas=False, global_config_path=g_path, project_config_path=p_path)
            cfl_prev = preview_config_patch(root, {"pool_usage_weights": {"P": 3}}, global_config_path=g_path, project_config_path=p_path)
            patches = json.loads(_run_full(f"""
            const cflPrev = {json.dumps(cfl_prev)}; let hideM = false, cflMode = true;
            const models = () => hideM ? [{{pool:"Q", model_id:"q", capability_tier:"tier_e2"}}] : [{{pool:"P", model_id:"m", capability_tier:"tier_e1"}}, {{pool:"Q", model_id:"m", capability_tier:"tier_e1"}}, {{pool:"Q", model_id:"q", capability_tier:"tier_e2"}}];
            handle = (url, _id, body) => url.includes("/snapshot") ? response({{project_id:"A", projects:["A","B"], config_view:{{project_sha256:"a".repeat(64), effective_digest:"a".repeat(64), effective:{{mode:"active", watchdog_idle_timeout_sec:100, watchdog_wall_timeout_sec:600}}}}, swimlane_topology:{{lanes:[], nodes:[], edges:[]}}, pools:[], simple_mode_view:{{safety_alerts:[]}}}}) : url.includes("/scheduler/routing") ? response({{ok:true, actor_id:"owner", actor_verifiable:true, projects, project_id:"A", project_sha256:"a".repeat(64), scheduler_routing:sr("direct_turn", "pool-A", 2), executor_inspection:{{available_pools:["pool-A","pool-B"], executors:[]}}}}) : url.includes("/control-center/summary") ? response({{project_id:"A", project_sha256:"a".repeat(64), global_sha256:"b".repeat(64), discovery:{{models:models(), pools:[{{pool:"P", enabled:true}}, {{pool:"Q", enabled:true}}]}}, effective_config:{{include_models:["old-inc"], exclude_models:["exclude-old"], pool_gates:{{P:true, Q:true}}, pool_usage_weights:{{P:cflMode?1:7, Q:1}}, model_tier_overrides:{{m:"tier_e1"}}, model_credit_multipliers:{{m:1}}}}}}) : (url.includes("/config/preview") && cflMode && body?.patch?.pool_usage_weights?.P === 3) ? response(cflPrev) : url.includes("/config/preview") ? response({{base_sha256:"c".repeat(64), target_scope:"project", next_effective:{{project_id:"A"}}, changed_fields:[]}}) : null;
            bootFullPage(); await wait(); await wait();
            $("cfg-include-models").value = "tmp"; $("cfg-include-models").emit("input"); $("cfg-include-models").value = "old-inc"; $("cfg-include-models").emit("input");
            $("swimlanes-json").value = "[ ]"; $("swimlanes-json").emit("input"); $("btn-model-policy-save").click(); $("preview").click(); await wait(); await wait();
            assert.equal(calls.filter(c => c.url.includes("/config/preview") || c.url.includes("/config/apply")).length, 0);
            const pWeight = () => document.querySelectorAll('#cc-pool-model-matrix input[data-pool-weight]').find(n => n.getAttribute("data-pool")==="P");
            pWeight().value = "3"; pWeight().emit("input"); $("btn-model-policy-save").click(); await wait(); await wait();
            assert.equal(calls.filter(c => c.url.includes("/config/apply")).length, 0); assert.match($("cc-model-policy-output").textContent, /pool_usage_weights\\.P/);
            cflMode = false; pWeight().value = "7"; pWeight().emit("input");
            const mTierP = () => document.querySelectorAll('select[data-tier-override="1"]').find(n => n.getAttribute("data-pool")==="P" && n.getAttribute("data-model")==="m"), mCredP = () => document.querySelectorAll('#cc-pool-model-matrix input[data-credit-model="1"]').find(n => n.getAttribute("data-model")==="m"), pAdd = () => document.querySelectorAll('#cc-pool-model-matrix input[data-pool-add="1"]').find(n => n.getAttribute("data-pool")==="P");
            mTierP().value = "tier_s1"; mTierP().emit("change"); mCredP().value = "4"; mCredP().emit("input"); pAdd().value = "manual-m"; pAdd().emit("input");
            for (const h of [true, false]) {{ hideM = h; window.dispatchEvent(new window.CustomEvent("coop:remote-config-updated", {{detail:{{project_id:"A"}}}})); await wait(); await wait(); }}
            assert.deepEqual([mTierP().value, mCredP().value, pAdd().value], ["tier_s1", "4", "manual-m"]);
            $("idle").value = "151"; $("idle").emit("input"); $("sched-max-projects").value = "5"; $("sched-max-projects").emit("input"); $("cfg-include-models").value = "a, b"; $("cfg-include-models").emit("input");
            $("preview").click(); await wait(); $("apply").click(); await wait(); $("sched-routing-preview").click(); await wait(); $("sched-routing-apply").click(); await wait(); $("btn-model-policy-save").click(); await wait(); await wait();
            console.log(JSON.stringify(calls.filter(c => c.url.includes("/config/apply")).map(c => c.body.patch)));
            """))
            for p in patches:
                prev = preview_config_patch(root, p, global_config_path=g_path, project_config_path=p_path)
                apply_config_patch(root, p, expected_sha256=prev["base_sha256"], global_config_path=g_path, project_config_path=p_path)
            eff = preview_config_patch(root, {"watchdog_idle_timeout_sec": 151}, global_config_path=g_path, project_config_path=p_path)["next_effective"]
            self.assertEqual((eff["mode"], eff["watchdog_idle_timeout_sec"], eff["watchdog_wall_timeout_sec"], eff["pool_gates"]["P"]["enabled"]), ("observe", 151.0, 950.0, False))
            self.assertEqual((eff["include_models"], eff["exclude_models"], eff["pool_usage_weights"], eff["model_tier_overrides"]["m"], eff["model_credit_multipliers"]["m"]), (["a", "b"], ["exclude-new"], {"P": 7.0, "Q": 1.0}, "tier_s1", 4.0))

    def test_r10_m01_sync_period_programmatic_edits_never_deadlock_or_drop(self):
        _run_full("""
        let relSr, relSum;
        handle = url => url.includes("/scheduler/routing") && relSr === "hold" ? new Promise(r => { relSr = () => r(response({ok:true, actor_id:"owner", actor_verifiable:true, projects, project_id:"A", project_sha256:"d".repeat(64), scheduler_routing:sr("approval_gated", "pool-B", 2), executor_inspection:{available_pools:["pool-A","pool-B"], executors:[]}})); }) : url.includes("/control-center/summary") && relSum === "hold" ? new Promise(r => { relSum = () => r(response({project_id:"A", project_sha256:"d".repeat(64), global_sha256:"e".repeat(64), discovery:{models:[], pools:[]}, effective_config:{include_models:["remote"], exclude_models:["rem-exc"]}})); }) : null;
        bootFullPage(); await wait(); await wait();
        $("sched-max-projects").value = "5"; $("sched-max-projects").emit("input");
        relSr = "hold"; relSum = "hold"; window.dispatchEvent(new window.CustomEvent("coop:remote-config-updated", {detail:{project_id:"A"}}));
        assert.deepEqual([$("sched-max-projects").disabled, $("cfg-include-models").disabled], [true, true]);
        $("sched-max-projects").value = "6"; $("sched-max-projects").emit("input"); $("cfg-include-models").value = "local"; $("cfg-include-models").emit("input");
        relSr(); relSum(); await wait(); await wait();
        assert.deepEqual([$("sched-routing-preview").disabled, $("sched-max-projects").disabled, $("sched-max-projects").value, $("sched-default-route").value], [false, false, "6", "approval_gated"]);
        assert.deepEqual([$("btn-model-policy-preview").disabled, $("cfg-include-models").value, $("cfg-exclude-models").value], [false, "local", "rem-exc"]);
        assert.match($("cc-model-policy-output").textContent, /include_models/);
        """)

    def test_r8_m18_r7_m15_r12_m02_r7_m13_mobile_adversarial_contracts(self):
        _run_full("""
        const recs = [], mediaQueue = [], tracks = [], mRecs = []; let failStart = false;
        extraWin = {
          isSecureContext: true, navigator: {mediaDevices: {getUserMedia: () => new Promise(r => mediaQueue.push(() => { const tr = {stopped:false, stop(){this.stopped=true;}}; tracks.push(tr); r({getTracks:()=>[tr]}); }))}},
          SpeechRecognition: function() { this.start = () => {}; this.stop = () => {}; recs.push(this); },
          MediaRecorder: function(s) { this.stream = s; this.state = "inactive"; this.start = () => { if (failStart) throw new Error("start_boom"); this.state = "recording"; }; this.stop = () => { this.state = "inactive"; this.onstop?.(); }; mRecs.push(this); }
        };
        let dispMode = "badTurn", turnsMode = "unvCard", routeMode = "ok", saveRej = null, lastKey = "";
        handle = (url, _id, body) => {
          if (url.includes("/scheduler/dispatch") && dispMode !== "ok") return dispMode === "badTurn" ? response({ok:true, turn:{turn_id:"t-X", project_id:"A", idempotency_key:body.idempotency_key, status:"queued", revision:"other", prompt:"other", mode:"ask", requested_pool:"B"}}) : dispMode === "badPool" ? response({ok:true, turn:{turn_id:"t-P", project_id:"A", idempotency_key:body.idempotency_key, status:"queued", requested_pool:"B"}}) : response({error:"gw"}, 504);
          if (url.includes("/turns")) return turnsMode === "unvCard" ? response({ok:true, actor_id:"owner", actor_verifiable:true, turns:[{turn_id:"T-app", status:"awaiting_approval", approval_digest:"d", prompt:"review"}, {turn_id:"T-run", status:"running", prompt:"run"}], pending_approvals:[]}) : response({ok:true, actor_id:"owner", actor_verifiable:true, turns:[{turn_id:"t1", project_id:"A", idempotency_key:lastKey, status:"queued", prompt:"OTHER", mode:"work", revision:"other"}], pending_approvals:[]});
          if (url.includes("/scheduler/routing") && routeMode !== "ok") return response({ok:true, actor_id:"owner", actor_verifiable:true, projects:[{project_id:"A", revision_status:"ok", live_revision:routeMode==="unk"?"unknown":[REV_A]}, projects[1]], project_id:"A", scheduler_routing:sr("direct_turn"), executor_inspection:{available_pools:["pool-A"], executors:[]}});
          if (url.includes("/voice/intake")) return new Promise((_r, j) => { saveRej = () => j(new Error("save_aborted")); });
        };
        bootFullPage(); await wait(); await wait();
        const appBtn = document.querySelector('[data-approve-action="allow_once"]'), canBtn = document.querySelector(".btn-cancel-turn");
        assert.deepEqual([!!appBtn, appBtn.disabled, appBtn.getAttribute("data-project"), canBtn.disabled], [true, true, "", true]);
        appBtn.emit("click"); canBtn.emit("click"); await wait(); assert.equal(calls.filter(c => c.url.includes("/scheduler/approve") || c.url.includes("/turns/cancel")).length, 0);
        $("voice-turn-mode").value = "work"; $("voice-turn-mode").emit("change"); $("voice-blurt-input").value = "keep-me"; $("voice-blurt-input").emit("input");
        for (const m of ["badTurn", "badPool"]) { dispMode = m; $("btn-voice-submit-help").click(); await wait(); assert.equal($("voice-blurt-input").value, "keep-me"); }
        lastKey = calls.filter(c => c.url.includes("/scheduler/dispatch")).at(-1).body.idempotency_key;
        turnsMode = "mismatch"; window.dispatchEvent(new window.CustomEvent("coop:turns-updated")); await wait(); await wait();
        assert.equal(Object.values(JSON.parse(store.get("coop_pending_tx_v2")))[0].key, lastKey);
        window.__coopMobileRoutingHook.syncTurns([{turn_id:"rec-1", project_id:"A", status:"failed", error_code:"approval_expired", prompt:"r", mode:"ask", route:"approval_gated", requested_pool:"__follow_default__"}]);
        for (const rm of ["unk", "arr"]) { routeMode = rm; $("mob-route-recover").click(); await wait(); assert.equal($("mob-route-recovery").hidden, false); await window.__coopMobileRoutingHook.refresh("A"); assert.equal($("btn-voice-submit-help").disabled, true); }
        routeMode = "ok"; await window.__coopMobileRoutingHook.refresh("A");
        $("btn-voice-save").click(); dispMode = "504"; $("btn-voice-submit-help").click(); await wait(); saveRej(); await wait(); assert.equal($("voice-submit-feedback").textContent, "");
        $("btn-voice-record").click(); $("btn-voice-record").click(); assert.equal(mediaQueue.length, 1);
        mediaQueue.shift()(); await wait(); assert.deepEqual([mRecs.length, mRecs[0].state], [1, "recording"]);
        $("btn-voice-speech").click(); switchTo("B"); await wait(); await wait();
        assert.deepEqual([mRecs[0].state, tracks[0].stopped, $("btn-voice-record").textContent], ["inactive", true, "Record for Local STT"]);
        failStart = true; $("btn-voice-record").click(); mediaQueue.shift()(); await wait(); assert.equal(tracks[1].stopped, true);
        failStart = false; $("btn-voice-record").click(); switchTo("A"); await wait(); await wait(); mediaQueue.shift()(); await wait(); assert.equal(tracks[2].stopped, true);
        """)
