"""S5 r10 closure regressions: SUP-1 M14 route/pool conflict preservation, m06 draft guard, m07 recent sync."""
from __future__ import annotations
import json, shutil, subprocess, tempfile, unittest
from pathlib import Path
from synodx.dashboard_mobile_pwa import get_mobile_pwa_client_js
from synodx.dashboard_mobile_routing_ui import get_mobile_routing_client_js
from synodx.dashboard_mobile_voice_ui import get_mobile_voice_and_autopair_js
from synodx.mobile_task_turn_approval import compute_request_payload_digest, create_idempotent_turn, deterministic_session_id, deterministic_turn_id
from synodx.scheduler_routing_policy import authorize_project_dispatch

_HARNESS_JS = r"""
const fs = require("fs"), pwaJs = fs.readFileSync(process.argv[2], "utf8"), routingJs = fs.readFileSync(process.argv[3], "utf8"), voiceJs = fs.readFileSync(process.argv[4], "utf8");
const wait = () => new Promise((resolve) => setTimeout(resolve, 0));
const settle = async () => { for (let i = 0; i < 8; i += 1) await wait(); };
if (typeof globalThis.navigator === "undefined") { globalThis.navigator = {}; }
if (typeof globalThis.CustomEvent === "undefined") { globalThis.CustomEvent = class { constructor(type, init) { this.type = type; this.detail = init && init.detail; } }; }
function setup(initial, state) {
  state = state || {};
  const calls = [], ids = {}, winListeners = {}, timers = [];
  const staticOptions = { "mob-route-route": ["direct_turn", "approval_gated"], "voice-turn-mode": ["ask", "work"], "voice-locale": ["zh-CN", "en-US"] }, selectIds = { "mob-route-project": true, "mob-route-route": true, "mob-route-pool": true, "voice-turn-mode": true, "voice-locale": true };
  const mk = (id, init) => {
    const listeners = {}, node = Object.assign({ id: id, value: "", textContent: "", hidden: false, disabled: false, options: [], dataset: {}, selected: false, classList: { toggle() {}, add() {}, remove() {} }, focus() {}, innerHTML: "",
      addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); }, click(evt) { (listeners.click || []).forEach((fn) => fn(evt || { target: node })); },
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
    if (url.indexOf("/api/v1/scheduler/routing") === 0) payload = state.routing ? await state.routing(url) : initial;
    else if (url.indexOf("/api/v1/scheduler/dispatch") === 0) payload = state.dispatch ? await state.dispatch(body) : { turn: { turn_id: "trn-auto", status: "queued" } };
    else if (url.indexOf("/api/v1/turns") === 0) payload = state.turns ? await state.turns(url) : { turns: [] };
    else if (url.indexOf("/api/v1/voice/intakes") === 0) payload = { intakes: [] };
    else if (url.indexOf("/api/v1/voice/intake") === 0) payload = { raw_transcript: "x", cleaned_text: "x", help_id: "h1" };
    else if (url.indexOf("/api/v1/inbox") === 0) payload = { inbox_revision: 1, help_requests: [], git_diff: { files: [] } };
    else if (url.indexOf("/api/v1/devices") === 0) payload = { devices: [] };
    if (payload && payload.__http) { status = payload.__http.status; payload = payload.__http.payload; }
    return { ok: status >= 200 && status < 300, status: status, json: async () => payload }; };
  Object.assign(globalThis, { document: doc, window: win, fetch: fetchStub, localStorage: store, sessionStorage: store });
  new Function(pwaJs)(); new Function(routingJs)(); new Function(voiceJs)();
  return { ids: ids, calls: calls, state: state };
}
(async () => {
  const out = {};
  const row = (id, extra) => Object.assign({ project_id: id, execution_mode: "active", revision_status: "ok", live_revision: "a".repeat(40), worktree_isolated: false }, extra || {});
  const base = (rows, route, pools, live) => ({ projects: rows || [row("alpha", live ? { live_revision: live } : {}), row("beta")], executor_inspection: { available_pools: pools || ["pool-a"] }, scheduler_routing: { default_route: route || "approval_gated" } });
  const http = (status, payload) => ({ __http: { status: status, payload: payload } });
  const conflict = async (refreshed, pinned, retry) => {
    const posts = []; let fetches = 0; const initial = base(null, "approval_gated", ["pool-a"]);
    const env = setup(initial, { routing: () => (++fetches === 1 ? initial : refreshed), dispatch: (body) => { posts.push(body); return posts.length === 1 ? http(409, { error: "revision_conflict" }) : { turn: { turn_id: "trn-ok-" + posts.length, status: "awaiting_approval" } }; } });
    await settle(); const d = env.ids;
    d["mob-route-route"].value = "approval_gated"; if (pinned) d["mob-route-pool"].value = pinned; d["voice-blurt-input"].value = "gate task"; d["mob-route-submit"].click(); await settle();
    const first = { route: d["mob-route-route"].value, pool: d["mob-route-pool"].value, disabled: d["mob-route-submit"].disabled, voiceDisabled: d["btn-voice-submit-help"].disabled, status: d["mob-route-status"].textContent, poolOptions: d["mob-route-pool"].options.map((item) => item.value) };
    if (retry) { d["mob-route-submit"].click(); await settle(); }
    else { first.hook = window.__coopMobileRoutingHook.submit({ prompt: "gate task", mode: "ask" }); first.postCount = posts.length; first.statusAfterHook = d["mob-route-status"].textContent; }
    return { first: first, posts: posts, finalRoute: d["mob-route-route"].value, finalStatus: d["mob-route-status"].textContent };
  };
  out.m14a = await conflict(base(null, "direct_turn", ["pool-a"], "b".repeat(40)), null, true);
  out.m14normal = await conflict(base(null, "approval_gated", ["pool-a"], "b".repeat(40)), null, true);
  out.m14b = await conflict(base(null, "approval_gated", ["pool-b"], "b".repeat(40)), "pool-a", false);
  const expired = { turn_id: "trn-alpha", status: "failed", error_code: "approval_expired", route: "approval_gated", mode: "work", project_id: "alpha", prompt: "alpha old", requested_pool: "__follow_default__" };
  const m06Env = setup(base(), { routing: () => base(), turns: () => ({ turns: [] }) }); await settle(); const m6 = m06Env.ids;
  window.__coopMobileRoutingHook.syncTurns([expired]); m6["mob-route-project"].value = "beta"; m6["mob-route-project"].change(); await settle();
  m6["voice-blurt-input"].value = "beta unsaved"; m6["voice-blurt-input"].input(); m6["mob-route-recover"].click(); await settle();
  out.m06a = { draft: m6["voice-blurt-input"].value, project: m6["mob-route-project"].value, button: !m6["mob-route-recovery"].hidden && m6["mob-route-recovery"].innerHTML.indexOf('data-turn="trn-alpha"') >= 0, status: m6["mob-route-status"].textContent };
  m6["mob-route-recover"].click(); await settle();
  out.m06b = { draft: m6["voice-blurt-input"].value, project: m6["mob-route-project"].value, route: m6["mob-route-route"].value, pool: m6["mob-route-pool"].value, button: !m6["mob-route-recovery"].hidden, status: m6["mob-route-status"].textContent };
  let releaseAlpha = null; const waitState = { delay: false };
  const m06WaitEnv = setup(base(), { routing: (url) => { if (url.indexOf("project=alpha") >= 0 && waitState.delay) return new Promise((resolve) => { releaseAlpha = () => resolve(base()); }); return base(); } });
  await settle(); const w = m06WaitEnv.ids; window.__coopMobileRoutingHook.syncTurns([expired]); w["mob-route-project"].value = "beta"; w["mob-route-project"].change(); await settle();
  waitState.delay = true; w["mob-route-recover"].click(); await wait(); w["voice-blurt-input"].value = "new beta while waiting"; w["voice-blurt-input"].input(); releaseAlpha(); await settle();
  out.m06wait = { draft: w["voice-blurt-input"].value, project: w["mob-route-project"].value, button: !w["mob-route-recovery"].hidden && w["mob-route-recovery"].innerHTML.indexOf('data-turn="trn-alpha"') >= 0, status: w["mob-route-status"].textContent, posts: m06WaitEnv.calls.filter((call) => call.url.indexOf("/api/v1/scheduler/dispatch") === 0).length };
  let betaFetches = 0, releaseBeta = null; const m7State = { stale: false };
  const m07Env = setup(base(), { routing: () => base(), turns: (url) => {
    const project = (url.match(/project=([^&]+)/) || [])[1] || "";
    if (project === "alpha") return Promise.resolve({ turns: [{ turn_id: "trn-alpha-fresh", status: "queued", prompt: "alpha fresh", project_id: "alpha" }] });
    if (project === "beta") { betaFetches += 1; if (betaFetches === 1) return Promise.resolve({ turns: [{ turn_id: "trn-beta", status: "queued", prompt: "beta task", project_id: "beta" }] }); if (m7State.stale) return new Promise((resolve) => { releaseBeta = () => resolve({ turns: [{ turn_id: "trn-beta-stale", status: "running", prompt: "stale beta", project_id: "beta" }] }); }); }
    return Promise.resolve({ turns: [] });
  } });
  await settle(); const m7 = m07Env.ids; m7["mob-route-project"].value = "beta"; m7["mob-route-project"].change(); await settle();
  const betaLoaded = m7["mobile-recent-feedback"].innerHTML.indexOf("trn-beta") >= 0; window.__coopMobileRoutingHook.syncTurns([expired]); m7State.stale = true; window.dispatchEvent(new CustomEvent("coop:turns-updated")); await wait();
  m7["mob-route-recover"].click(); await settle(); const host = m7["mobile-recent-feedback"], alphaUrls = m07Env.calls.map((call) => call.url);
  out.m07a = { betaLoaded: betaLoaded, html: host.innerHTML, alphaRequested: alphaUrls.indexOf("/api/v1/turns?limit=12&project=alpha") >= 0, project: m7["mob-route-project"].value };
  releaseBeta(); await settle(); out.m07b = { html: host.innerHTML };
  console.log(JSON.stringify(out));
})().catch((error) => { console.error(error); process.exit(1); });
"""


