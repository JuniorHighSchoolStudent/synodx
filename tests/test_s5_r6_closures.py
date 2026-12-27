"""S5 r6 closure regressions: M01/M10/M04/M08/M09 against SUP-1 counterexamples."""
from __future__ import annotations
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from synodx import dashboard_server
from synodx.dashboard_mobile_pwa import get_mobile_pwa_client_js
from synodx.dashboard_mobile_routing_ui import get_mobile_routing_client_js
from synodx.dashboard_server import make_dashboard_server
from synodx.onboarded_project_registry import register_onboarded_project
_HARNESS_JS = r"""
const fs = require("fs"), pwaJs = fs.readFileSync(process.argv[2], "utf8"), routingJs = fs.readFileSync(process.argv[3], "utf8"), wait = () => new Promise((resolve) => setTimeout(resolve, 0)), settle = async () => { for (let i = 0; i < 6; i += 1) await wait(); };
if (typeof globalThis.navigator === "undefined") { globalThis.navigator = {}; } if (typeof globalThis.CustomEvent === "undefined") { globalThis.CustomEvent = class { constructor(type, init) { this.type = type; this.detail = init && init.detail; } }; }
function setup(initial, server) {
  const calls = [], ids = {}, winListeners = {}, timers = [], state = server || {}, mk = (id, init) => {
    const listeners = {}, node = Object.assign({ id, value: "", textContent: "", hidden: false, disabled: false, options: [], dataset: {}, selected: false, classList: { toggle() {}, add() {}, remove() {} }, focus() {}, innerHTML: "", addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
      click(evt) { (listeners.click || []).forEach((fn) => fn(evt || { target: this })); }, change() { (listeners.change || []).forEach((fn) => fn()); }, appendChild(c) { this.options.push(c); if (c.selected || (this.options.length === 1 && !this.value)) this.value = c.value; },
      replaceChildren() { this.options = []; this.value = ""; }, setAttribute() {}, getAttribute() { return "test"; }, querySelector() { return null; } }, init || {});
    if (id) ids[id] = node; return node; };
  [["mobile-routing-controls"], ["mob-route-project"], ["mob-route-route", { value: "direct_turn" }], ["mob-route-pool", { value: "__follow_default__" }], ["mob-route-submit"], ["mob-route-status"],
   ["mob-route-recovery"], ["mob-route-badge"], ["mob-route-recover"], ["voice-blurt-input"], ["voice-turn-mode", { value: "ask" }], ["voice-submit-feedback"], ["voice-tier-hint"],
   ["mobile-action-status"], ["btn-voice-submit-help"], ["voice-submit-btn"], ["btn-voice-save"], ["btn-voice-record"], ["btn-voice-speech"], ["btn-voice-fill-note"], ["mobile-recent-feedback"],
   ["mobile-inbox-list"], ["mobile-dispatch-badge"], ["mobile-cursor-badge"], ["mobile-stale-banner"], ["mobile-stage-list"], ["mobile-diff-list"], ["btn-refresh-inbox"], ["btn-pause-dispatch"],
   ["btn-resume-dispatch"], ["paired-devices-list"], ["pair-endpoint-select"], ["pair-role", { value: "owner" }], ["pair-qr-host"], ["pair-cid"], ["pair-code"], ["pair-expiry"], ["btn-create-pair-qr"],
   ["btn-mobile-logout"], ["voice-locale", { value: "zh-CN" }], ["voice-blurt-preview"]].forEach(([id, init]) => mk(id, init || {}));
  const doc = { readyState: "complete", body: { classList: { add() {}, remove() {} }, dataset: {} }, getElementById: (id) => ids[id] || null, querySelector: (sel) => sel === "#voice-turn-mode" ? ids["voice-turn-mode"] : null, querySelectorAll: () => [], createElement: () => mk(null, {}), addEventListener() {} };
  let keySeq = 0, timerSeq = 0;
  const win = { location: { search: "", pathname: "/", hash: "" }, history: { replaceState() {} }, innerWidth: 1280, isSecureContext: false, crypto: { randomUUID: () => "uuid-" + (++keySeq) }, addEventListener(name, fn) { (winListeners[name] = winListeners[name] || []).push(fn); },
    dispatchEvent(event) { (winListeners[event && event.type] || []).forEach((fn) => fn(event)); return true; }, setInterval(fn, ms) { const item = { id: ++timerSeq, fn: fn, ms: ms, active: true }; timers.push(item); return item.id; },
    clearInterval(id) { const item = timers.filter((entry) => entry.id === id)[0]; if (item) item.active = false; } };
  const store = { getItem: () => null, setItem() {}, removeItem() {} };
  const fetchStub = async (url, init) => { const body = init && init.body ? JSON.parse(init.body) : null; calls.push({ url: url, body: body });
    const routes = [["/api/v1/scheduler/routing", () => state.routing ? state.routing(url) : initial], ["/api/v1/scheduler/dispatch", () => state.dispatch ? state.dispatch(body) : {}], ["/api/v1/turns/cancel", () => ({ turn: { turn_id: "cancelled", status: "cancelled" } })],
      ["/api/v1/turns", () => typeof state.turns === "function" ? state.turns(url) : { turns: state.turns || [] }], ["/api/v1/voice/intakes", () => ({ intakes: [] })], ["/api/v1/inbox", () => ({ inbox_revision: 1, help_requests: [], git_diff: { files: [] } })],
      ["/api/v1/devices", () => ({ devices: [] })], ["/api/v1/tunnel/status", () => ({})]], found = routes.filter((route) => url.indexOf(route[0]) === 0)[0], payload = found ? await found[1]() : {};
    return { ok: true, status: 200, json: async () => payload }; };
  Object.assign(globalThis, { document: doc, window: win, fetch: fetchStub, localStorage: store, sessionStorage: store }); new Function(pwaJs)(); new Function(routingJs)(); return { ids: ids, calls: calls, state: state, timers: timers }; }
(async () => {
  const baseRow = (id) => ({ project_id: id, execution_mode: "active", revision_status: "ok", live_revision: "a".repeat(40), worktree_isolated: false }), out = {};
  const m04 = setup({ projects: [baseRow("alpha")], executor_inspection: { available_pools: ["pool-a", "pool-b"] }, scheduler_routing: { default_route: "approval_gated" } }, {
    dispatch: (body) => { m04.count = (m04.count || 0) + 1; return { turn: { turn_id: m04.count === 1 ? "trn-1" : "trn-2", status: "awaiting_approval", mode: body.mode, route: body.route } }; }, turns: [] });
  await settle(); const a = m04.ids;
  a["mob-route-route"].value = "approval_gated"; a["mob-route-pool"].value = "auto"; a["voice-turn-mode"].value = "work"; a["voice-blurt-input"].value = "first task"; a["mob-route-submit"].click(); await settle();
  a["mob-route-pool"].value = "pool-a"; a["voice-turn-mode"].value = "ask"; a["voice-blurt-input"].value = "second task"; a["mob-route-submit"].click(); await settle();
  const m04Turns = [{ turn_id: "trn-1", status: "failed", error_code: "approval_expired", route: "approval_gated", mode: "work", project_id: "alpha", prompt: "first task", requested_pool: "__follow_default__" }, { turn_id: "trn-2", status: "awaiting_approval", error_code: null, route: "approval_gated", mode: "ask", project_id: "alpha", prompt: "second task", requested_pool: "pool-a" }];
  const syncResult = window.__coopMobileRoutingHook.syncTurns(m04Turns), host = a["mob-route-recovery"], html = host.innerHTML;
  const shown = !host.hidden && html.indexOf('data-turn="trn-1"') >= 0 && html.indexOf("mob-route-recover") >= 0, firstKey = m04.calls.filter((call) => call.url === "/api/v1/scheduler/dispatch")[0].body.idempotency_key;
  a["voice-blurt-input"].value = "mutated"; a["mob-route-recover"].click(); await settle();
  const restored = { mode: a["voice-turn-mode"].value, pool: a["mob-route-pool"].value, route: a["mob-route-route"].value, prompt: a["voice-blurt-input"].value, project: a["mob-route-project"].value, hidden: host.hidden };
  a["mob-route-submit"].click(); await settle(); const dispatches = m04.calls.filter((call) => call.url === "/api/v1/scheduler/dispatch");
  out.m04 = { syncResult: syncResult, shown: shown, restored: restored, firstKey: firstKey, secondKey: dispatches[dispatches.length - 1].body.idempotency_key, dispatchCount: dispatches.length };
  const turnsFor = (deferred) => (url) => { const project = decodeURIComponent((url.match(/project=([^&]+)/) || [])[1] || "");
    if (project === "beta") return { turns: [{ turn_id: "trn-b", status: "queued", prompt: "beta queued", project_id: "beta" }] };
    if (deferred && deferred.flag()) return new Promise((resolve) => { deferred.set(() => resolve({ turns: [{ turn_id: "trn-a", status: "running", prompt: "stale alpha", project_id: "alpha" }] })); });
    return { turns: [{ turn_id: "trn-a", status: "running", prompt: "alpha running", project_id: "alpha" }] }; };
  const cancelEnv = setup({ projects: [baseRow("alpha"), baseRow("beta")], executor_inspection: {} }, { turns: turnsFor(null) });
  await settle(); window.dispatchEvent(new CustomEvent("coop:turns-updated")); await settle();
  const c = cancelEnv.ids, recent = c["mobile-recent-feedback"], tag = (recent.innerHTML.match(/<button[^>]*class="btn-cancel-turn"[^>]*>/) || [""])[0], attr = (name) => { const found = tag.match(new RegExp(name + '="([^"]*)"')); return found ? found[1] : null; }, cardButton = { dataset: {}, getAttribute: attr };
  c["mob-route-project"].value = "beta"; c["mob-route-project"].change(); const cleared = recent.innerHTML === "";
  recent.click({ target: { closest: (sel) => sel === ".btn-cancel-turn" ? cardButton : null } }); await settle(); const cancelCall = cancelEnv.calls.filter((call) => call.url === "/api/v1/turns/cancel")[0];
  out.m08a = { selected: c["mob-route-project"].value, cleared: cleared, cancelBody: cancelCall && cancelCall.body, htmlHasProject: tag.indexOf('data-project="alpha"') >= 0 };
  let resolveAlpha = null; const deferred = { flag: () => staleEnv.delayAlpha, set: (fn) => { resolveAlpha = fn; } }, staleEnv = setup({ projects: [baseRow("alpha"), baseRow("beta")], executor_inspection: {} }, { turns: turnsFor(deferred) });
  await settle(); window.dispatchEvent(new CustomEvent("coop:turns-updated")); await settle();
  const s = staleEnv.ids, sRecent = s["mobile-recent-feedback"]; staleEnv.delayAlpha = true;
  window.dispatchEvent(new CustomEvent("coop:turns-updated")); await wait();
  s["mob-route-project"].value = "beta"; s["mob-route-project"].change(); const clearedStale = sRecent.innerHTML === ""; await settle();
  const betaShown = sRecent.innerHTML.indexOf("trn-b") >= 0; resolveAlpha(); await settle();
  out.m08b = { clearedStale: clearedStale, betaShown: betaShown, stillBeta: sRecent.innerHTML.indexOf("trn-b") >= 0 && sRecent.innerHTML.indexOf("trn-a") < 0 };
  let alphaDone = null, betaDone = null; const makePayload = (route) => ({ projects: [baseRow("alpha"), baseRow("beta")], executor_inspection: { available_pools: ["pool-a"] }, scheduler_routing: { default_route: route } });
  const m09 = setup(makePayload("direct_turn"), { routing: (url) => {
      if (url.indexOf("project=beta") >= 0) return new Promise((resolve) => { betaDone = () => resolve(makePayload("approval_gated")); });
      if (url.indexOf("project=alpha") >= 0 && m09.delayed) return new Promise((resolve) => { alphaDone = () => resolve(makePayload("direct_turn")); });
      return makePayload("direct_turn"); }, dispatch: () => ({ turn: { turn_id: "trn-m09", status: "queued" } }), turns: [] });
  await settle(); const m = m09.ids, hook = window.__coopMobileRoutingHook; m09.delayed = true; hook.refresh("alpha"); await wait();
  m["mob-route-project"].value = "beta"; m["mob-route-project"].change(); await wait();
  const disabledDuring = m["mob-route-submit"].disabled && m["voice-submit-btn"].disabled, submitReturned = hook.submit({ prompt: "blocked", mode: "ask" }), postsWhileLoading = m09.calls.filter((call) => call.url === "/api/v1/scheduler/dispatch").length;
  betaDone(); await settle(); const routeAfterBeta = m["mob-route-route"].value; alphaDone(); await settle(); const routeAfterStale = m["mob-route-route"].value;
  m["voice-blurt-input"].value = "go beta"; const submitted = hook.submit({ prompt: "go beta", mode: "ask" }); await settle(); const dispatchCall = m09.calls.filter((call) => call.url === "/api/v1/scheduler/dispatch")[0];
  out.m09 = { disabledDuring: disabledDuring, submitReturned: submitReturned, postsWhileLoading: postsWhileLoading, routeAfterBeta: routeAfterBeta, routeAfterStale: routeAfterStale, submitted: submitted, dispatchBody: dispatchCall && dispatchCall.body };
  console.log(JSON.stringify(out)); })().catch((error) => { console.error(error); process.exit(1); });
"""
def _run_node_harness():
    node = shutil.which("node")
    if not node:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        (base / "pwa.js").write_text(get_mobile_pwa_client_js(), encoding="utf-8")
        (base / "routing.js").write_text(get_mobile_routing_client_js(), encoding="utf-8")
        (base / "harness.js").write_text(_HARNESS_JS, encoding="utf-8")
        done = subprocess.run([node, str(base / "harness.js"), str(base / "pwa.js"), str(base / "routing.js")],
                              capture_output=True, text=True, encoding="utf-8")
    if done.returncode:
        raise AssertionError(done.stderr or done.stdout)
    return json.loads(done.stdout)
