"""Wave 1C-2：多 HEAD 扇出确认/漂移补偿与 S3 意图跨账本消费回归。"""
import contextlib, hashlib, http.client, io, json, socket, tempfile, threading, unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import cli
from synodx.interfaces.dashboard import dashboard_fanout_intent_routes
from synodx.orchestration.scheduler import fanout_confirmation_store
from synodx.orchestration.mobile import mobile_task_turn_store
from synodx.orchestration.projects import onboarded_project_registry
from synodx.orchestration.sessions import session_intent_consumer
from synodx.orchestration.sessions.cross_session_messenger import register_session_thread, submit_start_session_intent
from synodx.interfaces.dashboard.dashboard_server import MAX_JSON_BODY_BYTES, make_dashboard_server
from synodx.policy.lifecycle.device_pairing_policy import complete_device_pairing, create_pairing_challenge
from synodx.orchestration.scheduler.fanout_confirmation_store import confirm_and_submit_fanout, stage_fanout_proposal
from synodx.orchestration.scheduler.project_fanout_coordinator import FanoutCoordinatorError, build_fanout_proposal
from synodx.orchestration.scheduler.project_fanout_service import deterministic_fanout_turn_id
from synodx.orchestration.sessions.session_intent_consumer import IntentConsumerError, _decide_intent, consume_pending_session_intents
from synodx.storage.ledgers.store_fanout_ledger import FanoutLedgerCorruptError, FanoutLedgerLockError, compute_proposal_digest
from synodx.storage.ledgers.store_session_thread_ledger import load_session_ledger, save_session_ledger

def _item(root, **overrides):
    role = {"role_id": "executor", "summary": "跨项目切片", "allowed_modes": ["ask", "work"]}
    item = {"project_root": str(root), "prompt": "执行切片", "mode": "ask", "assistant_role": role}
    return {**item, **overrides}

def _proposal(items, **overrides):
    params = {"fanout_id": "fan-1", "revision": "rev-base", "summary_owner": "coordinator",
              "items": items, "now_ts": 1000.0}
    return build_fanout_proposal(**{**params, **overrides})

def _executor():
    return {"pool": "pool-a", "model_id": "model-a", "resolved_model": "model-a",
            "modes": ["ask", "work"], "argv_template": ["echo"], "stdin_mode": "prompt", "output_mode": "text",
            "timeout_sec": 60, "idle_timeout_sec": 30, "liveness_mode": "wall_only", "graceful_stop_sec": 3,
            "declared_readonly": False, "cwd_override": None}

class _Hub:
    def __init__(self, projects=()):
        self.projects, self.waked, self.cancelled = list(projects), [], []
    def status(self, root=None):
        return {"projects": self.projects}
    def wake_project(self, root):
        self.waked.append(str(Path(root).resolve()))
    def cancel_turn(self, root, turn_id, reason="cancelled_by_user"):
        self.cancelled.append((str(Path(root).resolve()), turn_id, reason))
        return {"turn_id": turn_id, "cancel_requested": True}