def _run_node_harness():
    node = shutil.which("node")
    if not node:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        for name, text in (("pwa.js", get_mobile_pwa_client_js()), ("routing.js", get_mobile_routing_client_js()), ("voice.js", get_mobile_voice_and_autopair_js()), ("harness.js", _HARNESS_JS)):
            (base / name).write_text(text, encoding="utf-8")
        done = subprocess.run([node, str(base / "harness.js"), str(base / "pwa.js"), str(base / "routing.js"), str(base / "voice.js")], capture_output=True, text=True, encoding="utf-8")
    if done.returncode:
        raise AssertionError(done.stderr or done.stdout)
    return json.loads(done.stdout)


def _approved_turn(post):
    with tempfile.TemporaryDirectory() as tmp:
        actor, auth = "local-loopback", authorize_project_dispatch(actor_role="owner", project_mode="active", route=post["route"], turn_mode=post["mode"], executor_ready_summary={"ready_count": 1})
        session_id, turn_id = deterministic_session_id(actor, post["project_id"]), deterministic_turn_id(post["project_id"], actor, post["idempotency_key"])
        digest = compute_request_payload_digest(project_id=post["project_id"], actor_id=actor, session_id=session_id, route=post["route"], mode=post["mode"], prompt=post["prompt"], requested_pool=post["requested_pool"], expected_revision=post["expected_revision"])
        store = {}

        def write_turn():
            store[turn_id] = {"turn_id": turn_id, "request_payload_digest": digest, "approval_required": auth["approval_required"], "route": post["route"]}
            return store[turn_id]

        options = {"turn_id": turn_id, "payload_digest": digest, "expected_revision": post["expected_revision"], "live_revision": post["expected_revision"], "read_turn": lambda tid, strict_corrupt=False: store.get(tid), "write_turn": write_turn}
        turn, dedup = create_idempotent_turn(tmp, **options)
        return turn, dedup, auth


