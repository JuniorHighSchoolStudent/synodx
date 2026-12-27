"""S5 r12 closures: SUP-1 M16 missing-target guard, Hub registration rejection, m10 and routing split."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from synodx import dashboard_scheduler_routes as routes
from synodx.arch_layer_catalog import audit_architecture_catalog_and_imports, classify_module_name
from synodx.dashboard_mobile_pwa import get_mobile_pwa_client_js
from synodx.dashboard_mobile_routing_recovery_js import get_mobile_routing_recovery_js_fragment
from synodx.dashboard_mobile_routing_ui import get_mobile_routing_client_js
from synodx.dashboard_mobile_voice_ui import get_mobile_voice_and_autopair_js
from synodx.dashboard_server import _DashboardHandler, make_dashboard_server
from synodx.mobile_task_turn_store import iter_active_turns
from synodx.onboarded_project_registry import register_onboarded_project
from synodx.scheduler_routing_policy import SchedulerRoutingError
from synodx.unified_scheduler_hub import UnifiedSchedulerHub

ROOT = Path(__file__).resolve().parent.parent

class _FakeHandler:
    def __init__(self, server, body, token):
        self.server, self.body = server, body
        self.path = "/api/v1/scheduler/dispatch"
        self.client_address = ("127.0.0.1", 9999)
        self.headers = {"Host": "127.0.0.1:8765", "X-Synodx-Session-Token": token}

    def _body(self):
        return self.body

    _resolve_target = _DashboardHandler._resolve_target


def _git(root, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, env=env)


def _make_project(root: Path, registry: Path) -> None:
    root.mkdir()
    _git(root, "init", "-q")
    config = root / "coordination" / "project-config.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"schema": "project-coop-config/1", "mode": "active",
                                  "enforce_pool_gates": False, "default_pool_enabled": True}), encoding="utf-8")
    executors = root / ".git" / "synodx" / "turn-executors.json"
    executors.parent.mkdir(parents=True)
    executors.write_text(json.dumps([{"pool": "pool-a", "modes": ["ask", "work"],
        "argv_template": ["python", "-c", "pass"], "skip_which_check": True,
        "declared_readonly": True}]), encoding="utf-8")
    (root / "README.md").write_text("# project\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    register_onboarded_project(root.name, root, config, "active", 0, registry_path=registry)


_HARNESS_JS = r"""
const fs = require("fs"), pwaJs = fs.readFileSync(process.argv[2], "utf8"), routingJs = fs.readFileSync(process.argv[3], "utf8"), voiceJs = fs.readFileSync(process.argv[4], "utf8");
const wait = () => new Promise((resolve) => setTimeout(resolve, 0));
const settle = async () => { for (let i = 0; i < 8; i += 1) await wait(); };
if (typeof globalThis.navigator === "undefined") { globalThis.navigator = {}; } if (typeof globalThis.CustomEvent === "undefined") { globalThis.CustomEvent = class { constructor(type, init) { this.type = type; this.detail = init && init.detail; } }; }
function setup(state) {
  const calls = [], ids = {}, winListeners = {};
  const staticOptions = { "mob-route-route": ["direct_turn", "approval_gated"], "voice-turn-mode": ["ask", "work"], "voice-locale": ["zh-CN", "en-US"] }, selectIds = { "mob-route-project": true, "mob-route-route": true, "mob-route-pool": true, "voice-turn-mode": true, "voice-locale": true };
  const mk = (id, init) => {
    const listeners = {}, classes = new Set();
    const node = Object.assign({ id: id, value: "", textContent: "", hidden: false, disabled: false, options: [], dataset: {}, selected: false, innerHTML: "",
      classList: { toggle(name, force) { if (force === undefined) { if (classes.has(name)) classes.delete(name); else classes.add(name); } else if (force) classes.add(name); else classes.delete(name); }, add(name) { classes.add(name); }, remove(name) { classes.delete(name); }, contains(name) { return classes.has(name); } },
      focus() {}, addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); }, click(evt) { (listeners.click || []).forEach((fn) => fn(evt || { target: node })); }, change() { (listeners.change || []).forEach((fn) => fn()); }, input() { (listeners.input || []).forEach((fn) => fn()); },
      appendChild(child) { this.options.push(child); if (child.selected || (this.options.length === 1 && !this.value)) this.value = child.value; }, replaceChildren() { this.options = []; this.value = ""; },
      setAttribute() {}, getAttribute(name) { return name === "data-turn" ? this.dataset.turn || "test" : "test"; }, querySelector() { return null; } }, init || {});
    if (id) ids[id] = node;
    if (selectIds[id]) { let current = node.value; Object.defineProperty(node, "value", { configurable: true, get() { return current; }, set(next) { const names = node.options.length ? node.options.map((opt) => opt.value) : (staticOptions[id] || []), val = String(next == null ? "" : next); current = names.indexOf(val) >= 0 ? val : ""; } }); }
    return node;
  };
  const initVals = {"mob-route-route": "direct_turn", "mob-route-pool": "__follow_default__", "voice-turn-mode": "ask", "voice-locale": "zh-CN", "pair-role": "owner"};
  ["mobile-routing-controls", "mob-route-project", "mob-route-route", "mob-route-pool", "mob-route-submit", "mob-route-status", "mob-route-recovery", "mob-route-badge", "mob-route-recover", "voice-blurt-input", "voice-turn-mode", "voice-submit-feedback", "btn-voice-submit-help", "voice-locale", "mobile-recent-feedback", "mobile-inbox-list", "mobile-action-status", "mobile-stale-banner", "btn-refresh-inbox", "btn-pause-dispatch", "btn-resume-dispatch", "paired-devices-list", "pair-endpoint-select", "pair-role", "pair-qr-host", "pair-cid", "pair-code", "pair-expiry", "btn-create-pair-qr", "btn-mobile-logout", "mobile-dispatch-badge", "mobile-cursor-badge", "mobile-stage-list", "mobile-diff-list", "voice-tier-hint", "voice-blurt-preview", "btn-voice-save", "btn-voice-fill-note", "btn-voice-speech", "btn-voice-record"].forEach((id) => mk(id, initVals[id] ? { value: initVals[id] } : {}));
  const doc = { readyState: "complete", body: { classList: { add() {}, remove() {} }, dataset: {} }, getElementById: (id) => ids[id] || null, querySelector: (sel) => sel === "#voice-turn-mode" ? ids["voice-turn-mode"] : null, querySelectorAll: () => [], createElement: () => mk(null, {}), addEventListener() {} };
  let keySeq = 0; const win = { location: { search: "", pathname: "/", hash: "" }, history: { replaceState() {} }, innerWidth: 1280, isSecureContext: false, crypto: { randomUUID: () => "uuid-" + (++keySeq) },
    addEventListener(name, fn) { (winListeners[name] = winListeners[name] || []).push(fn); }, dispatchEvent(ev) { (winListeners[ev && ev.type] || []).forEach((fn) => fn(ev)); return true; }, setInterval() { return 0; }, clearInterval() {} };
  const store = { getItem: () => null, setItem() {}, removeItem() {} };
  const defaults = {"/api/v1/turns": {turns: []}, "/api/v1/voice/intakes": {intakes: []}, "/api/v1/inbox": {inbox_revision: 1, help_requests: [], git_diff: {files: []}}, "/api/v1/devices": {devices: []}};
  const fetchStub = async (url, init) => { const body = init && init.body ? JSON.parse(init.body) : null; calls.push({url: url, body: body});
    let payload = url.indexOf("/api/v1/scheduler/routing") === 0 ? (state.routing ? await state.routing(url) : {}) : url.indexOf("/api/v1/scheduler/dispatch") === 0 ? (state.dispatch ? await state.dispatch(body) : {turn: {turn_id: "trn-auto", status: "queued"}}) : (Object.keys(defaults).filter((key) => url.indexOf(key) === 0).map((key) => defaults[key])[0] || {});
    return {ok: true, status: 200, json: async () => payload}; };
  Object.assign(globalThis, { document: doc, window: win, fetch: fetchStub, localStorage: store, sessionStorage: store }); new Function(pwaJs)(); new Function(routingJs)(); new Function(voiceJs)();
  return { ids: ids, calls: calls };
}
(async () => {
  const out = {};
  const row = (id) => ({ project_id: id, execution_mode: "active", revision_status: "ok", live_revision: "a".repeat(40), worktree_isolated: false });
  const base = (route) => ({ projects: [row("alpha"), row("beta")], executor_inspection: { available_pools: ["pool-a"] }, scheduler_routing: { default_route: route || "approval_gated" } });
  const postCount = (calls) => calls.filter((call) => call.url.indexOf("/api/v1/scheduler/dispatch") === 0).length;
  const state16 = { missing: true };
  const missing = { project_id: "beta", projects: [row("alpha")], executor_inspection: { available_pools: ["pool-a"] }, scheduler_routing: { default_route: "direct_turn" } };
  const env16 = setup({ routing: (url) => (url.indexOf("project=beta") >= 0 && state16.missing ? missing : base("approval_gated")), dispatch: () => ({ turn: { turn_id: "trn-alpha-posts", status: "queued" } }) });
  await settle(); const a = env16.ids; a["voice-blurt-input"].value = "for beta";
  a["mob-route-project"].value = "beta"; a["mob-route-project"].change(); await settle();
  const hookFalse = window.__coopMobileRoutingHook.submit({ prompt: "for beta", mode: "ask" }); await settle();
  out.m16 = { project: a["mob-route-project"].value, route: a["mob-route-route"].value, disabled: a["mob-route-submit"].disabled, voiceDisabled: a["btn-voice-submit-help"].disabled,
    hook: hookFalse, posts: postCount(env16.calls), draft: a["voice-blurt-input"].value, status: a["mob-route-status"].textContent, err: a["mob-route-status"].classList.contains("err") };
  state16.missing = false; a["voice-blurt-input"].value = "alpha task"; a["mob-route-project"].value = "alpha"; a["mob-route-project"].change(); await settle();
  const hookTrue = window.__coopMobileRoutingHook.submit({ mode: "ask" }); await settle();
  out.m16Recovered = { project: a["mob-route-project"].value, disabled: a["mob-route-submit"].disabled, hook: hookTrue, posts: postCount(env16.calls), status: a["mob-route-status"].textContent };
  const env10 = setup({ routing: (url) => (url.indexOf("project=beta") >= 0 ? Promise.reject(new Error("beta-offline")) : base("approval_gated")) });
  await settle(); const b = env10.ids, initial = b["mob-route-status"].textContent;
  const refreshedResult = await window.__coopMobileRoutingHook.refresh("alpha"), refreshed = b["mob-route-status"].textContent;
  b["mob-route-project"].value = "beta"; b["mob-route-project"].change(); await settle();
  const failed = b["mob-route-status"].textContent; b["mob-route-pool"].value = "auto"; b["mob-route-pool"].change(); await settle();
  out.m10 = { initial: initial, refreshed: refreshed, refreshedOk: !!(refreshedResult && refreshedResult.ok), failed: failed, afterPoolEdit: b["mob-route-status"].textContent, afterPoolErr: b["mob-route-status"].classList.contains("err") };
  console.log(JSON.stringify(out));
})().catch((error) => { console.error(error); process.exit(1); });
"""


def _run_node_harness():
    node = shutil.which("node")
    if not node:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        scripts = (("pwa.js", get_mobile_pwa_client_js()), ("routing.js", get_mobile_routing_client_js()),
                   ("voice.js", get_mobile_voice_and_autopair_js()), ("harness.js", _HARNESS_JS))
        for name, text in scripts:
            (base / name).write_text(text, encoding="utf-8")
        done = subprocess.run([node, str(base / "harness.js"), str(base / "pwa.js"), str(base / "routing.js"),
                               str(base / "voice.js")], capture_output=True, text=True, encoding="utf-8")
    if done.returncode:
        raise AssertionError(done.stderr or done.stdout)
    return json.loads(done.stdout)


class S5R12ClosureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.frontend = _run_node_harness()

    def _frontend(self):
        if self.frontend is None:
            self.skipTest("node runtime unavailable")
        return self.frontend

    def test_m16_frontend_missing_target_project_blocks_submit_and_never_falls_back_to_alpha(self):
        result = self._frontend()
        m16, recovered = result["m16"], result["m16Recovered"]
        self.assertEqual(m16["project"], "", m16)
        self.assertEqual(m16["route"], "approval_gated", m16)
        self.assertTrue(m16["disabled"] and m16["voiceDisabled"], m16)
        self.assertIs(m16["hook"], False, m16)
        self.assertEqual(m16["posts"], 0, m16)
        self.assertEqual(m16["draft"], "for beta", m16)
        self.assertIn("未在统一调度器中注册", m16["status"], m16)
        self.assertTrue(m16["err"], m16)
        self.assertEqual(recovered["project"], "alpha", recovered)
        self.assertFalse(recovered["disabled"], recovered)
        self.assertIs(recovered["hook"], True, recovered)
        self.assertEqual(recovered["posts"], 1, recovered)

    def test_m16_backend_rejects_unregistered_hub_project_while_allowing_idempotent_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            registry = base / "registry.json"
            alpha, beta = base / "alpha", base / "beta"
            _make_project(alpha, registry)
            _make_project(beta, registry)
            server, token = make_dashboard_server(alpha, port=0, session_token="tok", registry_path=registry)
            self.addCleanup(server.server_close)
            hub = UnifiedSchedulerHub(alpha, project_entries=[{"project_id": "alpha", "target_root": str(alpha)}])
            server.coop_state["scheduler_hub"] = hub
            body = {"project_id": "beta", "prompt": "beta task", "route": "direct_turn", "mode": "ask",
                    "idempotency_key": "new-beta", "expected_revision": routes.live_revision(beta)}
            with self.assertRaises(SchedulerRoutingError) as caught:
                routes._dispatch_turn(_FakeHandler(server, body, token))
            self.assertEqual((caught.exception.code, caught.exception.status_code), ("project_not_registered_in_hub", 409))
            self.assertEqual(list(iter_active_turns(beta)), [])
            self.assertEqual(list(iter_active_turns(alpha)), [])
            replay = dict(body, idempotency_key="existing-beta")
            actor = {"actor_id": "local-loopback", "role": "owner"}
            plan = routes._dispatch_plan(_FakeHandler(server, replay, token), actor, replay)
            routes._create_turn(
                plan, actor,
                UnifiedSchedulerHub(
                    beta, project_entries=[{"project_id": "beta", "target_root": str(beta)}]),
                _FakeHandler(server, replay, token))
            result = routes._dispatch_turn(_FakeHandler(server, replay, token))
            self.assertEqual((result["ok"], result["deduplicated"], result["turn"]["turn_id"]), (True, True, plan["turn_id"]))
            self.assertEqual(len(list(iter_active_turns(beta))), 1)
            self.assertEqual(list(iter_active_turns(alpha)), [])

    def test_m10_ready_clears_loading_banner_and_mark_edited_preserves_fetch_error(self):
        m10 = self._frontend()["m10"]
        for key in ("initial", "refreshed"):
            self.assertNotIn("正在刷新调度路由…", m10[key], m10)
        self.assertTrue(m10["refreshedOk"], m10)
        self.assertEqual(m10["failed"], "调度路由读取失败：beta-offline", m10)
        self.assertEqual(m10["afterPoolEdit"], "调度路由读取失败：beta-offline", m10)
        self.assertTrue(m10["afterPoolErr"], m10)
        self.assertNotIn("控件已修改", m10["afterPoolEdit"], m10)

    def test_routing_js_semantic_split_and_layer6_catalog(self):
        self.assertEqual(classify_module_name("dashboard_mobile_routing_recovery_js"), "6_doc_governance_and_interfaces")
        result = audit_architecture_catalog_and_imports(ROOT)
        pkg = ROOT / "synodx"
        expected_count = len([p for p in pkg.rglob("*.py") if not any(
            part.startswith(".") or part in {"__pycache__", "dashboard_static"}
            for part in p.relative_to(pkg).parts[:-1])])
        self.assertTrue(result["aligned"], result)
        self.assertEqual(result["total_modules"], expected_count)
        client, recovery = get_mobile_routing_client_js(), get_mobile_routing_recovery_js_fragment()
        self.assertIn(recovery, client)
        for marker in ("function refresh(", "function applyRouting(", "function markEdited(", "__coopMobileRoutingHook"):
            self.assertIn(marker, client)
        for marker in ("function bindRecovery(", "function syncTurns(", "function dispatch(", "function recover("):
            self.assertIn(marker, recovery)
        for name in ("dashboard_mobile_routing_ui.py", "dashboard_mobile_routing_recovery_js.py"):
            self.assertLessEqual(len((ROOT / "synodx" / name).read_text(encoding="utf-8").splitlines()), 170)
        self.assertLessEqual(len(client.replace(recovery, "").splitlines()), 170)
        self.assertLessEqual(len(recovery.splitlines()), 170)


if __name__ == "__main__":
    unittest.main()
