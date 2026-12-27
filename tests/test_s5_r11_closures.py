"""S5 r11 closure regressions: SUP-1 M15 pending-pool reselect, m08 conflict refresh guard, REVIEW-3 m03 status preservation."""
from __future__ import annotations
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from synodx.dashboard_mobile_pwa import get_mobile_pwa_client_js
from synodx.dashboard_mobile_routing_ui import get_mobile_routing_client_js
from synodx.dashboard_mobile_voice_ui import get_mobile_voice_and_autopair_js

_HARNESS_JS = r"""
const fs = require("fs"), pwaJs = fs.readFileSync(process.argv[2], "utf8"), routingJs = fs.readFileSync(process.argv[3], "utf8"), voiceJs = fs.readFileSync(process.argv[4], "utf8");
const wait = () => new Promise((resolve) => setTimeout(resolve, 0));
const settle = async () => { for (let i = 0; i < 8; i += 1) await wait(); };
if (typeof globalThis.navigator === "undefined") { globalThis.navigator = {}; }
if (typeof globalThis.CustomEvent === "undefined") { globalThis.CustomEvent = class { constructor(type, init) { this.type = type; this.detail = init && init.detail; } }; }
function setup(state) {
  const calls = [], ids = {}, winListeners = {}, timers = [];
  const staticOptions = { "mob-route-route": ["direct_turn", "approval_gated"], "voice-turn-mode": ["ask", "work"], "voice-locale": ["zh-CN", "en-US"] }, selectIds = { "mob-route-project": true, "mob-route-route": true, "mob-route-pool": true, "voice-turn-mode": true, "voice-locale": true };
  const mk = (id, init) => {
    const listeners = {}, classes = new Set();
    const node = Object.assign({ id: id, value: "", textContent: "", hidden: false, disabled: false, options: [], dataset: {}, selected: false, innerHTML: "",
      classList: { toggle(name, force) { if (force === undefined) { if (classes.has(name)) classes.delete(name); else classes.add(name); } else if (force) classes.add(name); else classes.delete(name); }, add(name) { classes.add(name); }, remove(name) { classes.delete(name); }, contains(name) { return classes.has(name); } },
      focus() {}, addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); }, click(evt) { (listeners.click || []).forEach((fn) => fn(evt || { target: node })); },
      change() { (listeners.change || []).forEach((fn) => fn()); }, input() { (listeners.input || []).forEach((fn) => fn()); },
      appendChild(child) { this.options.push(child); if (child.selected || (this.options.length === 1 && !this.value)) this.value = child.value; }, replaceChildren() { this.options = []; this.value = ""; },
      setAttribute() {}, getAttribute(name) { return name === "data-turn" ? this.dataset.turn || "test" : "test"; }, querySelector() { return null; } }, init || {});
    if (id) ids[id] = node;
    if (selectIds[id]) { let current = node.value; Object.defineProperty(node, "value", { configurable: true, get() { return current; }, set(next) { const names = node.options.length ? node.options.map((opt) => opt.value) : (staticOptions[id] || []), val = String(next == null ? "" : next); current = names.indexOf(val) >= 0 ? val : ""; } }); }
    return node;
  };
  [["mobile-routing-controls"], ["mob-route-project"], ["mob-route-route", { value: "direct_turn" }], ["mob-route-pool", { value: "__follow_default__" }], ["mob-route-submit"], ["mob-route-status"], ["mob-route-recovery"], ["mob-route-badge"], ["mob-route-recover"], ["voice-blurt-input"], ["voice-turn-mode", { value: "ask" }], ["voice-submit-feedback"], ["btn-voice-submit-help"], ["voice-locale", { value: "zh-CN" }], ["mobile-recent-feedback"], ["mobile-inbox-list"], ["mobile-action-status"], ["mobile-stale-banner"], ["btn-refresh-inbox"], ["btn-pause-dispatch"], ["btn-resume-dispatch"], ["paired-devices-list"], ["pair-endpoint-select"], ["pair-role", { value: "owner" }], ["pair-qr-host"], ["pair-cid"], ["pair-code"], ["pair-expiry"], ["btn-create-pair-qr"], ["btn-mobile-logout"], ["mobile-dispatch-badge"], ["mobile-cursor-badge"], ["mobile-stage-list"], ["mobile-diff-list"], ["voice-tier-hint"], ["voice-blurt-preview"], ["btn-voice-save"], ["btn-voice-fill-note"], ["btn-voice-speech"], ["btn-voice-record"]].forEach(([id, init]) => mk(id, init || {}));
  const doc = { readyState: "complete", body: { classList: { add() {}, remove() {} }, dataset: {} }, getElementById: (id) => ids[id] || null, querySelector: (sel) => sel === "#voice-turn-mode" ? ids["voice-turn-mode"] : null, querySelectorAll: () => [], createElement: () => mk(null, {}), addEventListener() {} };
  let keySeq = 0, timerSeq = 0;
  const win = { location: { search: "", pathname: "/", hash: "" }, history: { replaceState() {} }, innerWidth: 1280, isSecureContext: false, crypto: { randomUUID: () => "uuid-" + (++keySeq) },
    addEventListener(name, fn) { (winListeners[name] = winListeners[name] || []).push(fn); }, dispatchEvent(ev) { (winListeners[ev && ev.type] || []).forEach((fn) => fn(ev)); return true; },
    setInterval(fn, ms) { const item = { id: ++timerSeq, fn: fn, ms: ms, active: true }; timers.push(item); return item.id; }, clearInterval(id) { const item = timers.filter((entry) => entry.id === id)[0]; if (item) item.active = false; } };
  const store = { getItem: () => null, setItem() {}, removeItem() {} };
  const fetchStub = async (url, init) => { const body = init && init.body ? JSON.parse(init.body) : null; calls.push({ url: url, body: body }); let payload = {}, status = 200;
    if (url.indexOf("/api/v1/scheduler/routing") === 0) payload = state.routing ? await state.routing(url) : {};
    else if (url.indexOf("/api/v1/scheduler/dispatch") === 0) payload = state.dispatch ? await state.dispatch(body) : { turn: { turn_id: "trn-auto", status: "queued" } };
    else if (url.indexOf("/api/v1/turns") === 0) payload = { turns: [] };
    else if (url.indexOf("/api/v1/voice/intakes") === 0) payload = { intakes: [] };
    else if (url.indexOf("/api/v1/voice/intake") === 0) payload = { raw_transcript: "x", cleaned_text: "x", help_id: "h1" };
    else if (url.indexOf("/api/v1/inbox") === 0) payload = { inbox_revision: 1, help_requests: [], git_diff: { files: [] } };
    else if (url.indexOf("/api/v1/devices") === 0) payload = { devices: [] };
    if (payload && payload.__http) { status = payload.__http.status; payload = payload.__http.payload; }
    return { ok: status >= 200 && status < 300, status: status, json: async () => payload }; };
  Object.assign(globalThis, { document: doc, window: win, fetch: fetchStub, localStorage: store, sessionStorage: store });
  new Function(pwaJs)(); new Function(routingJs)(); new Function(voiceJs)();
  return { ids: ids, calls: calls };
}
(async () => {
  const out = {};
  const row = (id, extra) => Object.assign({ project_id: id, execution_mode: "active", revision_status: "ok", live_revision: "a".repeat(40), worktree_isolated: false }, extra || {});
  const base = (rows, route, pools, live) => ({ projects: rows || [row("alpha", live ? { live_revision: live } : {}), row("beta")], executor_inspection: { available_pools: pools || ["pool-a"] }, scheduler_routing: { default_route: route || "approval_gated" } });
  const http = (status, payload) => ({ __http: { status: status, payload: payload } });
  const postCount = (calls) => calls.filter((call) => call.url.indexOf("/api/v1/scheduler/dispatch") === 0).length;
  const env1 = setup({ routing: (url) => (url.indexOf("project=beta") >= 0 ? Promise.reject(new Error("routing_unavailable")) : base(null, "direct_turn", ["pool-a"])), dispatch: () => ({ turn: { turn_id: "trn-beta-ok", status: "queued" } }) });
  await settle(); const d1 = env1.ids, alphaReady = { project: d1["mob-route-project"].value, disabled: d1["mob-route-submit"].disabled };
  d1["mob-route-project"].value = "beta"; d1["mob-route-project"].change(); await settle();
  const betaFailed = { disabled: d1["mob-route-submit"].disabled, voiceDisabled: d1["btn-voice-submit-help"].disabled, status: d1["mob-route-status"].textContent };
  d1["mob-route-pool"].value = "auto"; d1["mob-route-pool"].change(); await settle();
  const hook1 = window.__coopMobileRoutingHook.submit({ prompt: "beta task", mode: "ask" }); await settle();
  out.m15a = { alphaReady: alphaReady, betaFailed: betaFailed, disabled: d1["mob-route-submit"].disabled, voiceDisabled: d1["btn-voice-submit-help"].disabled, hook: hook1, posts: postCount(env1.calls) };
  const conflictEnv = async (refreshed, pinned, resumePool) => {
    let fetches = 0; const initial = base(null, "approval_gated", ["pool-a"]);
    const env = setup({ routing: () => (++fetches === 1 ? initial : refreshed), dispatch: () => (postCount(env.calls) === 1 ? http(409, { error: "revision_conflict" }) : { turn: { turn_id: "trn-ok-" + postCount(env.calls), status: "awaiting_approval" } }) });
    await settle(); const d = env.ids;
    d["mob-route-route"].value = "approval_gated"; if (pinned) d["mob-route-pool"].value = pinned;
    d["voice-blurt-input"].value = "gate task"; d["mob-route-submit"].click(); await settle();
    const conflict = { disabled: d["mob-route-submit"].disabled, voiceDisabled: d["btn-voice-submit-help"].disabled, posts: postCount(env.calls) };
    if (!resumePool) {
      d["mob-route-pool"].value = "auto"; d["mob-route-pool"].change(); await settle();
      const hook = window.__coopMobileRoutingHook.submit({ prompt: "gate task", mode: "ask" }); await settle();
      return { conflict: conflict, disabled: d["mob-route-submit"].disabled, voiceDisabled: d["btn-voice-submit-help"].disabled, hook: hook, posts: postCount(env.calls) };
    }
    d["mob-route-pool"].value = resumePool; d["mob-route-pool"].change(); await settle();
    const hook = window.__coopMobileRoutingHook.submit({ prompt: "gate task", mode: "ask" }); await settle();
    const posts = env.calls.filter((call) => call.url.indexOf("/api/v1/scheduler/dispatch") === 0);
    return { conflict: conflict, disabled: d["mob-route-submit"].disabled, hook: hook, posts: posts.length, last: posts.length ? posts[posts.length - 1].body : null, pool: d["mob-route-pool"].value, route: d["mob-route-route"].value };
  };
  out.m15bUnknown = await conflictEnv(base([row("alpha", { revision_status: "unknown" }), row("beta")], "approval_gated", ["pool-a"], "b".repeat(40)), null, null);
  out.m15bIsolated = await conflictEnv(base([row("alpha", { worktree_isolated: true }), row("beta")], "approval_gated", ["pool-a"], "b".repeat(40)), null, null);
  out.m15bMissing = await conflictEnv(base([row("beta")], "approval_gated", ["pool-a"], "b".repeat(40)), null, null);
  out.m14Reselect = await conflictEnv(base(null, "approval_gated", ["pool-b"], "b".repeat(40)), "pool-a", "pool-b");
  let releaseAlpha = null; const env3 = setup({ routing: (url) => {
    if (url.indexOf("project=alpha") >= 0) return new Promise((resolve, reject) => { releaseAlpha = () => reject(new Error("old-alpha-error")); });
    if (url.indexOf("project=beta") >= 0) return base(null, "approval_gated", ["pool-a"], "b".repeat(40));
    return base(null, "approval_gated", ["pool-a"], "b".repeat(40)); },
    dispatch: () => (postCount(env3.calls) === 1 ? http(409, { error: "revision_conflict" }) : { turn: { turn_id: "trn-beta-ok", status: "queued" } }) });
  await settle(); const d3 = env3.ids;
  d3["mob-route-route"].value = "approval_gated"; d3["voice-blurt-input"].value = "alpha gate"; d3["mob-route-submit"].click(); await settle();
  const pending = { posts: postCount(env3.calls), armed: !!releaseAlpha };
  d3["mob-route-project"].value = "beta"; d3["mob-route-project"].change(); await settle();
  const betaReady = { project: d3["mob-route-project"].value, disabled: d3["mob-route-submit"].disabled, voiceDisabled: d3["btn-voice-submit-help"].disabled, status: d3["mob-route-status"].textContent };
  releaseAlpha(); await settle(); const lateStatus = d3["mob-route-status"].textContent;
  const hook3 = window.__coopMobileRoutingHook.submit({ prompt: "beta task", mode: "ask" }); await settle();
  out.m08 = { pending: pending, betaReady: betaReady, lateStatus: lateStatus, disabled: d3["mob-route-submit"].disabled, voiceDisabled: d3["btn-voice-submit-help"].disabled, hook: hook3, posts: postCount(env3.calls) };
  const env4 = setup({ routing: () => Promise.reject(new Error("routing_unavailable")) });
  await settle(); const d4 = env4.ids, initial4 = d4["mob-route-status"].textContent;
  d4["voice-blurt-input"].value = "retry task"; d4["mob-route-submit"].click(); await settle(); const clickStatus = d4["mob-route-status"].textContent;
  const hook4 = window.__coopMobileRoutingHook.submit({ prompt: "retry task", mode: "ask" }); await settle();
  out.m03 = { initial: initial4, clickStatus: clickStatus, hook: hook4, status: d4["mob-route-status"].textContent, posts: postCount(env4.calls) };
  console.log(JSON.stringify(out));
})().catch((error) => { console.error(error); process.exit(1); });
"""


