"""Focused rotation coordinator regressions."""
import ast
import contextlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from synodx.orchestration.sessions import session_rotation_coordinator as rotation
from synodx.policy.lifecycle.semantic_checkpoint_policy import normalize_execution_anchor
from synodx.orchestration.sessions.cross_session_messenger import link_sessions, send_session_message
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.storage.ledgers.store_semantic_checkpoints import read_rotation_intent
from synodx.storage.ledgers.store_semantic_checkpoints import record_semantic_checkpoint, sync_rotation_activation
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn, update_task_turn
from synodx.orchestration.scheduler.unified_scheduler_hub import UnifiedSchedulerHub
from synodx.orchestration.scheduler import unified_scheduler_hub as hub_module
from tests.test_session_rotation_and_hub_queue import (
    ROTATION_ID, _RotationEnv, _anchor, _append_ledger_session, _checkpoint,
)


class HubRotationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.env = _RotationEnv(base, ledger_path=base / "project" / "session-ledger.json")
        self.policy = {"enabled": True, "max_session_turns": 1}
        self.hub = UnifiedSchedulerHub(self.env.root, project_entries=[
            {"project_id": "project-1", "target_root": str(self.env.root)}],
            stop_proof_fn=mock.Mock(return_value=self.env.stop_proof))
        self.hub._effective = lambda *args: {"session_rotation_policy": self.policy}
        self.hub._project_lease_epoch = lambda project: 7
        self.hub._scan = lambda: {"project": {}, "rows": {"project-1": []},
                                  "total": {}, "blocked": set()}
        sync_rotation_activation(self.env.root, "project-1", enabled=True)
        record_semantic_checkpoint(self.env.root, {**self.env.checkpoint,
            "open_gaps": ["unfinished"], "failed_fingerprints": ["failure-a"]})
        turn = create_task_turn(self.env.root, prompt="work", turn_id="turn-old",
                                extra_fields={"session_id": "sess-old"})
        update_task_turn(self.env.root, turn["turn_id"], {
            "status": "completed", "process_spawned": True, "attempt_id": "attempt-1",
            "worktree_path": self.env.worktree, "finished_at": 1000})

    def test_real_tick_rotates_and_carries_history(self):
        with mock.patch.object(hub_module, "plan_and_commit_proactive_rotation",
                               wraps=rotation.plan_and_commit_proactive_rotation) as commit:
            self.hub.tick_once()
        decision = self.hub.rotation_decision("project-1")
        self.assertEqual(decision["status"], "rotated", decision)
        self.assertIs(commit.call_args.kwargs["require_drained_messages"], True)
        self.assertEqual(commit.call_args.kwargs["recent_failed_fingerprints"], ["failure-a"])
        self.assertIs(self.hub._stop_proof_fn.call_args.kwargs["terminate"], False)
        self.assertEqual(read_rotation_intent(self.env.root, decision["rotation_id"])["stage"], "completed")
        decision["reasons"].append("modified")
        self.assertNotIn("modified", self.hub.rotation_decision("project-1")["reasons"])

    def test_stop_proof_outside_lock_and_stop_fences_commit(self):
        entered, release = threading.Event(), threading.Event()
        def proof(*args, **kwargs):
            entered.set()
            release.wait(5)
            return self.env.stop_proof
        self.hub._stop_proof_fn = proof
        worker = threading.Thread(target=self.hub.tick_once)
        worker.start()
        self.assertTrue(entered.wait(5))
        self.assertTrue(self.hub._lock.acquire(timeout=1))
        self.hub._lock.release()
        self.assertTrue(self.hub.register_project({"project_id": "other", "target_root": str(self.env.root / "other")}))
        self.hub.stop(timeout_sec=0.1)
        release.set()
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(hub_module.list_pending_rotation_intents(self.env.root), [])
        self.assertIsNone(self.hub.rotation_decision("project-1"))

    def test_context_ratio_requires_reported_usage_and_window(self):
        turn = {"token_usage": {"usage_source": "runtime_reported", "total_tokens": 80}}
        self.assertIsNone(self.hub._context_ratio(turn))
        self.hub._context_window_resolver = lambda row: 100
        self.assertEqual(self.hub._context_ratio(turn), 0.8)
        turn["token_usage"]["usage_source"] = "unknown"
        self.assertIsNone(self.hub._context_ratio(turn))
        self.hub._context_window_resolver = lambda row: True
        self.assertIsNone(self.hub._context_ratio(turn))

    def test_stop_failure_backoff_and_five_failure_cutoff(self):
        self.hub._stop_proof_fn = mock.Mock(return_value={"reason": "launch_record_missing"})
        with mock.patch.object(hub_module.time, "time", return_value=100) as clock:
            for number, now in enumerate((100, 101, 103, 107, 111), 1):
                clock.return_value = now
                self.hub.tick_once()
                decision = self.hub.rotation_decision("project-1")
                self.assertEqual(decision["failures"], number)
                self.assertEqual(decision["status"], "ineligible" if number == 5 else "stop_unproven")
                self.assertEqual(decision["reason"], "launch_record_missing" if number == 1 else "stop_not_proven")
                if number < 5:
                    self.assertEqual(decision["next_retry_at"], now + min(4, 2 ** (number - 1)))
                    self.hub.tick_once()
                    self.assertEqual(self.hub.rotation_decision("project-1")["status"], "backoff")
                self.hub._stop_proof_fn.return_value = None
            self.hub.tick_once()
            self.assertEqual(self.hub._stop_proof_fn.call_count, 5)

    def test_context_trigger_and_session_scoped_convergence(self):
        self.policy.update(max_session_turns=100, max_session_wall_sec=9999999999)
        for i in range(3):
            record_semantic_checkpoint(self.env.root, _checkpoint(
                self.env.anchor, checkpoint_id=f"old-{i}", session_id="old-session", open_gaps=["gap"]))
        record_semantic_checkpoint(self.env.root, _checkpoint(
            self.env.anchor, checkpoint_id="latest", open_gaps=["gap"]))
        self.hub.tick_once()
        self.assertEqual(self.hub.rotation_decision("project-1")["status"], "idle")
        update_task_turn(self.env.root, "turn-old", {"token_usage": {
            "usage_source": "estimated", "total_tokens": 90}})
        self.hub._context_window_resolver = lambda row: 100
        self.hub.tick_once()
        self.assertEqual(self.hub.rotation_decision("project-1")["status"], "idle")
        update_task_turn(self.env.root, "turn-old", {"token_usage": {
            "usage_source": "runtime_reported", "total_tokens": 90}})
        self.hub.tick_once()
        self.assertEqual(self.hub.rotation_decision("project-1")["status"], "rotated")
        self.assertIn("context_ratio_limit", self.hub.rotation_decision("project-1")["reasons"])

    def test_decision_statuses_and_unknown_project(self):
        self.assertIsNone(self.hub.rotation_decision("unknown"))
        self.policy["enabled"] = False
        self.hub.tick_once()
        self.assertEqual(self.hub.rotation_decision("project-1")["status"], "disabled")
        self.policy["enabled"] = True
        self.hub.tick_once()
        self.assertEqual(self.hub.rotation_decision("project-1")["status"], "ineligible")
        self.hub.tick_once()
        self.assertEqual(self.hub.rotation_decision("project-1")["status"], "idle")
        record_semantic_checkpoint(self.env.root, _checkpoint(
            self.env.anchor, checkpoint_id="next", open_gaps=["gap"]))
        self.hub._stop_proof_fn = None
        self.hub.tick_once()
        self.assertEqual(self.hub.rotation_decision("project-1")["status"], "missing_evidence")
        self.hub._stop_proof_fn = mock.Mock(return_value=None)
        self.hub.tick_once()
        self.assertEqual(self.hub.rotation_decision("project-1")["status"], "stop_unproven")
        self.hub.tick_once()
        self.assertEqual(self.hub.rotation_decision("project-1")["status"], "backoff")
        self.hub._rotation_failures.clear()
        self.hub._stop_proof_fn.return_value = self.env.stop_proof
        self.hub.tick_once()
        self.assertEqual(self.hub.rotation_decision("project-1")["status"], "rotated")
        self.hub.tick_once()
        self.assertEqual(self.hub.rotation_decision("project-1")["status"], "already_rotated")

    def test_changed_checkpoint_during_proof_abandons_candidate(self):
        def proof(*args, **kwargs):
            record_semantic_checkpoint(self.env.root, _checkpoint(
                self.env.anchor, checkpoint_id="concurrent", open_gaps=["gap"]))
            return self.env.stop_proof
        self.hub._stop_proof_fn = proof
        with mock.patch.object(hub_module, "plan_and_commit_proactive_rotation") as commit:
            self.hub.tick_once()
        commit.assert_not_called()
        self.assertEqual(self.hub.rotation_decision("project-1")["status"], "missing_evidence")

    def test_drain_abort_is_retried_after_hub_restart(self):
        with mock.patch.object(rotation, "_mark_ledger_rotation", side_effect=
                               rotation.SessionRotationError("undelivered_messages_pending")):
            self.hub.tick_once()
        self.assertEqual(self.hub.rotation_decision("project-1")["status"], "idle")
        self.assertEqual(self.hub.rotation_decision("project-1")["reason"], "undelivered_messages_pending")
        old_hub = self.hub
        self.hub = UnifiedSchedulerHub(self.env.root, project_entries=[
            {"project_id": "project-1", "target_root": str(self.env.root)}],
            stop_proof_fn=mock.Mock(return_value=self.env.stop_proof))
        self.hub._effective = old_hub._effective
        self.hub._project_lease_epoch = old_hub._project_lease_epoch
        self.hub._scan = old_hub._scan
        with mock.patch.object(hub_module, "plan_and_commit_proactive_rotation",
                               wraps=rotation.plan_and_commit_proactive_rotation) as commit:
            self.hub.tick_once()
        self.assertEqual(commit.call_args.kwargs["retry_nonce"], 1)
        self.assertEqual(self.hub.rotation_decision("project-1")["status"], "rotated")

    def test_single_process_without_lease_rotates_with_none_epoch(self):
        stop_proof = {**self.env.stop_proof, "worktree_path": str(self.env.root)}
        stop_proof.pop("lease_epoch", None)
        hub = UnifiedSchedulerHub(self.env.root, project_entries=[
            {"project_id": "project-1", "target_root": str(self.env.root)}],
            enable_distributed_lease=False,
            stop_proof_fn=mock.Mock(return_value=stop_proof))
        hub._effective = lambda *args: {"session_rotation_policy": self.policy}
        hub._scan = self.hub._scan
        update_task_turn(self.env.root, "turn-old", {"worktree_path": None})
        with mock.patch.object(hub_module, "plan_and_commit_proactive_rotation",
                               wraps=rotation.plan_and_commit_proactive_rotation) as commit:
            hub.tick_once()
        decision = hub.rotation_decision("project-1")
        self.assertEqual(decision["status"], "rotated", decision)
        self.assertIsNone(hub._stop_proof_fn.call_args.kwargs["expected_lease_epoch"])
        self.assertEqual(hub._stop_proof_fn.call_args.kwargs["expected_worktree"], str(self.env.root))
        self.assertIsNone(commit.call_args.kwargs["lease_epoch"])

    def test_distributed_lease_missing_epoch_fails_closed(self):
        hub = UnifiedSchedulerHub(self.env.root, project_entries=[
            {"project_id": "project-1", "target_root": str(self.env.root)}],
            enable_distributed_lease=True,
            stop_proof_fn=mock.Mock(return_value=self.env.stop_proof))
        hub._effective = lambda *args: {"session_rotation_policy": self.policy}
        hub._scan = self.hub._scan
        hub.tick_once()
        decision = hub.rotation_decision("project-1")
        self.assertEqual(decision["status"], "missing_evidence")
        self.assertEqual(decision["reason"], "launch_identity_missing")
        hub._stop_proof_fn.assert_not_called()

    def test_explicit_invalid_worktree_and_unverified_stop_proof(self):
        for bad_worktree in ("", "   ", 123):
            with self.subTest(worktree=bad_worktree):
                update_task_turn(self.env.root, "turn-old", {"worktree_path": bad_worktree})
                self.hub.tick_once()
                decision = self.hub.rotation_decision("project-1")
                self.assertEqual(decision["status"], "missing_evidence")
                self.assertEqual(decision["reason"], "launch_identity_missing")
        update_task_turn(self.env.root, "turn-old", {"worktree_path": self.env.worktree})
        self.hub._stop_proof_fn = mock.Mock(return_value={
            **self.env.stop_proof, "attempt_id": "wrong-attempt"})
        self.hub.tick_once()
        decision = self.hub.rotation_decision("project-1")
        self.assertEqual(decision["status"], "stop_unproven")
        self.assertEqual(decision["reason"], "stop_not_proven")
        self.assertEqual(decision["failures"], 1)