class FanoutWave1C2Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.alpha, self.beta = base / "alpha", base / "beta"
        self.alpha.mkdir()
        self.beta.mkdir()
        self.rev_a, self.rev_b = "a" * 40, "b" * 40
        self.assertNotEqual(self.rev_a, self.rev_b)
        self.revs = {self.alpha.resolve(): self.rev_a, self.beta.resolve(): self.rev_b}
        self.ledger_dir = base / "state"
        self.ledger = self.ledger_dir / "fanout-ledger.json"
    def _live(self, root):
        return self.revs.get(Path(root).resolve())
    def _stage(self, proposal):
        return stage_fanout_proposal(self.ledger_dir, proposal, live_revision_fn=self._live, now_ts=1000)
    def _confirm(self, record, *, hub=None):
        return confirm_and_submit_fanout(
            self.ledger_dir, fanout_id=record["fanout_id"], actor_id="owner-1",
            actor_role="owner", expected_digest=record["proposal_digest"],
            ledger_path=self.ledger, live_revision_fn=self._live, hub=hub, now_ts=1001)
    def _saved(self, fanout_id="fan-drift"):
        raw = (self.ledger_dir / "confirmations" / "state.json").read_text(encoding="utf-8")
        return json.loads(raw)["staged"][fanout_id]
    def _seed_turn(self, root, item_id, status, paused=False, fanout_id="fan-drift"):
        turn_id = deterministic_fanout_turn_id(fanout_id, item_id)
        initial = status if status in ("queued", "awaiting_approval") else "queued"
        mobile_task_turn_store.create_task_turn(root, prompt=item_id, mode="ask", turn_id=turn_id, initial_status=initial, now_ts=1.0)
        patch = ({"paused_deferred": True} if paused else {}) | ({} if status in ("queued", "awaiting_approval") else {"status": status})
        if patch:
            mobile_task_turn_store.update_task_turn(root, turn_id, patch, now_ts=1.0)
        return turn_id
    def _drift_proposal(self, specs):
        return _proposal([_item(root, item_id=iid, expected_revision=rev) for root, iid, rev in specs], fanout_id="fan-drift")
    def _outcomes(self, saved):
        return {r["item_id"]: r["compensation_status"] for r in saved["compensation_outcomes"]}
    def _assert_cancelled(self, root, turn_id):
        turn = mobile_task_turn_store.get_task_turn(root, turn_id)
        self.assertEqual((turn["status"], turn["cancel_requested"], turn["error_code"]),
                         ("cancelled", True, "fanout_aborted_revision_drift"))
    def test_stage_confirm_binds_distinct_heads_with_zero_staged_turns(self):
        proposal = _proposal([_item(self.alpha, expected_revision=self.rev_a),
                              _item(self.beta, expected_revision=self.rev_b)])
        record = self._stage(proposal)
        self.assertEqual(record["status"], "awaiting_confirmation")
        self.assertEqual([mobile_task_turn_store.list_task_turns(root) for root in (self.alpha, self.beta)], [[], []])
        confirmed = self._confirm(record)
        self.assertEqual((confirmed["status"], len(confirmed["turn_mappings"])), ("confirmed", 2))
        alpha_turn = mobile_task_turn_store.list_task_turns(self.alpha)[0]
        beta_turn = mobile_task_turn_store.list_task_turns(self.beta)[0]
        self.assertEqual((alpha_turn["revision"], beta_turn["revision"]), (self.rev_a, self.rev_b))
    def test_s2_legacy_proposal_digest_is_byte_stable(self):
        proposal = _proposal([_item(self.alpha)])
        self.assertNotIn("expected_revision", proposal["items"][0])
        body = {k: proposal[k] for k in ("fanout_id", "revision", "summary_owner", "items")}
        expected = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        self.assertEqual(compute_proposal_digest(proposal), expected)
    def test_drift_compensates_all_active_states_with_hub(self):
        specs = [(self.alpha, "i-q", self.rev_a), (self.alpha, "i-p", self.rev_a),
                 (self.beta, "i-a", self.rev_b), (self.beta, "i-r", self.rev_b)]
        record = self._stage(self._drift_proposal(specs))
        ids = [self._seed_turn(self.alpha, "i-q", "queued"), self._seed_turn(self.alpha, "i-p", "queued", paused=True),
               self._seed_turn(self.beta, "i-a", "awaiting_approval"), self._seed_turn(self.beta, "i-r", "running")]
        hub = _Hub()
        self.revs[self.beta.resolve()] = "c" * 40
        with self.assertRaises(FanoutCoordinatorError) as caught:
            self._confirm(record, hub=hub)
        self.assertEqual(caught.exception.code, "fanout_item_revision_conflict")
        for root, turn_id in ((self.alpha, ids[0]), (self.alpha, ids[1]), (self.beta, ids[2])):
            self._assert_cancelled(root, turn_id)
        running = mobile_task_turn_store.get_task_turn(self.beta, ids[3])
        self.assertEqual((running["status"], running["cancel_requested"]), ("running", True))
        self.assertEqual(hub.cancelled, [(str(self.beta.resolve()), ids[3], "fanout_aborted_revision_drift")])
        saved = self._saved()
        self.assertEqual((saved["status"], set(saved["compensated_turn_ids"])), ("aborted_drift_partial_running", set(ids)))
        self.assertEqual(self._outcomes(saved), {"i-q": "cancelled", "i-p": "cancelled",
                                                 "i-a": "cancelled", "i-r": "cancel_requested_running"})
    def test_drift_without_hub_marks_running_partial_and_no_hub_outcome(self):
        specs = [(self.alpha, "i-q", self.rev_a), (self.beta, "i-r", self.rev_b)]
        record = self._stage(self._drift_proposal(specs))
        queued_id, running_id = self._seed_turn(self.alpha, "i-q", "queued"), self._seed_turn(self.beta, "i-r", "running")
        self.revs[self.alpha.resolve()] = "d" * 40
        with self.assertRaises(FanoutCoordinatorError) as caught:
            self._confirm(record, hub=None)
        self.assertEqual(caught.exception.code, "fanout_item_revision_conflict")
        self._assert_cancelled(self.alpha, queued_id)
        self.assertTrue(mobile_task_turn_store.get_task_turn(self.beta, running_id)["cancel_requested"])
        saved = self._saved()
        self.assertEqual((saved["status"], set(saved["compensated_turn_ids"])), ("aborted_drift_partial_running", {queued_id, running_id}))
        self.assertEqual(self._outcomes(saved), {"i-q": "cancelled", "i-r": "cancel_requested_running_no_hub"})
    def test_drift_without_running_persists_compensated_state(self):
        specs = [(self.alpha, "i-q", self.rev_a), (self.alpha, "i-p", self.rev_a), (self.beta, "i-a", self.rev_b)]
        record = self._stage(self._drift_proposal(specs))
        ids = [self._seed_turn(self.alpha, "i-q", "queued"), self._seed_turn(self.alpha, "i-p", "queued", paused=True),
               self._seed_turn(self.beta, "i-a", "awaiting_approval")]
        self.revs[self.alpha.resolve()] = "e" * 40
        with self.assertRaises(FanoutCoordinatorError) as caught:
            self._confirm(record, hub=_Hub())
        self.assertEqual(caught.exception.code, "fanout_item_revision_conflict")
        for root, turn_id in ((self.alpha, ids[0]), (self.alpha, ids[1]), (self.beta, ids[2])):
            self._assert_cancelled(root, turn_id)
        saved = self._saved()
        self.assertEqual((saved["status"], set(saved["compensated_turn_ids"])), ("aborted_drift_compensated", set(ids)))

class IntentConsumerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "project"
        self.root.mkdir()
        self.ledger = Path(tmp.name) / "sessions.json"
        self.revision = "r" * 40
        register_session_thread(self.ledger, session_id="s-a", project_id="p1", pool="pool-a",
            context_fingerprint="a" * 64, skill_bindings_digest="b" * 64,
            model="model-a", permission_set="full_write", revision=self.revision, now_ts=1)
        self.hub = _Hub([{"project_id": "p1", "project_root": str(self.root.resolve())}])
    def _submit(self, permission_set, *, now_ts=100, ttl_seconds=10):
        return submit_start_session_intent(self.ledger, requester_session_id="s-a",
            project_id="p1", target_role="worker", permission_set=permission_set,
            prompt_summary="执行切片", revision=self.revision, now_ts=now_ts, ttl_seconds=ttl_seconds)
    def _resolve(self, project_id):
        return {"project_root": self.root, "effective_config": {}} if project_id == "p1" else None
    def _live(self, _root):
        return self.revision
    def _consume(self, *, hub="default", now_ts=105, selector=None):
        actual = self.hub if hub == "default" else hub
        return consume_pending_session_intents(self.ledger, project_resolver=self._resolve,
            live_revision_fn=self._live, hub=actual, now_ts=now_ts, executor_selector=selector)
    def _inject_intent(self, intent_id, permission_set):
        ledger = load_session_ledger(self.ledger)
        ledger["intents"].append({"intent_id": intent_id, "intent_digest": "digest-" + intent_id,
            "requester_session_id": "s-a", "project_id": "p1", "permission_set": permission_set,
            "status": "pending_scheduler", "prompt_summary": "go", "revision": self.revision,
            "created_at": 100, "expires_at": 999, "ttl_seconds": 10})
        save_session_ledger(self.ledger, ledger)
    def test_readonly_intent_enqueues_ask_queued_turn_and_wakes_hub(self):
        intent = self._submit("readonly")
        result = self._consume()
        self.assertEqual(result["schema"], "session-intent-consume/1")
        row = result["enqueued"][0]
        self.assertEqual((row["intent_id"], row["initial_status"], row["deduplicated"]),
                         (intent["intent_id"], "queued", False))
        stored = load_session_ledger(self.ledger)["intents"][0]
        self.assertEqual((stored["status"], stored["scheduler_decided"], stored["process_spawned"]),
                         ("enqueued", True, False))
        turn = mobile_task_turn_store.get_task_turn(self.root, stored["enqueued_turn_id"])
        self.assertEqual((turn["mode"], turn["required_permission"], turn["status"], turn["approval_required"]),
                         ("ask", "readonly", "queued", False))
        self.assertEqual(self.hub.waked, [str(self.root.resolve())])
    def test_work_intents_build_full_approval_binding_without_wake(self):
        workspace, network = self._submit("workspace_write"), self._submit("network_write")
        result = self._consume(selector=lambda root, *, mode, effective_config: _executor())
        self.assertEqual([row["initial_status"] for row in result["enqueued"]],
                         ["awaiting_approval", "awaiting_approval"])
        stored = {row["intent_id"]: row for row in load_session_ledger(self.ledger)["intents"]}
        required = {"revision", "approved_pool", "approved_model", "required_permission",
                    "executor_fingerprint", "frozen_prompt_sha256", "command_digest",
                    "approval_expires_at", "approval_digest"}
        for intent, perm in ((workspace, "workspace_write"), (network, "network_write")):
            turn = mobile_task_turn_store.get_task_turn(self.root, stored[intent["intent_id"]]["enqueued_turn_id"])
            self.assertEqual((turn["mode"], turn["status"], turn["required_permission"], turn["approval_required"]),
                             ("work", "awaiting_approval", perm, True))
            self.assertTrue(required <= set(turn))
            self.assertEqual((turn["approved_pool"], turn["approved_model"]), ("pool-a", "model-a"))
            self.assertEqual(len(turn["approval_digest"]), 64)
        self.assertEqual(self.hub.waked, [])
    def test_unsupported_permission_rejects_full_write_and_unknown(self):
        self._inject_intent("i-full", "full_write")
        result = self._consume()
        self.assertEqual(result["rejected"], [{"intent_id": "i-full", "reason": "unsupported_permission_set"}])
        stored = load_session_ledger(self.ledger)["intents"][0]
        self.assertEqual((stored["status"], stored["decision_reason"], stored["scheduler_decided"]),
                         ("rejected", "unsupported_permission_set", True))
        self.assertEqual(mobile_task_turn_store.list_task_turns(self.root), [])
        unknown = _decide_intent({"intent_id": "i-unknown", "intent_digest": "d", "permission_set": "root"},
            project_resolver=None, live_revision_fn=None, hub=None, selector=None, stamp=1, state_dir=None)
        self.assertEqual((unknown["action"], unknown["reason"]), ("rejected", "unsupported_permission_set"))
    def test_expired_intent_is_converged_before_decision(self):
        intent = self._submit("readonly", now_ts=100, ttl_seconds=10)
        result = self._consume(now_ts=111)
        self.assertEqual(result["expired"], [{"intent_id": intent["intent_id"], "status": "expired"}])
        self.assertEqual((result["enqueued"], result["rejected"]), ([], []))
        stored = load_session_ledger(self.ledger)["intents"][0]
        self.assertEqual((stored["status"], stored["scheduler_decided"], stored["decided_at"]), ("expired", True, 111))
        self.assertEqual(mobile_task_turn_store.list_task_turns(self.root), [])
    def test_crash_before_commit_retries_idempotently_without_duplicate_turn(self):
        self._submit("readonly")
        with mock.patch.object(session_intent_consumer, "_commit_decisions", lambda *a, **k: None):
            first = self._consume()
        # R12 REVIEW-1-R1-1: uncommitted staged turns are NOT reported enqueued or woken.
        self.assertEqual(first["enqueued"], [])
        self.assertEqual(len(self.hub.waked), 0)
        self.assertEqual(load_session_ledger(self.ledger)["intents"][0]["status"], "pending_scheduler")
        turn_id = mobile_task_turn_store.list_task_turns(self.root)[0]["turn_id"]
        second = self._consume()
        self.assertTrue(second["enqueued"][0]["deduplicated"])
        self.assertEqual(second["enqueued"][0]["turn_id"], turn_id)
        self.assertEqual(len(mobile_task_turn_store.list_task_turns(self.root)), 1)
        self.assertEqual(len(self.hub.waked), 1)
        self.assertEqual(load_session_ledger(self.ledger)["intents"][0]["status"], "enqueued")
    def test_no_hub_fails_closed_and_cli_consume_intents_exits_1(self):
        self._submit("readonly")
        before = self.ledger.read_bytes()
        with self.assertRaises(IntentConsumerError) as caught:
            self._consume(hub=None)
        self.assertEqual((caught.exception.code, caught.exception.status_code), ("scheduler_hub_unavailable", 503))
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertEqual(mobile_task_turn_store.list_task_turns(self.root), [])
        output = io.StringIO()
        args = cli.parser().parse_args(["session", "consume-intents", "--ledger", str(self.ledger), "--project", str(self.root)])
        with contextlib.redirect_stdout(output):
            code = cli.execute(args)
        body = json.loads(output.getvalue())
        self.assertEqual((code, body["schema"], body["code"], body["status_code"]),
                         (1, "session-cli-error/1", "scheduler_hub_unavailable", 503))
        self.assertEqual(self.ledger.read_bytes(), before)


