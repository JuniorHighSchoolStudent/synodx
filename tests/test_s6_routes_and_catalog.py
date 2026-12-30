"""S6 Wave 2：架构、Hub 接管、路由并发与 HTTP viewer 脱敏回归。"""
import contextlib, json, tempfile, threading, time, unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from synodx.interfaces.dashboard import dashboard_scheduler_routes as routes
from synodx.orchestration.mobile import mobile_task_turn_approval as approval
from synodx.orchestration.projects import onboarded_project_registry as registry_module
from synodx.orchestration.scheduler import unified_scheduler_hub as hub_module
from synodx.interfaces.governance.arch_layer_catalog import OUTER_INTERFACE_MODULES, audit_architecture_catalog_and_imports, classify_module_name
from synodx.orchestration.sessions.cross_session_messenger import register_session_thread, submit_start_session_intent
from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.orchestration.mobile.mobile_task_turn_isolation import IsolationError, get_active_isolation
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn, resolve_turn_store_dir, update_task_turn
from synodx.orchestration.scheduler.project_fanout_coordinator import build_fanout_proposal
from synodx.storage.fencing.scheduler_instance_lease import LeaseTakeoverBlockedError
from synodx.policy.routing.scheduler_routing_policy import SchedulerRoutingError
from synodx.storage.ledgers.store_session_grants import issue_session_grant
from synodx.orchestration.scheduler.unified_scheduler_hub import UnifiedSchedulerHub
from tests.test_s5_r12_closures import _FakeHandler, _make_project
ROOT, TOKEN = Path(__file__).resolve().parent.parent, "s6-wave2-token"
def _recording_lock(real, label, order):
    @contextlib.contextmanager
    def locked(*args, **kwargs):
        with real(*args, **kwargs):
            order.append(label)
            yield
    return locked
def _blocking_dir_lock(real, entered, release, order):
    @contextlib.contextmanager
    def locked(directory):
        with real(directory):
            order.append("dispatch_dir")
            entered.set()
            if not release.wait(5):
                raise TimeoutError("dispatch lock was not released")
            yield
    return locked
def _capture(results, key, fn, event=None):
    try:
        results[key] = fn()
    except Exception as error:
        results[key] = error
    finally:
        if event is not None:
            event.set()
