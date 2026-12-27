"""S5 r9 closure regressions: M13/SUP-1 M13/M04 atomic recovery/SUP-1 m05 against r8 findings."""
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
from synodx.mobile_task_turn_approval import compute_request_payload_digest, create_idempotent_turn, deterministic_session_id, deterministic_turn_id

_HARNESS_JS = r"""
const fs = require("fs"), pwaJs = fs.readFileSync(process.argv[2], "utf8"), routingJs = fs.readFileSync(process.argv[3], "utf8"), voiceJs = fs.readFileSync(process.argv[4], "utf8");
const wait = () => new Promise((resolve) => setTimeout(resolve, 0));
const settle = async () => { for (let i = 0; i < 8; i += 1) await wait(); };
if (typeof globalThis.navigator === "undefined") { globalThis.navigator = {}; }
if (typeof globalThis.CustomEvent === "undefined") { globalThis.CustomEvent = class { constructor(type, init) { this.type = type; this.detail = init && init.detail; } }; }
function setup(initial, handler) {
  const calls = [], ids = {}, winListeners = {};
  const mk = (id, init) => {
    const listeners = {}, node = Object.assign({ id: id, value: "", textContent: "", hidden: false, disabled: false, options: [], dataset: {}, selected: false, classList: { toggle() {}, add() {}, remove() {} }, focus() {}, innerHTML: "", addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); }, click(evt) { (listeners.click || []).forEach((fn) => fn(evt || { target: node })); }, change() { (listeners.change || []).forEach((fn) => fn()); }, appendChild(child) { this.options.push(child); if (child.selected || (this.options.length === 1 && !this.value)) this.value = child.value; }, replaceChildren() { this.options = []; this.value = ""; }, setAttribute() {}, getAttribute() { return "test"; }, querySelector() { return null; } }, init || {});
    if (id) ids[id] = node; return node;
  };
  [["mobile-routing-controls"], ["mob-route-project"], ["mob-route-route", { value: "direct_turn" }], ["mob-route-pool", { value: "__follow_default__" }], ["mob-route-submit"], ["mob-route-status"], ["mob-route-recovery"], ["mob-route-badge"], ["mob-route-recover"], ["voice-blurt-input"], ["voice-turn-mode", { value: "ask" }], ["voice-submit-feedback"], ["btn-voice-submit-help"], ["btn-voice-save"], ["btn-voice-fill-note"], ["btn-voice-speech"], ["btn-voice-record"], ["voice-locale", { value: "zh-CN" }], ["voice-tier-hint"], ["voice-blurt-preview"], ["mobile-recent-feedback"], ["mobile-inbox-list"], ["mobile-action-status"]].forEach(([id, init]) => mk(id, init || {}));
  const doc = { readyState: "complete", body: { classList: { add() {}, remove() {} }, dataset: {} }, getElementById: (id) => ids[id] || null, querySelector: (sel) => sel === "#voice-turn-mode" ? ids["voice-turn-mode"] : null, querySelectorAll: () => [], createElement: () => mk(null, {}), addEventListener() {} };
  let keySeq = 0;
  const win = { location: { search: "", pathname: "/", hash: "" }, history: { replaceState() {} }, innerWidth: 1280, isSecureContext: false, crypto: { randomUUID: () => "uuid-" + (++keySeq) }, addEventListener(name, fn) { (winListeners[name] = winListeners[name] || []).push(fn); }, dispatchEvent(ev) { (winListeners[ev && ev.type] || []).forEach((fn) => fn(ev)); return true; }, setInterval() { return 1; }, clearInterval() {} };
  const store = { getItem: () => null, setItem() {}, removeItem() {} };
  const fetchStub = async (url, init) => {
    const body = init && init.body ? JSON.parse(init.body) : null; calls.push({ url: url, body: body });
    const custom = handler ? await handler(url, body) : null;
    if (custom) return custom;
    if (url.indexOf("/api/v1/scheduler/routing") === 0) return { ok: true, status: 200, json: async () => initial };
    if (url.indexOf("/api/v1/scheduler/dispatch") === 0) return { ok: true, status: 200, json: async () => ({ turn: { turn_id: "trn-auto", status: "queued" } }) };
    return { ok: true, status: 200, json: async () => ({}) };
  };
  Object.assign(globalThis, { document: doc, window: win, fetch: fetchStub, localStorage: store, sessionStorage: store });
  new Function(pwaJs)(); new Function(routingJs)(); new Function(voiceJs)();
  return { ids: ids, calls: calls };
}
(async () => {
  const out = {};
  const row = (id, extra) => Object.assign({ project_id: id, execution_mode: "active", revision_status: "ok", live_revision: "a".repeat(40), worktree_isolated: false }, extra || {});
  const base = (rows, route, pools) => ({ projects: rows || [row("alpha"), row("beta")], executor_inspection: { available_pools: pools || ["pool-a"] }, scheduler_routing: { default_route: route || "approval_gated" } });
  const okBody = (fn) => ({ ok: true, status: 200, json: fn });
  const posts1 = [];
  const env1 = setup(base(), async (url, body) => url.indexOf("/api/v1/scheduler/dispatch") === 0 ? (posts1.push(body), okBody(async () => ({ turn: { turn_id: "trn-wait-1", status: "awaiting_approval" } }))) : null);
  await settle(); const one = env1.ids; one["voice-blurt-input"].value = "approve me";
  one["mob-route-submit"].click(); await settle();
  const draftAfterFirst = one["voice-blurt-input"].value, statusAfterFirst = one["mob-route-status"].textContent;
  one["mob-route-submit"].click(); await settle();
  out.m13a = { posts: posts1, draftAfterFirst: draftAfterFirst, draftFinal: one["voice-blurt-input"].value, statusFirst: statusAfterFirst };
  const bad = async (firstMode) => {
    const posts = [], env = setup(base(), async (url, body) => {
      if (url.indexOf("/api/v1/scheduler/dispatch") !== 0) return null;
      posts.push(body);
      if (posts.length === 1) return okBody(firstMode === "throw" ? async () => { throw new TypeError("terminated"); } : async () => ({}));
      return okBody(async () => ({ turn: { turn_id: "trn-dedup-1", status: "queued" } }));
    });
    await settle(); const d = env.ids; d["voice-blurt-input"].value = "dedup task";
    d["mob-route-submit"].click(); await settle();
    const failStatus = d["mob-route-status"].textContent, failDraft = d["voice-blurt-input"].value;
    d["mob-route-submit"].click(); await settle();
    return { posts: posts, failStatus: failStatus, failDraft: failDraft, finalDraft: d["voice-blurt-input"].value };
  };
  out.m13b = { thrown: await bad("throw"), empty: await bad("empty") };
  const expired = (pool) => ({ turn_id: "trn-alpha", status: "failed", error_code: "approval_expired", route: "approval_gated", mode: "work", project_id: "alpha", prompt: "alpha old", requested_pool: pool });
  const recovery = async (kind) => {
    const posts = [], initial = kind === "unknown" ? base([row("alpha", { revision_status: "unknown", live_revision: null }), row("beta")]) : base();
    const env = setup(initial, async (url, body) => {
      if (url.indexOf("/api/v1/scheduler/routing") === 0) {
        if (kind === "offline" && url.indexOf("project=alpha") >= 0) throw new Error("offline");
        return okBody(async () => url.indexOf("project=alpha") >= 0 ? initial : base());
      }
      if (url.indexOf("/api/v1/scheduler/dispatch") === 0) { posts.push(body); return okBody(async () => ({ turn: { turn_id: "trn-beta-ok-" + kind, status: "queued" } })); }
      return null;
    });
    await settle(); const d = env.ids;
    window.__coopMobileRoutingHook.syncTurns([expired(kind === "gone" ? "pool-gone" : "__follow_default__")]);
    d["mob-route-project"].value = "beta"; d["mob-route-project"].change(); await settle();
    d["voice-blurt-input"].value = "beta only"; d["mob-route-recover"].click(); await settle();
    const failed = { project: d["mob-route-project"].value, route: d["mob-route-route"].value, draft: d["voice-blurt-input"].value,
      recoveryKept: !d["mob-route-recovery"].hidden && d["mob-route-recovery"].innerHTML.indexOf('data-turn="trn-alpha"') >= 0, status: d["mob-route-status"].textContent };
    d["mob-route-submit"].click(); await settle();
    return { failed: failed, post: posts.length ? posts[posts.length - 1] : null, postCount: posts.length };
  };
  out.m04 = { gone: await recovery("gone"), unknown: await recovery("unknown"), offline: await recovery("offline") };
  let routingCalls = 0;
  const env4 = setup(base([row("alpha")], "direct_turn"), async (url) => {
    if (url.indexOf("/api/v1/scheduler/routing") === 0) { routingCalls += 1; if (routingCalls > 1) throw new Error("offline"); return okBody(async () => base([row("alpha")], "direct_turn")); }
    if (url.indexOf("/api/v1/scheduler/dispatch") === 0) return { ok: false, status: 409, json: async () => ({ error: "revision_conflict" }) };
    return null;
  });
  await settle(); const four = env4.ids; four["voice-blurt-input"].value = "conflict task";
  four["mob-route-submit"].click(); await settle();
  out.m05 = { disabled: four["mob-route-submit"].disabled, status: four["mob-route-status"].textContent, draft: four["voice-blurt-input"].value };
  console.log(JSON.stringify(out));
})().catch((error) => { console.error(error); process.exit(1); });
"""