def _http_request(port, method, path, *, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8")
        return resp.status, json.loads(data) if data else None
    finally:
        conn.close()


def _raw_http_exchange(port, payload: bytes, *, half_close: bool = False) -> tuple[int, dict]:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.settimeout(5)
        try:
            sock.sendall(payload)
            if half_close:
                sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        chunks = []
        while True:
            try:
                part = sock.recv(4096)
            except OSError:
                break
            if not part:
                break
            chunks.append(part)
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    status = int(head.split(b"\r\n", 1)[0].split()[1])
    return status, json.loads(body.decode("utf-8"))


def _chunked_frame(data: bytes, chunk_size: int = 16) -> bytes:
    out = bytearray()
    for offset in range(0, len(data), chunk_size):
        piece = data[offset:offset + chunk_size]
        out.extend(f"{len(piece):x}\r\n".encode("ascii"))
        out.extend(piece)
        out.extend(b"\r\n")
    out.extend(b"0\r\n\r\n")
    return bytes(out)


def _pair_role_token(ledger_path: Path, role: str) -> str:
    challenge = create_pairing_challenge(
        ledger_path, role=role, endpoint_url="http://127.0.0.1:8765", ttl_sec=120)
    paired = complete_device_pairing(
        ledger_path, challenge_id=challenge["challenge_id"],
        one_time_code=challenge["one_time_code"], device_label=f"dev-{role}")
    return paired["device_token"]


class _DashboardRouteBase(unittest.TestCase):
    enable_pairing = False

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.alpha = self.base / "alpha"
        self.beta = self.base / "beta"
        self.alpha.mkdir()
        self.beta.mkdir()
        self.registry_path = self.base / "registry.json"
        self.device_ledger = self.base / "devices.json"
        onboarded_project_registry.register_onboarded_project(
            "alpha", self.alpha, self.alpha / ".synodx" / "project.json",
            "active", registry_path=self.registry_path)
        onboarded_project_registry.register_onboarded_project(
            "beta", self.beta, self.beta / ".synodx" / "project.json",
            "active", registry_path=self.registry_path)
        self.server, self.session_token = make_dashboard_server(
            self.alpha, port=0, registry_path=self.registry_path,
            enable_device_pairing=self.enable_pairing,
            device_ledger_path=self.device_ledger)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


class FanoutIntentRouteAuthTests(_DashboardRouteBase):
    enable_pairing = True

    def test_pairing_rejects_unauth_invalid_viewer_operator_before_params_or_ports(self):
        viewer_tok = _pair_role_token(self.device_ledger, "viewer")
        operator_tok = _pair_role_token(self.device_ledger, "operator")
        owner_tok = _pair_role_token(self.device_ledger, "owner")
        fanout_spy = mock.Mock(side_effect=AssertionError("must not call fanout domain"))
        intent_spy = mock.Mock(side_effect=AssertionError("must not call intent domain"))
        bad_headers = [
            {},
            {"Authorization": "Bearer invalid-token"},
            {"Authorization": f"Bearer {viewer_tok}"},
            {"Authorization": f"Bearer {operator_tok}"},
        ]
        with mock.patch.object(fanout_confirmation_store, "query_fanout_result", fanout_spy, create=True), \
             mock.patch.object(session_intent_consumer, "consume_one_session_intent", intent_spy, create=True):
            for hdrs in bad_headers:
                status, body = _http_request(
                    self.port, "GET", "/api/v1/scheduler/fanout/result?project=bad", headers=hdrs)
                self.assertEqual((status, body), (403, {"ok": False, "error": "owner_required"}))
                status, body = _http_request(
                    self.port, "POST", "/api/v1/scheduler/intents/consume-one?x=1",
                    body={"bad": 1}, headers=hdrs)
                self.assertEqual((status, body), (403, {"ok": False, "error": "owner_required"}))
        self.assertEqual((fanout_spy.call_count, intent_spy.call_count), (0, 0))
        # Also verify non-owner + missing port still yields 403 owner_required (not 503).
        with mock.patch.object(fanout_confirmation_store, "query_fanout_result", None, create=True), \
             mock.patch.object(session_intent_consumer, "consume_one_session_intent", None, create=True):
            for hdrs in bad_headers:
                status, body = _http_request(
                    self.port, "GET", "/api/v1/scheduler/fanout/result?fanout_id=f1&expected_digest=d1",
                    headers=hdrs)
                self.assertEqual((status, body), (403, {"ok": False, "error": "owner_required"}))
                status, body = _http_request(
                    self.port, "POST", "/api/v1/scheduler/intents/consume-one",
                    body={"project_id": "alpha", "requester_session_id": "s1",
                          "intent_id": "i1", "intent_digest": "d1"}, headers=hdrs)
                self.assertEqual((status, body), (403, {"ok": False, "error": "owner_required"}))
            # Owner passes Step 1 and hits Step 3 (missing port -> 503).
            status, body = _http_request(
                self.port, "GET", "/api/v1/scheduler/fanout/result?fanout_id=f1&expected_digest=d1",
                headers={"Authorization": f"Bearer {owner_tok}"})
            self.assertEqual((status, body), (503, {"ok": False, "error": "service_unavailable"}))


class FanoutResultRouteTests(_DashboardRouteBase):
    enable_pairing = False

    def test_owner_invalid_queries_rejected_before_port_check(self):
        bad_paths = [
            "/api/v1/scheduler/fanout/result",
            "/api/v1/scheduler/fanout/result?fanout_id=f1",
            "/api/v1/scheduler/fanout/result?expected_digest=d1",
            "/api/v1/scheduler/fanout/result?fanout_id=&expected_digest=d1",
            "/api/v1/scheduler/fanout/result?fanout_id=f1&expected_digest=%20%20",
            "/api/v1/scheduler/fanout/result?fanout_id=f1&fanout_id=f1&expected_digest=d1",
            "/api/v1/scheduler/fanout/result?fanout_id=f1&expected_digest=d1&project=",
            "/api/v1/scheduler/fanout/result?fanout_id=f1&expected_digest=d1&project=alpha",
            "/api/v1/scheduler/fanout/result?fanout_id=f1&expected_digest=d1&role=owner",
            "/api/v1/scheduler/fanout/result?fanout_id=f1&expected_digest=d1&path=/tmp",
            "/api/v1/scheduler/fanout/result?fanout_id=f1&expected_digest=d1&dangling",
        ]
        spy = mock.Mock(side_effect=AssertionError("domain must not be called"))
        with mock.patch.object(fanout_confirmation_store, "query_fanout_result", spy, create=True):
            for path in bad_paths:
                status, body = _http_request(self.port, "GET", path)
                self.assertEqual(status, 400, msg=f"path={path}")
                self.assertFalse(body.get("ok"), msg=f"path={path}")
                self.assertIn(body.get("error"), ("invalid_request", "invalid_fanout_id", "invalid_expected_digest"))
        self.assertEqual(spy.call_count, 0)

    def test_missing_port_returns_503_and_does_not_block_consume_one_stub(self):
        stub = mock.Mock(return_value={
            "schema": "session-intent-decision/1", "intent_id": "i1",
            "status": "enqueued", "turn_id": "trn-1"})
        with mock.patch.object(fanout_confirmation_store, "query_fanout_result", None, create=True):
            status, body = _http_request(
                self.port, "GET", "/api/v1/scheduler/fanout/result?fanout_id=f1&expected_digest=d1")
            self.assertEqual((status, body), (503, {"ok": False, "error": "service_unavailable"}))
            with mock.patch.object(session_intent_consumer, "consume_one_session_intent", stub, create=True):
                p_status, p_body = _http_request(
                    self.port, "POST", "/api/v1/scheduler/intents/consume-one",
                    body={"project_id": "alpha", "requester_session_id": "s1",
                          "intent_id": "i1", "intent_digest": "d1"})
        self.assertEqual(p_status, 200)
        self.assertEqual(p_body["schema"], "session-intent-decision/1")

    def test_whitelist_filtering_and_no_hub_dependency(self):
        self.server.coop_state["scheduler_hub"] = None
        seen = {}

        def _stub(ledger_dir, *, fanout_id, expected_digest, actor_role, resolve_visible_project, now_ts=None):
            seen["args"] = (ledger_dir, fanout_id, expected_digest, actor_role, now_ts)
            seen["alpha"] = resolve_visible_project(self.alpha.resolve().as_posix())
            seen["missing"] = resolve_visible_project((self.base / "unregistered").as_posix())
            return {
                "schema": "fanout-result/1",
                "fanout_id": fanout_id,
                "proposal_digest": expected_digest,
                "confirmation": "confirmed",
                "confirmed_success": False,
                "items": [
                    {"item_id": "i-1", "status": "completed", "project_id": "alpha",
                     "turn_id": "trn-1", "prompt": "SECRET_PROMPT", "canonical_root": str(self.alpha)},
                    {"item_id": "i-2", "status": "awaiting_approval", "project_id": "beta",
                     "turn_id": "trn-2", "compensation_status": "cancelled",
                     "error_code": "turn_create_failed", "raw_exception": "C:\\secret"},
                ],
                "eligible_to_repreview": [],
                "extra_secret": "must_strip",
            }

        with mock.patch.object(fanout_confirmation_store, "query_fanout_result", _stub, create=True):
            status, body = _http_request(
                self.port, "GET", "/api/v1/scheduler/fanout/result?fanout_id=fan-1&expected_digest=dig-1")
        self.assertEqual(status, 200)
        self.assertEqual(set(body.keys()), {
            "schema", "fanout_id", "proposal_digest", "confirmation",
            "confirmed_success", "items", "eligible_to_repreview"})
        self.assertEqual(seen["args"][1:4], ("fan-1", "dig-1", "owner"))
        self.assertEqual(seen["alpha"]["project_id"], "alpha")
        self.assertEqual(Path(seen["alpha"]["project_root"]).resolve(), self.alpha.resolve())
        self.assertIsNone(seen["missing"])
        self.assertNotIn("prompt", body["items"][0])
        self.assertNotIn("canonical_root", body["items"][0])
        self.assertNotIn("raw_exception", body["items"][1])
        self.assertEqual(body["items"][1]["status"], "awaiting_approval")
        self.assertEqual(body["eligible_to_repreview"], [])

    def test_resolver_ambiguity_and_reverify_and_error_mappings(self):
        dup_entries = [
            {"project_id": "a1", "target_root": str(self.alpha.resolve()), "config_path": ""},
            {"project_id": "a2", "target_root": str(self.alpha.resolve()), "config_path": ""},
        ]

        def _ambiguous_stub(ledger_dir, *, fanout_id, expected_digest, actor_role, resolve_visible_project, now_ts=None):
            resolve_visible_project(self.alpha.resolve().as_posix())
            return {}

        with mock.patch.object(dashboard_fanout_intent_routes, "list_registered_projects", return_value=dup_entries), \
             mock.patch.object(fanout_confirmation_store, "query_fanout_result", _ambiguous_stub, create=True):
            status, body = _http_request(
                self.port, "GET", "/api/v1/scheduler/fanout/result?fanout_id=f1&expected_digest=d1")
        self.assertEqual((status, body), (404, {"ok": False, "error": "fanout_staged_not_found"}))

        cases = [
            (FanoutCoordinatorError("owner_required"), 403, "owner_required"),
            (FanoutCoordinatorError("invalid_fanout_id"), 400, "invalid_fanout_id"),
            (FanoutCoordinatorError("invalid_expected_digest"), 400, "invalid_expected_digest"),
            (FanoutCoordinatorError("fanout_staged_not_found"), 404, "fanout_staged_not_found"),
            (FanoutCoordinatorError("fanout_project_ambiguous"), 404, "fanout_staged_not_found"),
            (FanoutCoordinatorError("fanout_digest_mismatch"), 409, "fanout_digest_mismatch"),
            (FanoutCoordinatorError("fanout_state_changed"), 409, "fanout_state_changed"),
            (FanoutLedgerCorruptError("D:\\secret\\ledger.json"), 503, "fanout_ledger_corrupt"),
            (FanoutLedgerLockError("D:\\secret\\lock"), 503, "fanout_ledger_lock_failed"),
            (FanoutCoordinatorError("unlisted_internal"), 503, "service_unavailable"),
            (OSError("C:\\private\\boom"), 503, "service_unavailable"),
        ]
        for err, exp_status, exp_code in cases:
            with mock.patch.object(fanout_confirmation_store, "query_fanout_result", side_effect=err, create=True):
                status, body = _http_request(
                    self.port, "GET", "/api/v1/scheduler/fanout/result?fanout_id=f1&expected_digest=d1")
            self.assertEqual((status, body), (exp_status, {"ok": False, "error": exp_code}))

    def test_resolver_reverify_on_second_call_reflects_live_registry(self):
        def _reverify_stub(ledger_dir, *, fanout_id, expected_digest, actor_role, resolve_visible_project, now_ts=None):
            first = resolve_visible_project(self.beta.resolve().as_posix())
            self.assertIsNotNone(first)
            self.assertEqual(first["project_id"], "beta")
            # Remove beta from registry before final re-verification.
            self.registry_path.write_text(
                json.dumps({"schema": "onboarded-projects-registry/1", "projects": {}}),
                encoding="utf-8")
            second = resolve_visible_project(self.beta.resolve().as_posix())
            if second is None:
                raise FanoutCoordinatorError("fanout_staged_not_found")
            return {}

        with mock.patch.object(fanout_confirmation_store, "query_fanout_result", _reverify_stub, create=True):
            status, body = _http_request(
                self.port, "GET", "/api/v1/scheduler/fanout/result?fanout_id=f1&expected_digest=d1")
        self.assertEqual((status, body), (404, {"ok": False, "error": "fanout_staged_not_found"}))

    def test_invalid_stub_payload_fails_closed_503(self):
        bad_payloads = [
            {"schema": "wrong/1", "fanout_id": "f1", "proposal_digest": "d1",
             "confirmation": "confirmed", "confirmed_success": True, "items": [], "eligible_to_repreview": []},
            {"schema": "fanout-result/1", "fanout_id": "f1", "proposal_digest": "d1",
             "confirmation": "confirmed", "confirmed_success": "yes", "items": [], "eligible_to_repreview": []},
            {"schema": "fanout-result/1", "fanout_id": "f1", "proposal_digest": "d1",
             "confirmation": ["confirmed"], "confirmed_success": True, "items": [], "eligible_to_repreview": []},
            {"schema": "fanout-result/1", "fanout_id": "f1", "proposal_digest": "d1",
             "confirmation": {"v": "confirmed"}, "confirmed_success": True, "items": [], "eligible_to_repreview": []},
            {"schema": "fanout-result/1", "fanout_id": "f1", "proposal_digest": "d1",
             "confirmation": "confirmed", "confirmed_success": False,
             "items": [{"item_id": "i1", "status": ["failed"]}], "eligible_to_repreview": []},
            {"schema": "fanout-result/1", "fanout_id": "f1", "proposal_digest": "d1",
             "confirmation": "confirmed", "confirmed_success": False,
             "items": [{"item_id": "i1", "status": {"s": "failed"}}], "eligible_to_repreview": []},
            {"schema": "fanout-result/1", "fanout_id": "f1", "proposal_digest": "d1",
             "confirmation": "confirmed", "confirmed_success": False,
             "items": [{"item_id": "i1", "status": "failed", "compensation_status": ["cancelled"]}],
             "eligible_to_repreview": ["i1"]},
            {"schema": "fanout-result/1", "fanout_id": "f1", "proposal_digest": "d1",
             "confirmation": "confirmed", "confirmed_success": False,
             "items": [{"item_id": "i1", "status": "failed", "compensation_status": {"c": "cancelled"}}],
             "eligible_to_repreview": ["i1"]},
            {"schema": "fanout-result/1", "fanout_id": "f1", "proposal_digest": "d1",
             "confirmation": "confirmed", "confirmed_success": False,
             "items": [{"item_id": "i1", "status": "failed", "error_code": ["err"]}],
             "eligible_to_repreview": ["i1"]},
            {"schema": "fanout-result/1", "fanout_id": "f1", "proposal_digest": "d1",
             "confirmation": "confirmed", "confirmed_success": False,
             "items": [{"item_id": "i1", "status": "failed", "error_code": "C:\\Windows\\secret"}],
             "eligible_to_repreview": ["i1"]},
        ]
        for payload in bad_payloads:
            with mock.patch.object(fanout_confirmation_store, "query_fanout_result", return_value=payload, create=True):
                status, body = _http_request(
                    self.port, "GET", "/api/v1/scheduler/fanout/result?fanout_id=f1&expected_digest=d1")
            self.assertEqual((status, body), (503, {"ok": False, "error": "service_unavailable"}))


class IntentConsumeOneRouteTests(_DashboardRouteBase):
    enable_pairing = False

    def _valid_body(self):
        return {
            "project_id": "alpha", "requester_session_id": "s-1",
            "intent_id": "i-1", "intent_digest": "d-1",
        }

    def test_missing_port_returns_503_and_never_calls_batch_consumer(self):
        batch_spy = mock.Mock(side_effect=AssertionError("must never call batch consume"))
        with mock.patch.object(session_intent_consumer, "consume_one_session_intent", None, create=True), \
             mock.patch.object(dashboard_fanout_intent_routes, "consume_pending_session_intents", batch_spy):
            status, body = _http_request(
                self.port, "POST", "/api/v1/scheduler/intents/consume-one", body=self._valid_body())
        self.assertEqual((status, body), (503, {"ok": False, "error": "service_unavailable"}))
        self.assertEqual(batch_spy.call_count, 0)

    def test_real_single_consumer_returns_not_found_for_missing_intent(self):
        self.assertTrue(callable(getattr(session_intent_consumer, "consume_one_session_intent", None)))
        status, body = _http_request(
            self.port, "POST", "/api/v1/scheduler/intents/consume-one", body=self._valid_body())
        self.assertEqual((status, body), (404, {"ok": False, "error": "intent_not_found"}))

    def test_invalid_query_params_and_duplicate_keys_rejected(self):
        spy = mock.Mock(side_effect=AssertionError("domain must not be called"))
        with mock.patch.object(session_intent_consumer, "consume_one_session_intent", spy, create=True):
            for path in ("/api/v1/scheduler/intents/consume-one?project=alpha",
                         "/api/v1/scheduler/intents/consume-one?"):
                status, body = _http_request(self.port, "POST", path, body=self._valid_body())
                self.assertEqual((status, body), (400, {"ok": False, "error": "invalid_request"}))
            bad_bodies = [
                b"not-json",
                b"[]",
                b'{"project_id":"alpha","project_id":"beta","requester_session_id":"s1","intent_id":"i1","intent_digest":"d1"}',
                json.dumps({"project_id": "alpha", "requester_session_id": "s1", "intent_id": "i1"}).encode(),
                json.dumps({**self._valid_body(), "extra": "x"}).encode(),
                json.dumps({**self._valid_body(), "intent_id": "   "}).encode(),
                json.dumps({**self._valid_body(), "intent_digest": 123}).encode(),
            ]
            for raw in bad_bodies:
                status, body = _http_request(
                    self.port, "POST", "/api/v1/scheduler/intents/consume-one", body=raw)
                self.assertEqual((status, body), (400, {"ok": False, "error": "invalid_request"}))
            dup_raw = (b'{"project_id":"alpha","project_id":"alpha",'
                       b'"requester_session_id":"s1","intent_id":"i1","intent_digest":"d1"}')
            req = (b"POST /api/v1/scheduler/intents/consume-one HTTP/1.1\r\n"
                   b"Host: 127.0.0.1\r\nTransfer-Encoding: chunked\r\n\r\n" + _chunked_frame(dup_raw))
            status, body = _raw_http_exchange(self.port, req)
            self.assertEqual((status, body), (400, {"ok": False, "error": "invalid_request"}))
        self.assertEqual(spy.call_count, 0)

    def test_transport_411_and_413_envelope_drain_and_half_close(self):
        from synodx.interfaces.dashboard.dashboard_server import _DashboardHandler

        class _ConnProxy:
            def __init__(self, inner):
                self._inner, self.shutdowns = inner, []
            def shutdown(self, how):
                self.shutdowns.append(how)
                return self._inner.shutdown(how)
            def __getattr__(self, name):
                return getattr(self._inner, name)

        class _ReaderProxy:
            def __init__(self, inner):
                self._inner, self.drained = inner, 0
            def read1(self, n=-1):
                chunk = self._inner.read1(n)
                self.drained += len(chunk)
                return chunk
            def read(self, n=-1):
                chunk = self._inner.read(n)
                self.drained += len(chunk)
                return chunk
            def __getattr__(self, name):
                return getattr(self._inner, name)

        req_411 = b"POST /api/v1/scheduler/intents/consume-one HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
        self.assertEqual(_raw_http_exchange(self.port, req_411), (411, {"error": "length_required"}))
        req_conflict = (b"POST /api/v1/scheduler/intents/consume-one HTTP/1.1\r\n"
                        b"Host: 127.0.0.1\r\nContent-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n{}")
        self.assertEqual(_raw_http_exchange(self.port, req_conflict),
                         (400, {"error": "conflicting_body_length_headers"}))
        oversized = b"x" * (MAX_JSON_BODY_BYTES + 128)
        req_413 = (f"POST /api/v1/scheduler/intents/consume-one HTTP/1.1\r\n"
                   f"Host: 127.0.0.1\r\nContent-Length: {len(oversized)}\r\n\r\n").encode("ascii") + oversized
        orig_413 = _DashboardHandler._send_payload_too_large
        records = []
        record_cond = threading.Condition()

        def _spy_413(handler_self, code="payload_too_large"):
            conn_proxy = _ConnProxy(handler_self.connection)
            reader_proxy = _ReaderProxy(handler_self.rfile)
            handler_self.connection, handler_self.rfile = conn_proxy, reader_proxy
            try:
                return orig_413(handler_self, code)
            finally:
                with record_cond:
                    records.append((code, list(conn_proxy.shutdowns), reader_proxy.drained,
                                    getattr(handler_self, "_post_body_read", False),
                                    getattr(handler_self, "close_connection", False)))
                    record_cond.notify_all()

        def _wait_for_records(expected):
            with record_cond:
                return record_cond.wait_for(lambda: len(records) >= expected, timeout=5.0)

        with mock.patch.object(_DashboardHandler, "_send_payload_too_large", _spy_413):
            status, body = _raw_http_exchange(self.port, req_413, half_close=True)
            self.assertEqual((status, body), (413, {"error": "payload_too_large"}))
            self.assertNotIn("ok", body)
            self.assertTrue(_wait_for_records(1), "timed out waiting for content-length 413 record")
            chunked_big = _chunked_frame(b"y" * (MAX_JSON_BODY_BYTES + 128), chunk_size=32768)
            req_chunk_413 = (b"POST /api/v1/scheduler/intents/consume-one HTTP/1.1\r\n"
                             b"Host: 127.0.0.1\r\nTransfer-Encoding: chunked\r\n\r\n" + chunked_big)
            status, body = _raw_http_exchange(self.port, req_chunk_413, half_close=True)
            self.assertEqual((status, body), (413, {"error": "payload_too_large"}))
            self.assertTrue(_wait_for_records(2), "timed out waiting for chunked 413 record")
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0], ("payload_too_large", [socket.SHUT_WR], len(oversized), True, True))
        self.assertEqual((records[1][0], records[1][1], records[1][3], records[1][4]),
                         ("payload_too_large", [socket.SHUT_WR], True, True))
        self.assertGreater(records[1][2], 0)

    def test_port_present_without_hub_returns_503_scheduler_hub_unavailable(self):
        self.server.coop_state["scheduler_hub"] = None
        spy = mock.Mock(side_effect=AssertionError("must not call without hub"))
        with mock.patch.object(session_intent_consumer, "consume_one_session_intent", spy, create=True):
            status, body = _http_request(
                self.port, "POST", "/api/v1/scheduler/intents/consume-one", body=self._valid_body())
        self.assertEqual((status, body), (503, {"ok": False, "error": "scheduler_hub_unavailable"}))
        self.assertEqual(spy.call_count, 0)

    def test_stub_success_whitelist_chunked_and_domain_error_mappings(self):
        captured = {}

        def _stub(ledger_path, *, project_id, requester_session_id, intent_id, intent_digest,
                  project_resolver, live_revision_fn, hub, now_ts=None):
            captured["kwargs"] = (project_id, requester_session_id, intent_id, intent_digest, now_ts)
            captured["hub"] = hub
            return {
                "schema": "session-intent-decision/1",
                "intent_id": intent_id,
                "status": "enqueued",
                "turn_id": "trn-99",
                "reason": "ok_reason",
                "turn_status": "queued",
                "requery_recommended": False,
                "prompt": "LEAK",
                "project_root": str(self.alpha),
            }

        with mock.patch.object(session_intent_consumer, "consume_one_session_intent", _stub, create=True):
            raw = json.dumps(self._valid_body()).encode("utf-8")
            req = (b"POST /api/v1/scheduler/intents/consume-one HTTP/1.1\r\n"
                   b"Host: 127.0.0.1\r\nTransfer-Encoding: chunked\r\n\r\n" + _chunked_frame(raw))
            status, body = _raw_http_exchange(self.port, req)
        self.assertEqual(status, 200)
        self.assertEqual(body, {
            "schema": "session-intent-decision/1", "intent_id": "i-1",
            "status": "enqueued", "turn_id": "trn-99", "reason": "ok_reason",
            "turn_status": "queued", "requery_recommended": False})
        self.assertEqual(captured["kwargs"], ("alpha", "s-1", "i-1", "d-1", None))
        self.assertIsNotNone(captured["hub"])

        cases = [
            (IntentConsumerError("intent_not_found", status_code=404), 404, "intent_not_found"),
            (IntentConsumerError("intent_digest_mismatch", status_code=409), 409, "intent_digest_mismatch"),
            (IntentConsumerError("intent_state_changed", status_code=409), 409, "intent_state_changed"),
            (IntentConsumerError("unexpected_code", status_code=400), 503, "service_unavailable"),
            (OSError("D:\\secret\\ledger"), 503, "service_unavailable"),
        ]
        for err, exp_status, exp_code in cases:
            with mock.patch.object(session_intent_consumer, "consume_one_session_intent", side_effect=err, create=True):
                status, body = _http_request(
                    self.port, "POST", "/api/v1/scheduler/intents/consume-one", body=self._valid_body())
            self.assertEqual((status, body), (exp_status, {"ok": False, "error": exp_code}))

    def test_invalid_decision_payload_fails_closed_and_null_turn_id_allowed(self):
        rejected_decision = {
            "schema": "session-intent-decision/1", "intent_id": "i-1",
            "status": "rejected", "turn_id": None, "reason": "revision_conflict",
            "requery_recommended": True, "secret_prompt": "NOPE",
        }
        with mock.patch.object(session_intent_consumer, "consume_one_session_intent",
                               return_value=rejected_decision, create=True):
            status, body = _http_request(
                self.port, "POST", "/api/v1/scheduler/intents/consume-one", body=self._valid_body())
        self.assertEqual(status, 200)
        self.assertEqual(body, {
            "schema": "session-intent-decision/1", "intent_id": "i-1",
            "status": "rejected", "turn_id": None, "reason": "revision_conflict",
            "requery_recommended": True})
        bad_decisions = [
            {"schema": "other/1", "intent_id": "i-1", "status": "enqueued", "turn_id": "t1"},
            {"schema": "session-intent-decision/1", "intent_id": "i-1", "status": "enqueued"},
            {"schema": "session-intent-decision/1", "intent_id": "i-1", "status": ["enqueued"], "turn_id": "t1"},
            {"schema": "session-intent-decision/1", "intent_id": "i-1", "status": {"s": "enqueued"}, "turn_id": "t1"},
            {"schema": "session-intent-decision/1", "intent_id": "i-1", "status": "rejected",
             "turn_id": None, "reason": "D:\\secret\\path"},
            {"schema": "session-intent-decision/1", "intent_id": "i-1", "status": "enqueued",
             "turn_id": "t1", "requery_recommended": "yes"},
        ]
        for payload in bad_decisions:
            with mock.patch.object(session_intent_consumer, "consume_one_session_intent",
                                   return_value=payload, create=True):
                status, body = _http_request(
                    self.port, "POST", "/api/v1/scheduler/intents/consume-one", body=self._valid_body())
            self.assertEqual((status, body), (503, {"ok": False, "error": "service_unavailable"}))

    def test_legacy_routes_remain_compatible(self):
        status, staged = _http_request(self.port, "GET", "/api/v1/scheduler/fanout/staged")
        self.assertEqual((status, staged["schema"]), (200, "scheduler-fanout-staged-view/1"))
        status, intents = _http_request(self.port, "GET", "/api/v1/scheduler/intents")
        self.assertEqual((status, intents["schema"]), (200, "scheduler-intents-view/1"))
        status, consumed = _http_request(self.port, "POST", "/api/v1/scheduler/intents/consume", body={})
        self.assertEqual((status, consumed["ok"], consumed["schema"]), (200, True, "session-intent-consume/1"))


if __name__ == "__main__":
    unittest.main()