class DrainedRotationTests(unittest.TestCase):
    def test_hub_does_not_import_stop_proof_layer(self):
        path = Path(__file__).resolve().parents[1] / "synodx" / "orchestration" / "scheduler" / "unified_scheduler_hub.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                self.assertNotEqual(node.module, "process_tree_stop_proof")
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn("process_tree_stop_proof", alias.name)

    def test_abort_runs_after_ledger_lock_release_for_both_conflicts(self):
        for kind in ("messages", "intents"):
            with self.subTest(kind=kind):
                self._assert_abort_after_unlock(kind)

    def _assert_abort_after_unlock(self, kind):
        held = []
        intent = {"rotation_id": "r", "old_session_id": "old",
                  "new_session_id": "new", "stage": "committed",
                  "require_drained_messages": True}
        ledger = {"sessions": {"old": {"status": "active"}},
                  "messages": [], "intents": [], "links": []}
        if kind == "messages":
            ledger[kind].append({"to_session_id": "old", "status": "queued"})
        else:
            ledger[kind].append({"requester_session_id": "old",
                                 "status": "pending_scheduler"})

        @contextlib.contextmanager
        def lock(_path):
            held.append(True)
            try:
                yield
            finally:
                held.pop()

        def abort(_root, _path, _intent, reason):
            self.assertEqual(held, [])
            return {"stage": "aborted_conflict", "reason": reason}

        with mock.patch.object(rotation, "read_rotation_intent", return_value=intent), \
             mock.patch.object(rotation, "locked_session_ledger", side_effect=lock), \
             mock.patch.object(rotation, "load_session_ledger", return_value=ledger), \
             mock.patch.object(rotation, "_abort_rotation", side_effect=abort):
            result = rotation.reconcile_rotation_intent("root", "ledger", "r")
        self.assertEqual(result["reason"], "undelivered_messages_pending"
                         if kind == "messages" else "pending_start_intents")

    def test_expired_rows_do_not_block(self):
        ledger = {"messages": [{"to_session_id": "s", "status": "queued",
                                "expires_at": 5}],
                  "intents": [{"requester_session_id": "s",
                               "status": "pending_scheduler", "expires_at": 5}]}
        self.assertIsNone(rotation._drain_conflict(ledger, "s", 5))

    def test_retry_nonce_requires_previous_drain_abort(self):
        seed = {"old_session_id": "s", "anchor_id": "a", "checkpoint_id": "c",
                "expected_head": "h", "worktree_path": "w", "lease_epoch": 1,
                "new_permission_set": "readonly", "recent_fingerprints_digest": "d"}
        with mock.patch.object(rotation, "read_rotation_intent", return_value=None):
            with self.assertRaises(rotation.SessionRotationError):
                rotation._validate_retry_nonce("root", seed, 1)
        prior = {"stage": "aborted_conflict",
                 "metadata": {"conflict_reason": "undelivered_messages_pending"}}
        with mock.patch.object(rotation, "read_rotation_intent", return_value=prior):
            rotation._validate_retry_nonce("root", seed, 1)

    def test_lookup_rejects_mismatched_payload(self):
        identity = {"old_session_id": "s", "anchor_id": "a", "checkpoint_id": "c",
                    "expected_head": "h"}
        with mock.patch.object(rotation, "read_rotation_intent",
                               return_value={"rotation_id": "r", **identity}):
            self.assertTrue(rotation.lookup_existing_rotation_intent(
                "root", rotation_id="r", **identity)["deduplicated"])
            with self.assertRaises(rotation.SessionRotationError) as caught:
                rotation.lookup_existing_rotation_intent(
                    "root", rotation_id="r", **{**identity, "checkpoint_id": "x"})
            self.assertEqual(caught.exception.code, "rotation_intent_conflict")

    def test_oversized_auto_envelope_persists_manifest(self):
        anchor = normalize_execution_anchor(_anchor())
        checkpoint = _checkpoint(anchor, open_gaps=["gap" * 2000])
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(rotation, "resolve_project_runtime_dir", return_value=Path(directory)):
                envelope = rotation._build_rotation_envelope(
                    directory, "r", anchor, checkpoint, None, ["failure"], True)
            reference = envelope["external_manifest_ref"]
            manifest = json.loads((Path(directory) / reference["ref"]).read_text(encoding="utf-8"))
            digest = manifest.pop("sha256")
            self.assertEqual(digest, canonical_digest(manifest))
            self.assertEqual(digest, reference["sha256"])
            self.assertEqual(manifest["open_gaps"], checkpoint["open_gaps"])

    def test_new_message_after_commit_is_compensated_on_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            env = _RotationEnv(Path(directory))
            with mock.patch.object(rotation, "_mark_ledger_rotation",
                                   side_effect=RuntimeError("simulated crash")):
                with self.assertRaises(RuntimeError):
                    rotation.plan_and_commit_proactive_rotation(
                        env.root, env.ledger, "sess-old", env.anchor["anchor_id"],
                        env.checkpoint, env.stop_proof, env.new_permission_set,
                        env.checkpoint["workspace_head"], env.worktree, lease_epoch=7,
                        rotation_id=ROTATION_ID, recent_failed_fingerprints=None,
                        require_drained_messages=True, retry_nonce=0)
            committed = read_rotation_intent(env.root, ROTATION_ID)
            self.assertEqual(committed["stage"], "committed")
            self.assertIs(committed["require_drained_messages"], True)
            _append_ledger_session(env.ledger, "peer")
            link_sessions(env.ledger, session_a="peer", session_b="sess-old")
            send_session_message(env.ledger, from_session_id="peer",
                                 to_session_id="sess-old", body="pending")
            result = rotation.reconcile_rotation_intent(env.root, env.ledger, ROTATION_ID)
            self.assertEqual(result["stage"], "aborted_conflict")
            self.assertEqual(result["metadata"]["conflict_reason"],
                             "undelivered_messages_pending")


if __name__ == "__main__":
    unittest.main()
