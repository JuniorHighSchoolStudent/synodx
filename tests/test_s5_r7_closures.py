"""S5 r7 closure regressions: M04/M09/m03 against SUP-1 r6 counterexamples."""
from __future__ import annotations
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from synodx.dashboard_mobile_pwa import get_mobile_pwa_client_js
from synodx.dashboard_mobile_routing_ui import get_mobile_routing_client_js
from synodx.dashboard_mobile_voice_ui import get_mobile_voice_and_autopair_js
from synodx.dashboard_turn_routes import enqueue_and_wake_turn
from synodx.mobile_task_turn_approval import compute_request_payload_digest, create_idempotent_turn, deterministic_session_id, deterministic_turn_id
from synodx.mobile_task_turn_store import TaskTurnError

_HARNESS_JS = r"""
const fs = require("fs"), pwaJs = fs.readFileSync(process.argv[2], "utf8"), routingJs = fs.readFileSync(process.argv[3], "utf8"), voiceJs = fs.readFileSync(process.argv[4], "utf8");
const wait = () => new Promise((resolve) => setTimeout(resolve, 0));
const settle = async () => { for (let i = 0; i < 8; i += 1) await wait(); };
if (typeof globalThis.navigator === "undefined") { globalThis.navigator = {}; }
if (typeof globalThis.CustomEvent === "undefined") { globalThis.CustomEvent = class { constructor(type, init) { this.type = type; this.detail = init && init.detail; } }; }
function setup(initial, state) {
  state = state || {};
  const calls = [], ids = {}, winListeners = {};
  const staticOptions = { "mob-route-route": ["direct_turn", "approval_gated"], "voice-turn-mode": ["ask", "work"], "voice-locale": ["zh-CN", "en-US"] };
  const selectIds = { "mob-route-project": true, "mob-route-route": true, "mob-route-pool": true, "voice-turn-mode": true, "voice-locale": true };
  const mk = (id, init) => {
    const listeners = {}, node = Object.assign({ id: id, value: "", textContent: "", hidden: false, disabled: false, options: [], dataset: {}, selected: false, classList: { toggle() {}, add() {}, remove() {} }, focus() {}, innerHTML: "", addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); }, click(evt) { (listeners.click || []).forEach((fn) => fn(evt || { target: node })); }, change() { (listeners.change || []).forEach((fn) => fn()); }, appendChild(child) { this.options.push(child); if (child.selected || (this.options.length === 1 && !this.value)) this.value = child.value; }, replaceChildren() { this.options = []; this.value = ""; }, setAttribute() {}, getAttribute() { return "test"; }, querySelector() { return null; } }, init || {});
    if (id) ids[id] = node;
    if (selectIds[id]) {
      let current = node.value;
      Object.defineProperty(node, "value", { configurable: true, get() { return current; }, set(next) { const names = node.options.length ? node.options.map((opt) => opt.value) : (staticOptions[id] || []); const val = String(next == null ? "" : next); current = names.indexOf(val) >= 0 ? val : ""; } });
    }
    return node;
  };
  [["mobile-routing-controls"], ["mob-route-project"], ["mob-route-route", { value: "direct_turn" }], ["mob-route-pool", { value: "__follow_default__" }], ["mob-route-submit"], ["mob-route-status"], ["mob-route-recovery"], ["mob-route-badge"], ["mob-route-recover"], ["voice-blurt-input"], ["voice-turn-mode", { value: "ask" }], ["voice-submit-feedback"], ["btn-voice-submit-help"], ["btn-voice-save"], ["btn-voice-fill-note"], ["btn-voice-speech"], ["btn-voice-record"], ["voice-locale", { value: "zh-CN" }], ["voice-tier-hint"], ["voice-blurt-preview"], ["mobile-recent-feedback"], ["mobile-inbox-list"], ["mobile-action-status"]].forEach(([id, init]) => mk(id, init || {}));
  const doc = { readyState: "complete", body: { classList: { add() {}, remove() {} }, dataset: {} }, getElementById: (id) => ids[id] || null, querySelector: (sel) => sel === "#voice-turn-mode" ? ids["voice-turn-mode"] : null, querySelectorAll: () => [], createElement: () => mk(null, {}), addEventListener() {} };
  let keySeq = 0;
  const win = { location: { search: "", pathname: "/", hash: "" }, history: { replaceState() {} }, innerWidth: 1280, isSecureContext: false, crypto: { randomUUID: () => "uuid-" + (++keySeq) }, addEventListener(name, fn) { (winListeners[name] = winListeners[name] || []).push(fn); }, dispatchEvent(ev) { (winListeners[ev && ev.type] || []).forEach((fn) => fn(ev)); return true; }, setInterval() { return 1; }, clearInterval() {} };
  const store = { getItem: () => null, setItem() {}, removeItem() {} };
  const fetchStub = async (url, init) => {
    const body = init && init.body ? JSON.parse(init.body) : null;
    calls.push({ url: url, body: body });
    let payload = {}, status = 200;
    if (url.indexOf("/api/v1/scheduler/routing") === 0) payload = state.routing ? await state.routing(url) : initial;
    else if (url.indexOf("/api/v1/scheduler/dispatch") === 0) payload = state.dispatch ? await state.dispatch(body) : { turn: { turn_id: "trn-auto", status: "queued" } };
    else if (url.indexOf("/api/v1/voice/intakes") === 0) payload = { intakes: [] };
    else if (url.indexOf("/api/v1/voice/intake") === 0) payload = { raw_transcript: "x", cleaned_text: "x", help_id: "h1" };
    else if (url.indexOf("/api/v1/turns/cancel") === 0) payload = { turn: { turn_id: "cancelled", status: "cancelled" } };
    else if (url.indexOf("/api/v1/turns") === 0) payload = { turns: state.turns || [] };
    else if (url.indexOf("/api/v1/inbox") === 0) payload = { inbox_revision: 1, help_requests: [], git_diff: { files: [] } };
    else if (url.indexOf("/api/v1/devices") === 0) payload = { devices: [] };
    if (payload && payload.__http) { status = payload.__http.status; payload = payload.__http.payload; }
    return { ok: status >= 200 && status < 300, status: status, json: async () => payload };
  };
  Object.assign(globalThis, { document: doc, window: win, fetch: fetchStub, localStorage: store, sessionStorage: store });
  new Function(pwaJs)(); new Function(routingJs)(); new Function(voiceJs)();
  return { ids: ids, calls: calls };
}
(async () => {
  const out = {};
  const baseRow = (id) => ({ project_id: id, execution_mode: "active", revision_status: "ok", live_revision: "a".repeat(40), worktree_isolated: false });
  const payload = (route) => ({ projects: [baseRow("alpha"), baseRow("beta")], executor_inspection: { available_pools: ["pool-a"] }, scheduler_routing: { default_route: route } });
  const expired = { turn_id: "trn-a", status: "failed", error_code: "approval_expired", route: "approval_gated", mode: "work", project_id: "alpha", prompt: "original alpha work", requested_pool: "__follow_default__" };
  const recLeak = (el) => [el.innerHTML, el.textContent, JSON.stringify(el.dataset || {})].join("\n").indexOf("original alpha work") >= 0;
  const recBtn = (el) => !el.hidden && el.innerHTML.indexOf('data-turn="trn-a"') >= 0;
  const aState = { delayAlpha: false, posts: [] };
  const aEnv = setup(payload("approval_gated"), {
    routing: (url) => { if (url.indexOf("project=alpha") >= 0 && aState.delayAlpha) return new Promise((resolve) => { aState.alphaDone = () => resolve(payload("approval_gated")); }); if (url.indexOf("project=beta") >= 0) return payload("direct_turn"); return payload("approval_gated"); },
    dispatch: (body) => { aState.posts.push(body); return { turn: { turn_id: "trn-a-post", status: "queued" } }; } });
  await settle(); const a = aEnv.ids;
  window.__coopMobileRoutingHook.syncTurns([expired]); aState.delayAlpha = true; a["mob-route-recover"].click(); await settle();
  a["mob-route-project"].value = "beta"; a["mob-route-project"].change(); await settle(); a["voice-blurt-input"].value = "beta new draft"; aState.alphaDone(); await settle();
  out.m04a = { project: a["mob-route-project"].value, draft: a["voice-blurt-input"].value, button: recBtn(a["mob-route-recovery"]), domLeak: recLeak(a["mob-route-recovery"]), success: a["mob-route-status"].textContent.indexOf("已回填") >= 0, posts: aState.posts.length };
  const bState = { failAlpha: false, posts: [] };
  const bEnv = setup(payload("approval_gated"), { routing: (url) => { if (url.indexOf("project=alpha") >= 0 && bState.failAlpha) throw new Error("offline"); return payload("approval_gated"); },
    dispatch: (body) => { bState.posts.push(body); return { turn: { turn_id: "trn-b-post", status: "queued" } }; } });
  await settle(); const b = bEnv.ids;
  window.__coopMobileRoutingHook.syncTurns([expired]); b["voice-blurt-input"].value = "keep my draft"; bState.failAlpha = true; b["mob-route-recover"].click(); await settle();
  out.m04b = { draft: b["voice-blurt-input"].value, button: recBtn(b["mob-route-recovery"]), domLeak: recLeak(b["mob-route-recovery"]), success: b["mob-route-status"].textContent.indexOf("已回填") >= 0, posts: bState.posts.length };
  const sState = { posts: [] };
  const sEnv = setup(payload("approval_gated"), { dispatch: (body) => { sState.posts.push(body); return { turn: { turn_id: "trn-same", status: "queued" } }; } });
  await settle(); const s = sEnv.ids;
  window.__coopMobileRoutingHook.syncTurns([expired]);
  out.m04shown = { button: recBtn(s["mob-route-recovery"]), domLeak: recLeak(s["mob-route-recovery"]) };
  s["mob-route-recover"].click(); await settle();
  out.m04same = { project: s["mob-route-project"].value, draft: s["voice-blurt-input"].value, route: s["mob-route-route"].value, mode: s["voice-turn-mode"].value, pool: s["mob-route-pool"].value, button: recBtn(s["mob-route-recovery"]), domLeak: recLeak(s["mob-route-recovery"]), success: s["mob-route-status"].textContent.indexOf("已回填") >= 0, posts: sState.posts.length };
  s["mob-route-submit"].click(); await settle();
  const sameBody = sState.posts.length ? sState.posts[sState.posts.length - 1] : {};
  out.m04samePost = { posts: sState.posts.length, prompt: sameBody.prompt, mode: sameBody.mode, route: sameBody.route, project: sameBody.project_id };
  const mcEnv = setup({ projects: [Object.assign(baseRow("alpha"), { revision_status: "unknown", live_revision: null })], executor_inspection: { available_pools: ["pool-a"] }, scheduler_routing: { default_route: "direct_turn" } });
  await settle(); const mc = mcEnv.ids; window.__coopMobileRoutingHook.syncTurns([expired]); mc["voice-blurt-input"].value = "keep c draft"; mc["mob-route-recover"].click(); await settle();
  out.m04c = { draft: mc["voice-blurt-input"].value, button: !mc["mob-route-recovery"].hidden && mc["mob-route-recovery"].innerHTML.indexOf('data-turn="trn-a"') >= 0, success: mc["mob-route-status"].textContent.indexOf("已回填") >= 0, status: mc["mob-route-status"].textContent, posts: mcEnv.calls.filter((call) => call.url.indexOf("/api/v1/scheduler/dispatch") === 0).length };
  const mdEnv = setup(payload("direct_turn"));
  await settle(); const md = mdEnv.ids; window.__coopMobileRoutingHook.syncTurns([Object.assign({}, expired, { requested_pool: "pool-gone" })]); md["voice-blurt-input"].value = "keep d draft"; md["mob-route-recover"].click(); await settle();
  out.m04d = { draft: md["voice-blurt-input"].value, button: !md["mob-route-recovery"].hidden && md["mob-route-recovery"].innerHTML.indexOf('data-turn="trn-a"') >= 0, success: md["mob-route-status"].textContent.indexOf("已回填") >= 0, status: md["mob-route-status"].textContent, posts: mdEnv.calls.filter((call) => call.url.indexOf("/api/v1/scheduler/dispatch") === 0).length };
  const cState = { failBeta: true, posts: [] };
  const cEnv = setup(payload("direct_turn"), { routing: (url) => { if (url.indexOf("project=beta") >= 0) { if (cState.failBeta) throw new Error("offline"); return payload("approval_gated"); } return payload("direct_turn"); },
    dispatch: (body) => { cState.posts.push(body); return { turn: { turn_id: "trn-c", status: "queued" } }; } });
  await settle(); const c = cEnv.ids, hook = window.__coopMobileRoutingHook;
  c["mob-route-project"].value = "beta"; c["mob-route-project"].change(); await settle(); window.dispatchEvent(new CustomEvent("coop:turns-updated")); await settle();
  const disabled = c["mob-route-submit"].disabled && c["btn-voice-submit-help"].disabled, hookReturn = hook.submit({ prompt: "blocked", mode: "ask" }), postsBefore = cState.posts.length;
  c["voice-blurt-input"].value = "blocked"; c["btn-voice-submit-help"].click(); await settle();
  const voiceFeedback = c["voice-submit-feedback"].textContent, voicePosts = cEnv.calls.filter((call) => call.url === "/api/v1/voice/intake" || call.url.indexOf("/api/v1/scheduler/dispatch") === 0).length;
  cState.failBeta = false; const refreshed = await hook.refresh("beta"); c["voice-blurt-input"].value = "go beta"; const submitted = hook.submit({ prompt: "go beta", mode: "ask" }); await settle();
  const body = cState.posts.length ? cState.posts[cState.posts.length - 1] : {};
  out.m09 = { disabled: disabled, hookReturn: hookReturn, postsBefore: postsBefore, voiceFeedback: voiceFeedback, voicePosts: voicePosts, refreshedOk: !!(refreshed && refreshed.ok), submitted: submitted, project: body.project_id, route: body.route, postCount: cState.posts.length };
  const m12a = { posts: [], resolveAlpha: null };
  const m12aEnv = setup(payload("direct_turn"), { routing: () => payload("direct_turn"), dispatch: (body) => {
    m12a.posts.push(body);
    if (body.project_id === "alpha") return new Promise((resolve) => { m12a.resolveAlpha = () => resolve({ __http: { status: 409, payload: { error: "revision_conflict" } } }); });
    if (m12a.lose) { m12a.lose = false; return Promise.reject(new Error("response_lost")); }
    return { turn: { turn_id: "trn-beta-ok", status: "queued" } }; } });
  await settle(); const ma = m12aEnv.ids; ma["voice-blurt-input"].value = "alpha task"; ma["mob-route-submit"].click(); await settle();
  ma["mob-route-project"].value = "beta"; ma["mob-route-project"].change(); await settle(); ma["voice-turn-mode"].value = "work"; ma["voice-blurt-input"].value = "beta task"; m12a.lose = true; ma["mob-route-submit"].click(); await settle();
  m12a.resolveAlpha(); await settle(); ma["mob-route-submit"].click(); await settle();
  out.m12a = { posts: m12a.posts.filter((item) => item.project_id === "beta"), statusAfterRetry: ma["mob-route-status"].textContent };
  const m12b = { resolveAlpha: null };
  const m12bEnv = setup(payload("direct_turn"), { routing: () => payload("direct_turn"), dispatch: (body) => {
    if (body.project_id === "alpha") return new Promise((resolve) => { m12b.resolveAlpha = () => resolve({ __http: { status: 200, payload: { turn: { turn_id: "trn-alpha-late", status: "queued" } } } }); });
    return { turn: { turn_id: "trn-beta-other", status: "queued" } }; } });
  await settle(); const mb = m12bEnv.ids; mb["voice-blurt-input"].value = "alpha slow task"; mb["mob-route-submit"].click(); await settle();
  mb["mob-route-project"].value = "beta"; mb["mob-route-project"].change(); await settle(); mb["voice-blurt-input"].value = "beta fresh draft"; const statusBefore = mb["mob-route-status"].textContent;
  m12b.resolveAlpha(); await settle();
  out.m12b = { draft: mb["voice-blurt-input"].value, project: mb["mob-route-project"].value, statusBefore: statusBefore, statusAfter: mb["mob-route-status"].textContent };
  console.log(JSON.stringify(out));
})().catch((error) => { console.error(error); process.exit(1); });
"""


