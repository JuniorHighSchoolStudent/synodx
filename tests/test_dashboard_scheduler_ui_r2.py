"""S5-B2 Node DOM 行为验收：手机端项目/源池选择、异步审批流与隔离恢复。"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from synodx.dashboard_mobile_pwa import get_mobile_pwa_client_js
from synodx.dashboard_mobile_routing_ui import get_mobile_routing_client_js

_HARNESS_JS = r"""
const fs = require("fs"), pwaJs = fs.readFileSync(process.argv[2], "utf8"), routingJs = fs.readFileSync(process.argv[3], "utf8");
const wait = () => new Promise((resolve) => setTimeout(resolve, 0));
if (typeof globalThis.navigator === "undefined") { globalThis.navigator = {}; }
if (typeof globalThis.CustomEvent === "undefined") { globalThis.CustomEvent = class { constructor(type, init) { this.type = type; this.detail = init && init.detail; } }; }
function setup(initial, server) {
  const calls = [], ids = {}, winListeners = {}, timers = [], state = server || {}, mk = (id, init) => {
    const listeners = {}, node = Object.assign({ id, value: "", textContent: "", hidden: false, disabled: false, options: [],
      dataset: {}, selected: false, classList: { toggle() {}, add() {}, remove() {} }, focus() {}, innerHTML: "",
      addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
      click(evt) { (listeners.click || []).forEach((fn) => fn(evt || { target: this })); }, change() { (listeners.change || []).forEach((fn) => fn()); },
      appendChild(c) { this.options.push(c); if (c.selected || (this.options.length === 1 && !this.value)) this.value = c.value; },
      replaceChildren() { this.options = []; this.value = ""; }, setAttribute() {}, getAttribute() { return "test"; }, querySelector() { return null; } }, init || {});
    if (id) ids[id] = node;
    return node;
  };
  [["mobile-routing-controls"], ["mob-route-project"], ["mob-route-route", { value: "direct_turn" }], ["mob-route-pool", { value: "__follow_default__" }],
   ["mob-route-submit"], ["mob-route-status"], ["mob-route-recovery"], ["mob-route-badge"], ["mob-route-recover"], ["voice-blurt-input"],
   ["voice-turn-mode", { value: "ask" }], ["voice-submit-feedback"], ["voice-tier-hint"], ["mobile-action-status"], ["btn-voice-submit-help"],
   ["btn-voice-save"], ["btn-voice-record"], ["btn-voice-speech"], ["btn-voice-fill-note"], ["mobile-recent-feedback"], ["mobile-inbox-list"],
   ["mobile-dispatch-badge"], ["mobile-cursor-badge"], ["mobile-stale-banner"], ["mobile-stage-list"], ["mobile-diff-list"],
   ["btn-refresh-inbox"], ["btn-pause-dispatch"], ["btn-resume-dispatch"], ["paired-devices-list"], ["pair-endpoint-select"],
   ["pair-role", { value: "owner" }], ["pair-qr-host"], ["pair-cid"], ["pair-code"], ["pair-expiry"], ["btn-create-pair-qr"],
   ["btn-mobile-logout"], ["voice-locale", { value: "zh-CN" }], ["voice-blurt-preview"]].forEach(([id, init]) => mk(id, init || {}));
  const doc = { readyState: "complete", body: { classList: { add() {}, remove() {} }, dataset: {} }, getElementById: (id) => ids[id] || null,
    querySelector: (sel) => sel === "#voice-turn-mode" ? ids["voice-turn-mode"] : null, querySelectorAll: () => [], createElement: () => mk(null, {}), addEventListener() {} };
  let keySeq = 0, timerSeq = 0;
  const win = { location: { search: "", pathname: "/", hash: "" }, history: { replaceState() {} }, innerWidth: 1280, isSecureContext: false,
    crypto: { randomUUID: () => "uuid-" + (++keySeq) },
    addEventListener(name, fn) { (winListeners[name] = winListeners[name] || []).push(fn); },
    dispatchEvent(event) { (winListeners[event && event.type] || []).forEach((fn) => fn(event)); return true; },
    setInterval(fn, ms) { const item = { id: ++timerSeq, fn: fn, ms: ms, active: true }; timers.push(item); return item.id; },
    clearInterval(id) { const item = timers.filter((entry) => entry.id === id)[0]; if (item) item.active = false; } };
  const store = { getItem: () => null, setItem() {}, removeItem() {} };
  const fetchStub = async (url, init) => {
    const body = init && init.body ? JSON.parse(init.body) : null;
    calls.push({ url: url, body: body });
    const routes = [
      ["/api/v1/scheduler/routing", () => state.routing ? state.routing(url) : initial],
      ["/api/v1/scheduler/dispatch", () => state.dispatch ? state.dispatch(body) : { turn: { status: "queued", turn_id: "trn-1" } }],
      ["/api/v1/turns", () => ({ turns: typeof state.turns === "function" ? state.turns(url) : (state.turns || []) })],
      ["/api/v1/voice/intakes", () => ({ intakes: [] })],
      ["/api/v1/voice/intake", () => ({ raw_transcript: "hi", cleaned_text: "hi", help_id: "h1" })],
      ["/api/v1/inbox", () => ({ inbox_revision: 1, help_requests: [], git_diff: { files: [] } })],
      ["/api/v1/devices", () => ({ devices: [] })],
      ["/api/v1/control-center/summary", () => ({})],
      ["/api/v1/tunnel/status", () => ({})]];
    const found = routes.filter((route) => url.indexOf(route[0]) === 0)[0], payload = found ? found[1]() : {};
    return { ok: true, status: 200, json: async () => payload };
  };
  Object.assign(globalThis, { document: doc, window: win, fetch: fetchStub, localStorage: store, sessionStorage: store });
  new Function(pwaJs)(); new Function(routingJs)();
  return { ids: ids, calls: calls, state: state, timers: timers };
}
(async () => {
  const base = { execution_mode: "active", revision_status: "ok", live_revision: "a".repeat(40), worktree_isolated: false }, out = {};
  const ok = setup({ projects: [Object.assign({ project_id: "alpha" }, base)], executor_inspection: { available_pools: ["pool-a"] } });
  await wait(); ok.ids["voice-blurt-input"].value = "run";
  const submitted = window.__coopMobileRoutingHook.submit({ prompt: "run", mode: "ask" }), option = ok.ids["mob-route-project"].options[0];
  await wait(); out.ok = { optionValue: option.value, optionText: option.textContent, selectValue: ok.ids["mob-route-project"].value, disabled: ok.ids["mob-route-submit"].disabled, submitted, calls: ok.calls };
  const unknown = setup({ projects: [Object.assign({ project_id: "alpha" }, base, { revision_status: "unknown", live_revision: null })], executor_inspection: {} });
  await wait(); unknown.ids["voice-blurt-input"].value = "run"; unknown.ids["btn-voice-submit-help"].click(); await wait();
  out.liveNull = { calls: unknown.calls, disabled: unknown.ids["mob-route-submit"].disabled, status: unknown.ids["mob-route-status"].textContent };
  const isolated = setup({ projects: [Object.assign({ project_id: "alpha" }, base, { worktree_isolated: true })], executor_inspection: {} });
  await wait(); isolated.ids["voice-blurt-input"].value = "run"; isolated.ids["btn-voice-submit-help"].click(); await wait();
  out.isolated = { calls: isolated.calls, status: isolated.ids["mob-route-status"].textContent };
  const saveOnly = setup({ projects: [Object.assign({ project_id: "alpha" }, base)], executor_inspection: {} });
  await wait(); saveOnly.ids["voice-blurt-input"].value = "note"; saveOnly.ids["btn-voice-save"].click(); await wait();
  out.saveOnly = { calls: saveOnly.calls };
  const alpha = Object.assign({ project_id: "alpha" }, base), makeRouting = (live, pools) => ({ projects: [alpha, Object.assign({ project_id: "beta" }, base, { live_revision: live })], executor_inspection: { available_pools: pools } });
  let betaFetches = 0;
  const flow = setup(makeRouting("a".repeat(40), ["pool-a"]), {
    routing: (url) => url.indexOf("project=beta") >= 0 ? (++betaFetches === 1 ? makeRouting("b".repeat(40), ["pool-b"]) : makeRouting("c".repeat(40), ["pool-b"])) : makeRouting("a".repeat(40), ["pool-a"]),
    dispatch: (body) => {
      flow.state.turns = [{ turn_id: "trn-approval", status: "awaiting_approval", prompt: body.prompt, mode: body.mode, route: body.route, project_id: body.project_id, preferred_pool: body.requested_pool }];
      return { turn: flow.state.turns[0] };
    },
    turns: [] });
  const f = flow.ids;
  await wait(); f["mob-route-project"].value = "beta"; f["mob-route-project"].change(); await wait();
  out.projectSwitch = { urls: flow.calls.map((call) => call.url), project: f["mob-route-project"].value, poolOptions: f["mob-route-pool"].options.map((item) => item.value) };
  f["mob-route-route"].value = "approval_gated"; f["mob-route-pool"].value = "pool-b"; f["voice-blurt-input"].value = "run approval";
  f["mob-route-submit"].click(); await wait(); await wait();
  const first = flow.calls.filter((call) => call.url === "/api/v1/scheduler/dispatch")[0];
  const urlsAfterDispatch = flow.calls.map((call) => call.url);
  const pollStarted = flow.timers.filter((entry) => entry.ms === 3000 && entry.active).length;
  flow.state.turns = [{ turn_id: "trn-approval", status: "failed", error_code: "approval_binding_drifted", prompt: "run approval", mode: "ask", route: "approval_gated", project_id: "beta", preferred_pool: "pool-b" }];
  flow.timers.filter((entry) => entry.ms === 3000 && entry.active).forEach((entry) => entry.fn()); await wait(); await wait();
  const recoveryShown = !f["mob-route-recovery"].hidden && f["mob-route-recovery"].innerHTML.indexOf('id="mob-route-recover"') >= 0;
  const recoveryHtml = f["mob-route-recovery"].innerHTML;
  const dispatchesBeforeClick = flow.calls.filter((call) => call.url === "/api/v1/scheduler/dispatch").length;
  const before = flow.calls.length; f["mob-route-recover"].click(); await wait(); await wait();
  const afterRecoverUrls = flow.calls.slice(before).map((call) => call.url);
  const dispatchesAfterRecoverClick = flow.calls.filter((call) => call.url === "/api/v1/scheduler/dispatch").length;
  const refilled = { prompt: f["voice-blurt-input"].value, project: f["mob-route-project"].value, route: f["mob-route-route"].value, pool: f["mob-route-pool"].value, recoverVisible: !f["mob-route-recovery"].hidden };
  f["mob-route-submit"].click(); await wait();
  const dispatches = flow.calls.filter((call) => call.url === "/api/v1/scheduler/dispatch");
  const turnUrls = flow.calls.map((call) => call.url).filter((url) => url.indexOf("/api/v1/turns") === 0);
  out.approvalFlow = { syncExposed: typeof window.__coopMobileRoutingHook.syncTurns === "function", firstDispatch: first.body, recoveryShown, recoveryHtml, afterRecoverUrls, dispatchesBeforeClick, dispatchesAfterRecoverClick, refilled, secondDispatch: dispatches[1] && dispatches[1].body, turnUrls, turnUrlsAfterDispatch: urlsAfterDispatch.filter((url) => url.indexOf("/api/v1/turns") === 0), pollStarted };
  async function recoveryFlow(pool) {
    const row = Object.assign({ project_id: "alpha" }, base), routing = () => ({ projects: [row], executor_inspection: { available_pools: ["pool-a"] }, scheduler_routing: { default_route: "direct_turn" } });
    const env = setup(routing(), { routing: routing, dispatch: (body) => {
      env.count = (env.count || 0) + 1;
      env.state.turns = env.count === 1 ? [{ turn_id: "trn-" + pool, status: "awaiting_approval", prompt: body.prompt, mode: body.mode, route: body.route, project_id: body.project_id, preferred_pool: "pool-a" }] : [];
      return { turn: env.count === 1 ? env.state.turns[0] : { status: "queued", turn_id: "trn-next" } };
    }, turns: [] });
    const e = env.ids;
    await wait(); e["mob-route-route"].value = "approval_gated"; e["mob-route-pool"].value = pool;
    e["voice-turn-mode"].value = "work"; e["voice-blurt-input"].value = "run " + pool;
    e["mob-route-submit"].click(); await wait(); await wait();
    e["voice-turn-mode"].value = "ask";
    env.state.turns = [{ turn_id: "trn-" + pool, status: "failed", error_code: "approval_binding_drifted", prompt: "run " + pool, mode: "ask", route: "approval_gated", project_id: "alpha", preferred_pool: "pool-a" }];
    env.timers.filter((entry) => entry.ms === 3000 && entry.active).forEach((entry) => entry.fn());
    await wait(); await wait();
    const shown = !e["mob-route-recovery"].hidden;
    e["mob-route-recover"].click(); await wait(); await wait();
    const restored = { mode: e["voice-turn-mode"].value, pool: e["mob-route-pool"].value, route: e["mob-route-route"].value, prompt: e["voice-blurt-input"].value, project: e["mob-route-project"].value };
    await window.__coopMobileRoutingHook.refresh();
    const routeAfterRefresh = e["mob-route-route"].value;
    e["mob-route-submit"].click(); await wait();
    const dispatches = env.calls.filter((call) => call.url === "/api/v1/scheduler/dispatch");
    return { shown: shown, restored: restored, routeAfterRefresh: routeAfterRefresh, first: dispatches[0] && dispatches[0].body, second: dispatches[1] && dispatches[1].body };
  }
  const m09 = setup({ projects: [Object.assign({ project_id: "alpha" }, base)], executor_inspection: { available_pools: ["pool-a"] }, scheduler_routing: { default_route: "approval_gated" } });
  await wait(); m09.ids["voice-blurt-input"].value = "run default"; m09.ids["mob-route-submit"].click(); await wait();
  const m09Call = m09.calls.filter((call) => call.url === "/api/v1/scheduler/dispatch")[0];
  out.m09 = { routeValue: m09.ids["mob-route-route"].value, route: m09Call && m09Call.body.route };
  out.autoRecovery = await recoveryFlow("auto");
  out.followRecovery = await recoveryFlow("__follow_default__");
  const cancelEnv = setup(makeRouting("a".repeat(40), ["pool-a"]), { turns: [] });
  await wait(); cancelEnv.ids["mob-route-project"].value = "beta"; cancelEnv.ids["mob-route-project"].change(); await wait();
  const cancelButton = { dataset: {}, getAttribute: (name) => name === "data-turn" ? "trn-cancel" : null };
  cancelEnv.ids["mobile-recent-feedback"].click({ target: { closest: (sel) => sel === ".btn-cancel-turn" ? cancelButton : null } });
  await wait();
  const cancelCall = cancelEnv.calls.filter((call) => call.url === "/api/v1/turns/cancel")[0];
  out.m08 = { project: cancelEnv.ids["mob-route-project"].value, body: cancelCall && cancelCall.body };
  console.log(JSON.stringify(out));
})().catch((error) => { console.error(error); process.exit(1); });
"""


def _run_mobile_ui_behavior(pwa_js: str, routing_js: str):
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node runtime unavailable")
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        for name, text in (("pwa.js", pwa_js), ("routing.js", routing_js), ("harness.js", _HARNESS_JS)):
            (base / name).write_text(text, encoding="utf-8")
        done = subprocess.run([node, str(base / "harness.js"), str(base / "pwa.js"), str(base / "routing.js")],
                              capture_output=True, text=True, encoding="utf-8")
    if done.returncode:
        raise AssertionError(done.stderr or done.stdout)
    return json.loads(done.stdout)


class DashboardSchedulerUiR2Tests(unittest.TestCase):
    def test_mobile_dom_project_pools_and_async_recovery(self):
        if not shutil.which("node"):
            self.skipTest("node runtime unavailable")
        result = _run_mobile_ui_behavior(get_mobile_pwa_client_js(), get_mobile_routing_client_js())
        ok, switch, flow = result['ok'], result['projectSwitch'], result['approvalFlow']
        self.assertEqual((ok['optionValue'], ok['optionText'], ok['selectValue'], ok['disabled'], ok['submitted']),
                         ('alpha', 'alpha / active', 'alpha', False, True))
        dispatched = [call['body'] for call in ok['calls'] if call['url'] == '/api/v1/scheduler/dispatch']
        self.assertEqual([(body['project_id'], body['route']) for body in dispatched], [('alpha', 'direct_turn')])
        for key in ('liveNull', 'isolated'):
            urls = [call['url'] for call in result[key]['calls']]
            self.assertEqual(('/api/v1/voice/intake' in urls, '/api/v1/scheduler/dispatch' in urls,
                              '当前项目不可提交' in result[key]['status']), (False, False, True), key)
        self.assertTrue(result['liveNull']['disabled'])
        saved = [call['body'] for call in result['saveOnly']['calls'] if call['url'] == '/api/v1/voice/intake']
        self.assertEqual((len(saved), saved[0]['submit_as_help_request'],
                          [call for call in result['saveOnly']['calls'] if call['url'] == '/api/v1/scheduler/dispatch']), (1, False, []))
        self.assertEqual((switch['project'], switch['poolOptions'][2:]), ('beta', ['pool-b']))
        self.assertIn('/api/v1/scheduler/routing?project=beta', switch['urls'])
        self.assertTrue(flow['syncExposed'] and flow['recoveryShown'])
        self.assertGreaterEqual(flow['pollStarted'], 1)
        self.assertIn('/api/v1/turns?limit=12&project=beta', flow['turnUrlsAfterDispatch'])
        self.assertEqual([flow['firstDispatch'][key] for key in ('route', 'requested_pool', 'prompt')],
                         ['approval_gated', 'pool-b', 'run approval'])
        self.assertTrue('approval_binding_drifted' in flow['recoveryHtml'] and '重新发起审批' in flow['recoveryHtml'])
        self.assertIn('/api/v1/turns?limit=12&project=beta', flow['turnUrls'])
        self.assertIn('/api/v1/scheduler/routing?project=beta', flow['afterRecoverUrls'])
        self.assertEqual((flow['dispatchesBeforeClick'], flow['dispatchesAfterRecoverClick']), (1, 1))
        self.assertEqual(flow['refilled'], {'prompt': 'run approval', 'project': 'beta', 'route': 'approval_gated',
                                            'pool': 'pool-b', 'recoverVisible': False})
        self.assertEqual([flow['secondDispatch'][key] for key in ('route', 'requested_pool', 'prompt', 'expected_revision')],
                         ['approval_gated', 'pool-b', 'run approval', 'c' * 40])
        self.assertNotEqual((flow['secondDispatch']['expected_revision'], flow['secondDispatch']['idempotency_key']),
                            (flow['firstDispatch']['expected_revision'], flow['firstDispatch']['idempotency_key']))
        self._assert_supplemental(result)

    def _assert_supplemental(self, result):
        self.assertEqual((result['m09']['routeValue'], result['m09']['route']), ('approval_gated', 'approval_gated'))
        for key, pool in (('autoRecovery', 'auto'), ('followRecovery', '__follow_default__')):
            item = result[key]
            self.assertTrue(item['shown'])
            self.assertEqual(item['restored'], {'mode': 'work', 'pool': pool, 'route': 'approval_gated',
                                                'prompt': 'run ' + pool, 'project': 'alpha'})
            self.assertEqual(item['routeAfterRefresh'], 'approval_gated')
            self.assertEqual((item['first']['requested_pool'], item['first']['mode']), (pool, 'work'))
            self.assertEqual((item['second']['requested_pool'], item['second']['mode']), (pool, 'work'))
            self.assertNotEqual(item['first']['idempotency_key'], item['second']['idempotency_key'])
        self.assertEqual(result['m08'], {'project': 'beta', 'body': {'turn_id': 'trn-cancel', 'project_id': 'beta'}})


if __name__ == '__main__':
    unittest.main()