class _FakeDashboardServer:
    def __init__(self, port):
        self.server_port = port
        self.coop_state = {"task_bridge": SimpleNamespace(stop=lambda: None)}
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def serve_forever(self):
        return None
def _run_serve_case(reused: bool):
    with tempfile.TemporaryDirectory() as tmp:
        base, root = Path(tmp), Path(tmp) / "proj"
        root.mkdir()
        custom = root / "custom-project.json"
        custom.write_text("{}", encoding="utf-8")
        store = {"proj": {"project_id": "proj", "target_root": str(root.resolve()),
                          "config_path": str(custom.resolve()), "mode": "active", "dashboard_port": 8765}}
        calls = []
        def fake_list(*, registry_path=None, primary_root=None):
            return [dict(store["proj"])]
        def fake_register(pid, target_root, config_path, mode, dashboard_port=8765, *, registry_path=None):
            calls.append((Path(target_root).resolve(), Path(config_path).resolve(), mode, dashboard_port))
            store[pid] = {"project_id": pid, "target_root": str(Path(target_root).resolve()),
                          "config_path": str(Path(config_path).resolve()), "mode": mode, "dashboard_port": dashboard_port}
            return store[pid]
        def fake_make(project_root, port, **kwargs):
            return _FakeDashboardServer(4321 if port == 0 else port), "tok"
        with mock.patch.object(dashboard_server, "list_registered_projects", fake_list), \
                mock.patch.object(dashboard_server, "register_onboarded_project", fake_register), \
                mock.patch.object(dashboard_server, "make_dashboard_server", fake_make), \
                mock.patch.object(dashboard_server, "probe_coop_dashboard_api", return_value=reused):
            binding = dashboard_server.serve_dashboard(root, port=8765 if reused else 0,
                                                       registry_path=base / "reg.json", auto_gc_interval_sec=300.0)
        return store, calls, binding