def _stop_http(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(5)
    if thread.is_alive():
        raise AssertionError("HTTP server thread did not stop")
class S6RoutesAndCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="s6-routes-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
    def _project(self, name="alpha"):
        from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config
        bind_testcase_owner_key(self, self.base)
        root, registry = self.base / name, self.base / "registry.json"
        _make_project(root, registry)
        auth_cfg = write_active_test_config(root, {
            "schema": "project-coop-config/1", "enforce_pool_gates": False, "default_pool_enabled": True,
        }, config_path=root / ".git" / "synodx" / "project-config.json", project_id=root.name)
        registry_module.register_onboarded_project(root.name, root, auth_cfg, "active", 0, registry_path=registry)
        path = root / ".git" / "synodx" / "turn-executors.json"
        rows = json.loads(path.read_text(encoding="utf-8"))
        rows[0].update(model_id="model-a", resolved_model="model-a")
        path.write_text(json.dumps(rows), encoding="utf-8")
        return root, registry
    def _server(self, root, registry):
        server, _token = make_dashboard_server(root, port=0, session_token=TOKEN, registry_path=registry)
        self.addCleanup(server.server_close)
        return server
    def _hub(self, root):
        entry = {"project_id": root.name, "target_root": str(root)}
        return UnifiedSchedulerHub(root, project_entries=[entry])
    def _dispatch_body(self, root, key="dispatch-1", route="direct_turn"):
        return {"project_id": root.name, "prompt": "hello", "route": route, "mode": "work" if route == "approval_gated" else "ask",
                "idempotency_key": key, "expected_revision": routes.live_revision(root)}
    def _clear_body(self, root):
        return {"project_id": root.name, "isolation_id": "iso-1", "attempt_id": "att-1", "expected_revision": 1,
                "idempotency_key": "clear-1", "reason": "test"}
    def _assert_route_error(self, server, body, route, code, status):
        with self.assertRaises(SchedulerRoutingError) as caught:
            route(_FakeHandler(server, body, TOKEN))
        self.assertEqual((caught.exception.code, caught.exception.status_code), (code, status))
    def test_architecture_catalog_has_exact_s6_layers_and_307_modules(self):
        expected = {
            "3_store_fencing_and_wal": ("scheduler_instance_lease", "store_session_grants", "store_project_capability_matrix"),
            "4_pipeline_dag_and_execution": ("mobile_task_turn_approval_session", "mobile_task_bridge_attempts",
                "fanout_confirmation_store", "session_intent_consumer", "project_capability_matrix"),
            "5_watchdog_monitor_and_resources": ("process_tree_stop_proof", "mobile_task_executor_process"),
            "6_doc_governance_and_interfaces": ("dispatch_governance_gate", "dashboard_fanout_intent_routes")}
        for layer, names in expected.items():
            for name in names:
                self.assertEqual(classify_module_name(name), layer, name)
        result = audit_architecture_catalog_and_imports(ROOT)
        pkg = ROOT / "synodx"
        expected_count = len([p for p in pkg.rglob("*.py") if not any(
            part.startswith(".") or part in {"__pycache__", "dashboard_static"}
            for part in p.relative_to(pkg).parts[:-1])])
        self.assertTrue(result["aligned"], result)
        self.assertEqual((result["total_modules"], result["unmapped_modules"], result["dependency_violations"]), (expected_count, [], []))
        self.assertIn("dashboard_fanout_intent_routes", OUTER_INTERFACE_MODULES)
    def test_takeover_blocks_unregistered_launch_and_latches_persist_failure(self):
        root = self.base / "project"
        root.mkdir()
        turn = create_task_turn(root, prompt="launch")
        update_task_turn(root, turn["turn_id"], {"status": "running", "launch_intent_at": time.time(), "process_spawned": None})
        turns, epochs = resolve_turn_store_dir(root), resolve_turn_store_dir(root) / "journal" / "epochs.json"
        before = epochs.read_bytes() if epochs.exists() else None
        hub = self._hub(root)
        with self.assertRaises(LeaseTakeoverBlockedError) as caught:
            hub.takeover_project_lease(root, lambda: {"proven": True})
        self.assertEqual((caught.exception.status_code, caught.exception.reason), (409, "unregistered_launch_intent_unproven"))
        self.assertEqual(epochs.read_bytes() if epochs.exists() else None, before)
        self.assertEqual(get_active_isolation(turns)["reason"], "unregistered_launch_intent_unproven")
        with mock.patch.object(hub_module, "record_worktree_isolation", side_effect=OSError("disk")):
            with self.assertRaises(IsolationError) as failed:
                hub.takeover_project_lease(root, lambda: {"proven": True})
        self.assertEqual((failed.exception.code, failed.exception.status_code), ("worktree_isolation_persist_failed", 500))
        self.assertEqual(hub.status()["projects"][0]["latched_code"], "worktree_isolation_persist_failed")
    def test_registry_rebind_serializes_with_replay_and_rejects_new_dispatch(self):
        alpha, registry = self._project("alpha")
        beta = self.base / "beta"
        _make_project(beta, registry)
        server, body = self._server(alpha, registry), self._dispatch_body(alpha)
        server.coop_state["scheduler_hub"] = self._hub(alpha)
        routes._dispatch_turn(_FakeHandler(server, body, TOKEN))
        order, results = [], {}
        entered, release, rebound = threading.Event(), threading.Event(), threading.Event()
        lock = _blocking_dir_lock(approval.dir_lock, entered, release, order)
        rebind = lambda: registry_module.register_onboarded_project("alpha", beta,
            beta / "coordination" / "project-config.json", "active", 0, registry_path=registry)
        with (mock.patch.object(routes, "registry_file_lock", _recording_lock(
                routes.registry_file_lock, "dispatch_registry", order)), mock.patch.object(
                registry_module, "registry_file_lock", _recording_lock(registry_module.registry_file_lock, "rebind_registry", order)),
                mock.patch.object(approval, "dir_lock", lock)):
            replay = threading.Thread(target=_capture, args=(results, "replay", lambda: routes._dispatch_turn(_FakeHandler(server, body, TOKEN))))
            writer = threading.Thread(target=_capture, args=(results, "rebind", rebind, rebound))
            replay.start()
            self.assertTrue(entered.wait(5))
            writer.start()
            self.assertFalse(rebound.wait(0.1))
            release.set()
            replay.join(5)
            writer.join(5)
        self.assertFalse(replay.is_alive() or writer.is_alive())
        self.assertNotIsInstance(results.get("replay"), Exception)
        self.assertNotIsInstance(results.get("rebind"), Exception)
        self.assertTrue(results["replay"]["deduplicated"])
        self.assertLess(order.index("dispatch_dir"), order.index("rebind_registry"))
        with self.assertRaises(SchedulerRoutingError) as caught:
            routes._dispatch_turn(_FakeHandler(server, self._dispatch_body(beta, "new"), TOKEN))
        self.assertIn((caught.exception.code, caught.exception.status_code), (("project_hub_identity_mismatch", 409), ("project_not_registered_in_hub", 409)))
    def test_routing_payload_tolerates_none_and_malformed_status(self):
        root, registry = self._project()
        server = self._server(root, registry)
        hub = self._hub(root)
        server.coop_state["scheduler_hub"] = hub
        for status in (None, {}, {"projects": None}, {"projects": {}}):
            with self.subTest(status=status), mock.patch.object(hub, "status", return_value=status):
                payload = routes._routing_payload(_FakeHandler(server, {}, TOKEN), None)
                self.assertEqual((payload["schema"], payload["projects"]), ("scheduler-routing/1", []))
    def test_direct_routes_check_hub_availability_then_identity(self):
        root, registry = self._project("alpha")
        beta = self.base / "beta"
        _make_project(beta, registry)
        server = self._server(root, registry)
        cases = ((routes._dispatch_turn, self._dispatch_body(root)),
                 (routes._approve_turn, {"turn_id": "trn-1", "action": "allow_once"}),
                 (routes._clear_isolation, self._clear_body(root)))
        for hub, code, status in ((None, "scheduler_hub_unavailable", 503), (self._hub(beta), "project_hub_identity_mismatch", 409)):
            server.coop_state["scheduler_hub"] = hub
            for route, body in cases:
                self._assert_route_error(server, body, route, "project_not_registered_in_hub" if hub is not None and route is routes._dispatch_turn else code, status)
    def test_allow_session_grant_auto_approves_identical_dispatch(self):
        root, registry = self._project()
        server = self._server(root, registry)
        first = routes._dispatch_turn(_FakeHandler(server, self._dispatch_body(root, "first", "approval_gated"), TOKEN))
        self.assertEqual(first["turn"]["status"], "awaiting_approval")
        approved = routes._approve_turn(_FakeHandler(server, {
            "turn_id": first["turn"]["turn_id"], "action": "allow_session"}, TOKEN))
        self.assertTrue(approved["turn"]["session_grant_id"])
        second = routes._dispatch_turn(_FakeHandler(server, self._dispatch_body(root, "second", "approval_gated"), TOKEN))
        self.assertEqual(second["turn"]["status"], "queued")
    def _start_http(self, root, registry):
        server, _token = make_dashboard_server(root, port=0, session_token=TOKEN, registry_path=registry,
            enable_device_pairing=True, secure_transport=True, device_ledger_path=self.base / "devices.json")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(_stop_http, server, thread)
        self.http = "http://127.0.0.1:%s" % server.server_port
    def _request(self, path, body=None, token=TOKEN, bearer=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        if token is not None:
            headers["X-Synodx-Session-Token"] = token
        if bearer is not None:
            headers["Authorization"] = "Bearer " + bearer
        request = Request(self.http + path, data=data, headers=headers, method="POST" if data is not None else "GET")
        try:
            with urlopen(request, timeout=10) as response:
                return response.status, response.read().decode("utf-8")
        except HTTPError as error:
            return error.code, error.read().decode("utf-8")
    def _pair_viewer(self):
        status, raw = self._request("/api/v1/pair/challenge", {"role": "viewer", "ttl_sec": 60})
        self.assertEqual(status, 200)
        challenge = json.loads(raw)
        body = {"challenge_id": challenge["challenge_id"], "one_time_code": challenge["one_time_code"], "device_label": "viewer"}
        status, raw = self._request("/api/v1/pair/complete", body, token=None)
        self.assertEqual(status, 200)
        return json.loads(raw)["device_token"]
    def _stage(self, root, fanout_id):
        revision = routes.live_revision(root)
        role = {"role_id": "executor", "summary": "slice", "allowed_modes": ["ask", "work"]}
        item = {"project_root": str(root), "prompt": "prompt-secret", "mode": "ask", "assistant_role": role, "expected_revision": revision}
        proposal = build_fanout_proposal(fanout_id=fanout_id, revision=revision, summary_owner="summary-secret", items=[item])
        status, raw = self._request("/api/v1/scheduler/fanout/stage", {"proposal": proposal})
        self.assertEqual(status, 200, raw)
        return json.loads(raw)["staged"]
    def _assert_viewer_payloads(self, viewer):
        specs = (
            ("/api/v1/scheduler/grants", {"schema", "project_id", "active_count", "grants"},
             "grants", {"grant_id", "mode", "status", "expires_at", "remaining_uses"}),
            ("/api/v1/scheduler/fanout/staged", {"schema", "staged_count", "proposals"},
             "proposals", {"fanout_id", "status", "item_count", "expires_at", "created_at"}),
            ("/api/v1/scheduler/intents", {"schema", "pending_count", "intents"},
             "intents", {"intent_id", "project_id", "permission_set", "status", "expires_at"}))
        paths = {str(self.base), str(self.base.resolve()), self.base.as_posix(), self.base.resolve().as_posix()}
        forbidden = {"executor_fingerprint", "approved_pool", "approved_model", "actor_id", "session_id",
                     "consumed_turn_ids", "prompt_summary", "argv", "summary_owner", "pool-secret",
                     "model-secret", "actor-secret", "session-secret", "prompt-secret"}
        forbidden.update(paths)
        forbidden.update(json.dumps(path)[1:-1] for path in paths)
        for path, top_keys, collection, row_keys in specs:
            status, raw = self._request(path, token=None, bearer=viewer)
            payload = json.loads(raw)
            self.assertEqual(status, 200, raw)
            self.assertEqual((set(payload), bool(payload[collection]), set(payload[collection][0])), (top_keys, True, row_keys))
            for secret in forbidden:
                self.assertNotIn(secret, raw, (path, secret))
    def test_http_fanout_intents_grants_and_viewer_redaction(self):
        root, registry = self._project()
        self._start_http(root, registry)
        viewer = self._pair_viewer()
        revision = routes.live_revision(root)
        grant = issue_session_grant(resolve_turn_store_dir(root), project_id=root.name,
            session_id="session-secret", actor_id="actor-secret", mode="ask", approved_pool="pool-secret",
            approved_model="model-secret", executor_fingerprint="fingerprint-secret", required_permission="readonly", revision=revision)
        ledger = root / ".git" / "synodx" / "session-ledger.json"
        register_session_thread(ledger, session_id="session-secret", project_id=root.name,
            context_fingerprint="a" * 64, skill_bindings_digest="b" * 64,
            pool="pool-secret", model="model-secret", permission_set="readonly", revision=revision)
        submit_start_session_intent(ledger, requester_session_id="session-secret", project_id=root.name,
            target_role="worker", permission_set="readonly", prompt_summary="prompt-secret", revision=revision)
        confirmed, cancelled = self._stage(root, "fan-confirm"), self._stage(root, "fan-cancel")
        self._assert_viewer_payloads(viewer)
        status, raw = self._request("/api/v1/scheduler/fanout/confirm", {"fanout_id": confirmed["fanout_id"], "expected_digest": confirmed["proposal_digest"]})
        self.assertEqual((status, json.loads(raw)["staged"]["status"]), (200, "confirmed"))
        status, raw = self._request("/api/v1/scheduler/fanout/cancel", {"fanout_id": cancelled["fanout_id"]})
        self.assertEqual((status, json.loads(raw)["staged"]["status"]), (200, "cancelled"))
        status, raw = self._request("/api/v1/scheduler/intents/consume", {})
        self.assertEqual((status, json.loads(raw)["enqueued"][0]["initial_status"]), (200, "queued"))
        self.assertEqual(self._request("/api/v1/scheduler/grants/revoke", {"grant_id": grant["grant_id"]})[0], 200)
        status, raw = self._request("/api/v1/scheduler/grants/revoke", {"grant_id": "sgr-missing"})
        self.assertEqual((status, json.loads(raw)["error"]), (404, "session_grant_not_found"))
if __name__ == "__main__":
    unittest.main()