def _run_node_harness():
    node = shutil.which("node")
    if not node:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        files = (("pwa.js", get_mobile_pwa_client_js()), ("routing.js", get_mobile_routing_client_js()),
                 ("voice.js", get_mobile_voice_and_autopair_js()), ("harness.js", _HARNESS_JS))
        for name, text in files:
            (base / name).write_text(text, encoding="utf-8")
        done = subprocess.run([node, str(base / "harness.js"), str(base / "pwa.js"), str(base / "routing.js"), str(base / "voice.js")],
                              capture_output=True, text=True, encoding="utf-8")
    if done.returncode:
        raise AssertionError(done.stderr or done.stdout)
    return json.loads(done.stdout)


def _dedup_turn(post):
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
        first = create_idempotent_turn(tmp, **options)
        second = create_idempotent_turn(tmp, **options)
        return first, second, len(store)


class S5R9ClosureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = _run_node_harness()

    def _result(self):
        if self.result is None:
            self.skipTest("node runtime unavailable")
        return self.result

    def test_m13_awaiting_approval_double_click_reuses_key_and_deduplicates(self):
        m13a = self._result()["m13a"]
        posts = m13a["posts"]
        self.assertEqual(len(posts), 2, m13a)
        self.assertEqual(posts[0]["idempotency_key"], posts[1]["idempotency_key"], m13a)
        self.assertEqual(posts[0]["route"], "approval_gated", m13a)
        self.assertEqual((m13a["draftAfterFirst"], m13a["draftFinal"]), ("approve me", "approve me"), m13a)
        self.assertIn("待审批", m13a["statusFirst"], m13a)
        first, second, total = _dedup_turn(posts[0])
        self.assertEqual((first[1], second[1], total), (False, True, 1), (first, second, total))

    def test_m13_body_read_failure_and_empty_ok_preserve_key_and_deduplicate(self):
        m13b = self._result()["m13b"]
        for name in ("thrown", "empty"):
            case = m13b[name]
            posts = case["posts"]
            self.assertEqual(len(posts), 2, (name, case))
            self.assertEqual([post["idempotency_key"] for post in posts], ["uuid-1", "uuid-1"], (name, case))
            self.assertEqual(posts[0], posts[1], (name, case))
            self.assertNotIn("已提交（）", case["failStatus"], (name, case))
            self.assertEqual(case["failDraft"], "dedup task", (name, case))
            self.assertEqual(case["finalDraft"], "", (name, case))
            _first, second, total = _dedup_turn(posts[0])
            self.assertEqual((second[1], total), (True, 1), (name, case))

    def test_m04_cross_project_recovery_failure_keeps_current_project_route_and_draft(self):
        m04 = self._result()["m04"]
        for name in ("gone", "unknown", "offline"):
            case = m04[name]
            failed = case["failed"]
            self.assertEqual((failed["project"], failed["route"], failed["draft"]), ("beta", "approval_gated", "beta only"), (name, case))
            self.assertTrue(failed["recoveryKept"], (name, case))
            self.assertNotIn("已回填", failed["status"], (name, case))
            self.assertEqual(case["postCount"], 1, (name, case))
            post = case["post"]
            self.assertEqual((post["project_id"], post["route"], post["prompt"]), ("beta", "approval_gated", "beta only"), (name, case))
        self.assertIn("原指定源池（pool-gone）当前不可用", m04["gone"]["failed"]["status"])
        self.assertIn("实时版本不可用或已隔离", m04["unknown"]["failed"]["status"])
        self.assertIn("路由读取失败", m04["offline"]["failed"]["status"])

    def test_m05_revision_conflict_refresh_failure_keeps_accurate_error(self):
        m05 = self._result()["m05"]
        self.assertTrue(m05["disabled"], m05)
        self.assertIn("读取失败", m05["status"], m05)
        self.assertNotIn("实时版本已更新", m05["status"], m05)
        self.assertEqual(m05["draft"], "conflict task", m05)


if __name__ == "__main__":
    unittest.main()