def _run_node_harness():
    node = shutil.which("node")
    if not node:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        for name, text in (("pwa.js", get_mobile_pwa_client_js()), ("routing.js", get_mobile_routing_client_js()),
                           ("voice.js", get_mobile_voice_and_autopair_js()), ("harness.js", _HARNESS_JS)):
            (base / name).write_text(text, encoding="utf-8")
        done = subprocess.run([node, str(base / "harness.js"), str(base / "pwa.js"), str(base / "routing.js"), str(base / "voice.js")],
                              capture_output=True, text=True, encoding="utf-8")
    if done.returncode:
        raise AssertionError(done.stderr or done.stdout)
    return json.loads(done.stdout)


class S5R7ClosureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = _run_node_harness()

    def _node_result(self):
        if self.node is None:
            self.skipTest("node runtime unavailable")
        return self.node

    def test_m04_recover_aborts_and_preserves_draft_and_button(self):
        result = self._node_result()
        switched, failed, unknown, gone = result["m04a"], result["m04b"], result["m04c"], result["m04d"]
        shown, same, posted = result["m04shown"], result["m04same"], result["m04samePost"]
        self.assertEqual((switched["project"], switched["draft"], switched["posts"]), ("beta", "beta new draft", 0), switched)
        self.assertTrue(switched["button"] and not switched["domLeak"], switched)
        self.assertFalse(switched["success"], switched)
        self.assertEqual((failed["draft"], failed["posts"]), ("keep my draft", 0), failed)
        self.assertTrue(failed["button"] and not failed["domLeak"], failed)
        self.assertFalse(failed["success"], failed)
        self.assertEqual((unknown["draft"], gone["draft"]), ("keep c draft", "keep d draft"))
        for item in (unknown, gone):
            self.assertTrue(item["button"] and item["posts"] == 0 and not item["success"], item)
        self.assertIn("目标项目实时版本不可用或已隔离", unknown["status"])
        self.assertIn("原指定源池（pool-gone）当前不可用", gone["status"])
        self.assertTrue(shown["button"] and not shown["domLeak"], shown)
        self.assertEqual((same["project"], same["draft"], same["route"], same["mode"], same["posts"]),
                         ("alpha", "original alpha work", "approval_gated", "work", 0), same)
        self.assertTrue(same["success"] and not same["button"] and not same["domLeak"], same)
        self.assertEqual((posted["posts"], posted["prompt"], posted["mode"], posted["route"], posted["project"]),
                         (1, "original alpha work", "work", "approval_gated", "alpha"), posted)

    def test_m09_refresh_failure_keeps_real_voice_submit_and_non_blocking_feedback(self):
        m09 = self._node_result()["m09"]
        self.assertTrue(m09["disabled"], m09)
        self.assertEqual((m09["hookReturn"], m09["postsBefore"], m09["voicePosts"]), (False, 0, 0), m09)
        self.assertNotIn("正在提交任务", m09["voiceFeedback"], m09)
        self.assertIn("当前项目不可提交", m09["voiceFeedback"], m09)
        self.assertTrue(m09["refreshedOk"], m09)
        self.assertIs(m09["submitted"], True, m09)
        self.assertEqual((m09["project"], m09["route"], m09["postCount"]), ("beta", "approval_gated", 1), m09)

    def test_m12_late_cross_project_responses_never_pollute_key_or_draft(self):
        result = self._node_result()
        late, success = result["m12a"], result["m12b"]
        posts = late["posts"]
        self.assertEqual(len(posts), 2, late)
        self.assertEqual(posts[0], posts[1], late)
        self.assertEqual((posts[0]["project_id"], posts[0]["prompt"], posts[0]["mode"], posts[0]["route"]),
                         ("beta", "beta task", "work", "direct_turn"), late)
        self.assertIn("已排队", late["statusAfterRetry"], late)
        self.assertEqual(self._dedup_retry(posts[0]), (False, True, 1))
        self.assertEqual((success["draft"], success["project"]), ("beta fresh draft", "beta"), success)
        self.assertEqual(success["statusAfter"], success["statusBefore"], success)
        self.assertNotIn("已排队", success["statusAfter"], success)

    def _dedup_retry(self, post):
        with tempfile.TemporaryDirectory() as tmp:
            actor_id = "local-loopback"
            session_id = deterministic_session_id(actor_id, post["project_id"])
            turn_id = deterministic_turn_id(post["project_id"], actor_id, post["idempotency_key"])
            digest = compute_request_payload_digest(project_id=post["project_id"], actor_id=actor_id, session_id=session_id,
                route=post["route"], mode=post["mode"], prompt=post["prompt"], requested_pool=post["requested_pool"],
                expected_revision=post["expected_revision"])
            store = {}

            def write_turn():
                store[turn_id] = {"turn_id": turn_id, "request_payload_digest": digest}
                return store[turn_id]

            def read_turn(turn_id_arg, strict_corrupt=False):
                return store.get(turn_id_arg)

            options = {"turn_id": turn_id, "payload_digest": digest, "expected_revision": post["expected_revision"],
                       "live_revision": post["expected_revision"], "read_turn": read_turn, "write_turn": write_turn}
            _first, first_dedup = create_idempotent_turn(tmp, **options)
            _second, second_dedup = create_idempotent_turn(tmp, **options)
            return first_dedup, second_dedup, len(store)

    def test_m03_legacy_ask_fails_closed_on_corrupt_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "proj"
            cfg = root / "coordination" / "project-config.json"
            cfg.parent.mkdir(parents=True)
            cfg.write_text("{broken", encoding="utf-8")
            state = {"root": root, "registry_path": base / "registry.json",
                     "config": {"global_config_path": base / "missing.json", "project_config_path": cfg}}
            handler = SimpleNamespace(server=SimpleNamespace(coop_state=state))
            for mode in ("ask", "work"):
                with self.assertRaises(TaskTurnError) as caught:
                    enqueue_and_wake_turn(handler, root, prompt="x", mode=mode)
                self.assertEqual((caught.exception.code, caught.exception.status_code), ("config_unavailable", 500), mode)


if __name__ == "__main__":
    unittest.main()