class S5R10ClosureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = _run_node_harness()

    def _result(self):
        if self.result is None:
            self.skipTest("node runtime unavailable")
        return self.result

    def test_m14_revision_conflict_preserves_approval_route_when_default_changes(self):
        m14 = self._result()["m14a"]
        posts = m14["posts"]
        self.assertEqual(len(posts), 2, m14)
        self.assertEqual(m14["first"]["route"], "approval_gated", m14)
        self.assertNotEqual(posts[0]["idempotency_key"], posts[1]["idempotency_key"], posts)
        self.assertEqual((posts[1]["route"], posts[1]["expected_revision"]), ("approval_gated", "b" * 40), posts[1])
        self.assertIn("已换新幂等键", m14["first"]["status"])
        self.assertIn("待审批", m14["finalStatus"])
        turn, dedup, auth = _approved_turn(posts[1])
        self.assertTrue(auth["approval_required"] and turn["approval_required"], turn)
        self.assertIs(dedup, False, turn)
        self.assertNotEqual(posts[1]["route"], "direct_turn")
        normal = self._result()["m14normal"]
        self.assertEqual(len(normal["posts"]), 2, normal)
        self.assertEqual(normal["posts"][1]["route"], "approval_gated", normal)
        self.assertEqual(normal["posts"][1]["expected_revision"], "b" * 40, normal)
        self.assertIn("待审批", normal["finalStatus"])

    def test_m14_revision_conflict_blocks_when_pinned_pool_vanishes(self):
        first = self._result()["m14b"]["first"]
        self.assertEqual(first["pool"], "", first)
        self.assertNotEqual(first["pool"], "__follow_default__", first)
        self.assertTrue(first["disabled"] and first["voiceDisabled"], first)
        self.assertIs(first["hook"], False, first)
        self.assertEqual(first["postCount"], 1, first)
        self.assertIn("不可用", first["status"])
        self.assertIn("不可用", first["statusAfterHook"])
        self.assertIn("原指定源池（pool-a）", first["status"])
        self.assertEqual(len(self._result()["m14b"]["posts"]), 1)

    def test_m06_cross_project_recovery_protects_unsaved_draft_and_inflight_edits(self):
        result = self._result()
        before, after, waiting = result["m06a"], result["m06b"], result["m06wait"]
        self.assertEqual((before["draft"], before["project"]), ("beta unsaved", "beta"), before)
        self.assertTrue(before["button"], before)
        self.assertIn("未保存草稿", before["status"])
        self.assertIn("再次点击", before["status"])
        self.assertEqual((after["draft"], after["project"]), ("alpha old", "alpha"), after)
        self.assertEqual((after["route"], after["pool"]), ("approval_gated", "__follow_default__"), after)
        self.assertFalse(after["button"], after)
        self.assertIn("已回填", after["status"])
        self.assertEqual((waiting["draft"], waiting["project"], waiting["posts"]), ("new beta while waiting", "beta", 0), waiting)
        self.assertTrue(waiting["button"], waiting)
        self.assertIn("草稿在恢复期间已更新", waiting["status"])
        self.assertNotIn("已回填", waiting["status"])

    def test_m07_cross_project_recovery_emits_project_changed_and_refreshes_recent_turns(self):
        result = self._result()
        during, stale = result["m07a"], result["m07b"]
        self.assertTrue(during["betaLoaded"], during)
        self.assertEqual(during["project"], "alpha", during)
        self.assertTrue(during["alphaRequested"], during)
        self.assertIn("trn-alpha-fresh", during["html"])
        self.assertNotIn("trn-beta", during["html"])
        self.assertNotIn("trn-beta", stale["html"])
        self.assertNotIn("trn-beta-stale", stale["html"])


if __name__ == "__main__":
    unittest.main()