def _run_node_harness():
    node = shutil.which("node")
    if not node:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        scripts = (("pwa.js", get_mobile_pwa_client_js()), ("routing.js", get_mobile_routing_client_js()), ("voice.js", get_mobile_voice_and_autopair_js()), ("harness.js", _HARNESS_JS))
        for name, text in scripts:
            (base / name).write_text(text, encoding="utf-8")
        done = subprocess.run([node, str(base / "harness.js"), str(base / "pwa.js"), str(base / "routing.js"), str(base / "voice.js")], capture_output=True, text=True, encoding="utf-8")
    if done.returncode:
        raise AssertionError(done.stderr or done.stdout)
    return json.loads(done.stdout)


class S5R11ClosureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = _run_node_harness()

    def _result(self):
        if self.result is None:
            self.skipTest("node runtime unavailable")
        return self.result

    def test_m15_pool_change_after_cross_project_fetch_failure_never_reenables_submit(self):
        m15 = self._result()["m15a"]
        self.assertEqual(m15["alphaReady"], {"project": "alpha", "disabled": False}, m15)
        self.assertTrue(m15["betaFailed"]["disabled"] and m15["betaFailed"]["voiceDisabled"], m15)
        self.assertIn("调度路由读取失败", m15["betaFailed"]["status"])
        self.assertTrue(m15["disabled"] and m15["voiceDisabled"], m15)
        self.assertIs(m15["hook"], False, m15)
        self.assertEqual(m15["posts"], 0, m15)

    def test_m15_pool_change_after_conflict_unknown_isolated_missing_never_reenables_and_missing_pool_allows_reselect(self):
        result = self._result()
        for name in ("m15bUnknown", "m15bIsolated", "m15bMissing"):
            item = result[name]
            self.assertTrue(item["conflict"]["disabled"] and item["conflict"]["voiceDisabled"], (name, item))
            self.assertEqual(item["conflict"]["posts"], 1, (name, item))
            self.assertTrue(item["disabled"] and item["voiceDisabled"], (name, item))
            self.assertIs(item["hook"], False, (name, item))
            self.assertEqual(item["posts"], 1, (name, item))
        reselect = result["m14Reselect"]
        self.assertTrue(reselect["conflict"]["disabled"], reselect)
        self.assertEqual(reselect["conflict"]["posts"], 1, reselect)
        self.assertFalse(reselect["disabled"], reselect)
        self.assertIs(reselect["hook"], True, reselect)
        self.assertEqual(reselect["posts"], 2, reselect)
        self.assertEqual(reselect["pool"], "pool-b", reselect)
        self.assertEqual(reselect["route"], "approval_gated", reselect)
        self.assertEqual(reselect["last"]["requested_pool"], "pool-b", reselect)
        self.assertEqual(reselect["last"]["route"], "approval_gated", reselect)

    def test_m08_late_conflict_refresh_error_never_clobbers_loaded_new_project(self):
        m08 = self._result()["m08"]
        self.assertTrue(m08["pending"]["armed"], m08)
        self.assertEqual(m08["pending"]["posts"], 1, m08)
        self.assertEqual(m08["betaReady"]["project"], "beta", m08)
        self.assertFalse(m08["betaReady"]["disabled"], m08)
        self.assertFalse(m08["betaReady"]["voiceDisabled"], m08)
        self.assertEqual(m08["lateStatus"], m08["betaReady"]["status"], m08)
        self.assertNotIn("old-alpha-error", m08["lateStatus"])
        self.assertFalse(m08["disabled"], m08)
        self.assertFalse(m08["voiceDisabled"], m08)
        self.assertIs(m08["hook"], True, m08)
        self.assertEqual(m08["posts"], 2, m08)

    def test_m03_subsequent_click_preserves_specific_fetch_error_message(self):
        m03 = self._result()["m03"]
        for key in ("initial", "clickStatus", "status"):
            self.assertIn("调度路由读取失败", m03[key], m03)
        self.assertNotIn("请先输入任务内容", m03["status"])
        self.assertNotIn("当前项目不可提交", m03["status"])
        self.assertIs(m03["hook"], False, m03)
        self.assertEqual(m03["posts"], 0, m03)


if __name__ == "__main__":
    unittest.main()