def _write_project_files(root: Path, mode: str = "active") -> Path:
    cfg = root / "coordination" / "project-config.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"schema": "project-coop-config/1", "mode": mode,
                               "enforce_pool_gates": False, "default_pool_enabled": True}), encoding="utf-8")
    exe = root / ".synodx" / "turn-executors.json"
    exe.parent.mkdir(parents=True)
    row = {"pool": "local", "modes": ["ask", "work"], "argv_template": ["python", "-c", "pass"],
           "skip_which_check": True, "declared_readonly": True}
    exe.write_text(json.dumps([row]), encoding="utf-8")
    return cfg
def _post_json(base_url, path, body, token):
    request = Request(base_url + path, data=json.dumps(body).encode("utf-8"),
                      headers={"Content-Type": "application/json", "X-Synodx-Session-Token": token}, method="POST")
    try:
        with urlopen(request, timeout=20) as response:
            return response.status, response.read().decode("utf-8")
    except HTTPError as error:
        return error.code, error.read().decode("utf-8")
class ClosureRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = _run_node_harness()
    def test_m01_serve_dashboard_preserves_registered_custom_config_path(self):
        for reused in (False, True):
            store, calls, binding = _run_serve_case(reused)
            custom = (Path(store["proj"]["target_root"]) / "custom-project.json").resolve()
            self.assertTrue(calls, reused)
            self.assertTrue(all(cfg == custom and mode == "active" for _root, cfg, mode, _port in calls), (reused, calls))
            self.assertEqual((Path(store["proj"]["config_path"]).resolve(), store["proj"]["mode"]), (custom, "active"))
            self.assertEqual((binding["reused_running_server"], binding["server_running"]), (reused, True))
    def test_m10_legacy_turns_and_voice_follow_live_effective_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, root = Path(tmp), Path(tmp) / "proj"
            root.mkdir()
            cfg = _write_project_files(root, "active")
            registry = base / "registry.json"
            register_onboarded_project("m10-proj", root, cfg, "observe", 0, registry_path=registry)
            server, _token = make_dashboard_server(root, port=0, session_token="tok", registry_path=registry,
                                                   global_config_path=base / "global-missing.json")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = "http://127.0.0.1:%s" % server.server_port
            voice = {"raw_transcript": "voice work", "submit_as_help_request": True,
                     "dispatch_turn": True, "mode": "work", "title": "Voice work"}
            try:
                status, raw = _post_json(url, "/api/v1/turns", {"prompt": "active work", "mode": "work"}, "tok")
                self.assertEqual(status, 200, raw)
                status, raw = _post_json(url, "/api/v1/voice/intake", voice, "tok")
                self.assertEqual(status, 200, raw)
                cfg.write_text("{broken", encoding="utf-8")
                for path, body in (("/api/v1/turns", {"prompt": "broken", "mode": "work"}),
                                   ("/api/v1/voice/intake", voice)):
                    status, raw = _post_json(url, path, body, "tok")
                    self.assertEqual((status, json.loads(raw).get("error")), (500, "config_unavailable"))
            finally:
                server.coop_state["task_bridge"].stop(timeout_sec=3)
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
    def _node_result(self):
        if self.node is None:
            self.skipTest("node runtime unavailable")
        return self.node
    def test_m04_concurrent_pending_turns_keep_earlier_turn_recovery_in_dom(self):
        m04 = self._node_result()["m04"]
        self.assertTrue(m04["syncResult"], m04)
        self.assertTrue(m04["shown"], m04)
        self.assertEqual(m04["restored"], {"mode": "work", "pool": "auto", "route": "approval_gated",
                                           "prompt": "first task", "project": "alpha", "hidden": True})
        self.assertGreaterEqual(m04["dispatchCount"], 3)
        self.assertNotEqual(m04["secondKey"], m04["firstKey"])
    def test_m08_project_switch_clears_stale_cards_and_binds_cancel_to_card_project(self):
        result = self._node_result()
        first, second = result["m08a"], result["m08b"]
        self.assertTrue(first["htmlHasProject"], first)
        self.assertTrue(first["cleared"], first)
        self.assertEqual((first["selected"], first["cancelBody"]),
                         ("beta", {"turn_id": "trn-a", "project_id": "alpha"}))
        self.assertTrue(second["clearedStale"], second)
        self.assertTrue(second["betaShown"], second)
        self.assertTrue(second["stillBeta"], second)
    def test_m09_project_switch_disables_submit_during_inflight_routing_even_same_head(self):
        m09 = self._node_result()["m09"]
        self.assertTrue(m09["disabledDuring"], m09)
        self.assertIs(m09["submitReturned"], False)
        self.assertEqual(m09["postsWhileLoading"], 0)
        self.assertEqual((m09["routeAfterBeta"], m09["routeAfterStale"]), ("approval_gated", "approval_gated"))
        self.assertIs(m09["submitted"], True)
        body = m09["dispatchBody"]
        self.assertEqual((body["project_id"], body["route"], body["expected_revision"]),
                         ("beta", "approval_gated", "a" * 40))
if __name__ == "__main__":
    unittest.main()
