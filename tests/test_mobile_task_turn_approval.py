"""S5 审批闭环：不可变创建字段、11 键指纹/一次渲染、目录锁幂等、状态机与导入分层。"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from synodx.orchestration.mobile import mobile_task_executor_render as render
from synodx.orchestration.mobile import mobile_task_turn_approval as ap
from synodx.orchestration.mobile.mobile_task_turn_store import cancel_task_turn, create_task_turn, get_task_turn, iter_active_turns, list_task_turns, resolve_turn_store_dir, turn_dir_lock, update_task_turn
from synodx.storage.ledgers.store_locked_json import dir_lock

_IMMUTABLE = ("revision", "idempotency_key", "request_payload_digest", "created_actor_id",
              "approval_required", "project_id", "session_id", "approved_pool", "approved_model",
              "required_permission", "executor_fingerprint", "frozen_prompt_sha256",
              "command_digest", "approval_digest", "approval_expires_at")

def _executor(pool="pool-a", model="model-a", **over) -> dict:
    row = {"pool": pool, "modes": ["ask", "work"], "argv_template": ["run"], "stdin_mode": "prompt",
           "output_mode": "stdout", "timeout_sec": 30, "idle_timeout_sec": 10,
           "liveness_mode": "process_activity", "graceful_stop_sec": 3.0, "declared_readonly": True,
           "cwd_override": None, "resolved_model": model, "model_id": model}
    row.update(over)
    return row

def _run_threads(actions):
    """并发执行动作并收集 ``(kind, value)``；``ApprovalError`` 记录错误码。"""
    outcomes = []

    def worker(action):
        try:
            outcomes.append(("ok", action()))
        except ap.ApprovalError as exc:
            outcomes.append(("err", exc.code))

    threads = [threading.Thread(target=worker, args=(action,)) for action in actions]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return outcomes

class ApprovalCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="approval-")
        self.root, self.state = Path(self._tmp.name), Path(self._tmp.name) / "state"
        self.turns, self.turn_id = resolve_turn_store_dir(self.root, self.state), "trn-idem-test"
    def tearDown(self):
        self._tmp.cleanup()
    def _read(self, turn_id, strict_corrupt=False):
        return get_task_turn(self.root, turn_id, state_dir=self.state, strict_corrupt=strict_corrupt)
    def _update(self, turn_id, fields):
        return update_task_turn(self.root, turn_id, fields, state_dir=self.state)
    def _status(self) -> str:
        return get_task_turn(self.root, self.turn_id, state_dir=self.state)["status"]
    def _awaiting(self, *, prompt="hello", revision="rev-1", created_at=1000, ttl=1800,
                  approve=False, executor=None):
        executor = executor or _executor()
        binding = ap.build_approval_binding(
            self.root, turn_id=self.turn_id, project_id="p", session_id="s", revision=revision,
            mode="ask", prompt=prompt, required_permission="readonly", chosen_executor=executor,
            created_at=created_at, ttl_sec=ttl)
        extra = {"idempotency_key": "idem-1", "request_payload_digest": "digest-1",
                 "created_actor_id": "owner", "approval_required": True, "project_id": "p",
                 "session_id": "s", **binding}
        turn = create_task_turn(self.root, prompt=prompt, state_dir=self.state, turn_id=self.turn_id,
                                initial_status="awaiting_approval", revision=revision,
                                extra_fields=extra, now_ts=created_at)
        if approve:
            turn = self._update(self.turn_id, {"approved_by": "owner", "approval_action": "allow_once"})
        return turn, executor
    def _transition(self, action, actor_id="owner", live_revision="rev-1", now_ts=1001):
        return ap.transition_approval_turn(
            self.turns, turn_id=self.turn_id, action=action, actor_id=actor_id,
            actor_role=("owner" if actor_id == "owner" else "operator"), live_revision=live_revision,
            read_turn=self._read, update_turn=self._update, now_ts=now_ts)
    def _call(self, digest):
        return ap.create_idempotent_turn(
            self.turns, turn_id=self.turn_id, payload_digest=digest, expected_revision="rev-1",
            live_revision="rev-1", read_turn=self._read,
            write_turn=lambda: create_task_turn(
                self.root, prompt="p", state_dir=self.state, turn_id=self.turn_id,
                initial_status="awaiting_approval", revision="rev-1",
                extra_fields={"request_payload_digest": digest}))

    def _race(self, *actions):
        self._awaiting()
        return _run_threads([lambda a=a: (a() or {}).get("status") for a in actions])

class ImmutableFieldTests(ApprovalCase):
    def test_fifteen_creation_fields_survive_update(self):
        turn, _ = self._awaiting()
        merged = update_task_turn(self.root, self.turn_id, {key: "tampered" for key in _IMMUTABLE},
                                  state_dir=self.state)
        self.assertEqual([merged[key] for key in _IMMUTABLE], [turn[key] for key in _IMMUTABLE])

class LaunchBindingTests(ApprovalCase):
    def test_single_render_and_happy_path(self):
        turn, executor = self._awaiting(approve=True)
        with mock.patch.object(ap, "build_turn_prompt", wraps=render.build_turn_prompt) as spy:
            ok, code, rendered = ap.verify_launch_binding(
                self.root, turn, chosen_executor=executor, live_revision="rev-1", now_ts=1005)
            self.assertEqual(spy.call_count, 1)
        self.assertEqual((ok, code), (True, None))
        self.assertEqual(rendered, render.build_turn_prompt(self.root, turn))

    def test_drift_on_model_fingerprint_prompt_and_cancel(self):
        turn, executor = self._awaiting(approve=True)
        unapproved, _ = self._awaiting(executor=executor)
        checks = ((_executor(model="model-b"), turn, "rev-1"), (_executor(stdin_mode="pipe"), turn, "rev-1"),
                  (executor, {**turn, "prompt": "changed"}, "rev-1"), (executor, {**turn, "cancel_requested": True}, "rev-1"),
                  (executor, turn, "rev-2"), (executor, unapproved, "rev-1"))
        for index, (chosen, record, revision) in enumerate(checks):
            with self.subTest(index=index):
                self.assertEqual(ap.verify_launch_binding(
                    self.root, record, chosen_executor=chosen, live_revision=revision,
                    now_ts=1005)[1], "approval_binding_drifted")

class IdempotencyTests(ApprovalCase):
    def _run(self, digests):
        return _run_threads([lambda d=d: self._call(d)[1] for d in digests])

    def test_same_payload_creates_exactly_once(self):
        outcomes = self._run(["d1"] * 8)
        self.assertTrue(all(kind == "ok" for kind, _ in outcomes), outcomes)
        self.assertEqual(sum(1 for _, replayed in outcomes if replayed is False), 1)
        self.assertEqual(len(list_task_turns(self.root, state_dir=self.state)), 1)

    def test_conflicting_payloads_one_wins_one_conflicts(self):
        outcomes = self._run(["d1", "d2"])
        self.assertEqual(sorted(kind for kind, _ in outcomes), ["err", "ok"])
        self.assertEqual([code for kind, code in outcomes if kind == "err"], ["idempotency_payload_conflict"])

    def test_revision_conflict_and_corrupt_refusal(self):
        with self.assertRaises(ap.ApprovalError) as conflict:
            ap.create_idempotent_turn(self.turns, turn_id=self.turn_id, payload_digest="d1",
                                      expected_revision="old", live_revision="new",
                                      read_turn=self._read, write_turn=lambda: {})
        self.assertEqual(conflict.exception.code, "revision_conflict")
        self.turns.mkdir(parents=True, exist_ok=True)
        (self.turns / f"{self.turn_id}.json").write_text("{broken", encoding="utf-8")
        with self.assertRaises(Exception) as corrupt:
            self._call("d1")
        self.assertEqual(getattr(corrupt.exception, "status_code", None), 500)

class ApprovalStateMachineTests(ApprovalCase):
    def test_allow_replay_then_different_decision_conflicts(self):
        self._awaiting()
        allowed = self._transition("allow_once")
        self.assertEqual((allowed["status"], self._transition("allow_once")["status"]), ("queued", "queued"))
        with self.assertRaises(ap.ApprovalError) as settled:
            self._transition("deny")
        self.assertEqual(settled.exception.code, "approval_already_settled")

    def test_deny_cancels_and_operator_is_forbidden(self):
        self._awaiting()
        with self.assertRaises(ap.ApprovalError) as forbidden:
            self._transition("allow_once", actor_id="operator")
        self.assertEqual((forbidden.exception.code, forbidden.exception.status_code), ("owner_required", 403))
        denied = self._transition("deny")
        self.assertEqual((denied["status"], denied["error_code"]), ("cancelled", "approval_denied"))

    def test_cancel_awaiting_removes_from_active_and_blocks_approval(self):
        self._awaiting()
        self.assertEqual(cancel_task_turn(self.root, self.turn_id, state_dir=self.state)["status"], "cancelled")
        self.assertEqual(iter_active_turns(self.root, state_dir=self.state), [])
        with self.assertRaises(ap.ApprovalError) as settled:
            self._transition("allow_once")
        self.assertEqual(settled.exception.code, "approval_already_settled")

    def test_expire_stale_only_after_deadline(self):
        self._awaiting(created_at=1000, ttl=10)
        active = iter_active_turns(self.root, state_dir=self.state)
        self.assertEqual(ap.expire_stale_approvals(self.turns, active_turns=active,
                                                   update_turn=self._update, now_ts=1005), [])
        expired = ap.expire_stale_approvals(self.turns, active_turns=active,
                                            update_turn=self._update, now_ts=1011)
        self.assertEqual([(row["status"], row["error_code"]) for row in expired],
                         [("cancelled", "approval_expired")])

    def test_expire_rereads_disk_state_before_overwriting(self):
        self._awaiting(created_at=1000, ttl=10)
        stale = iter_active_turns(self.root, state_dir=self.state)
        self._transition("allow_once")
        self.assertEqual(ap.expire_stale_approvals(
            self.turns, active_turns=stale, update_turn=self._update, now_ts=2000,
            read_turn=self._read), [])
        self.assertEqual(self._status(), "queued")

    def test_concurrent_approve_and_deny_single_outcome(self):
        outcomes = self._race(lambda: self._transition("allow_once"), lambda: self._transition("deny"))
        winner = [status for kind, status in outcomes if kind == "ok"]
        self.assertEqual(len(winner), 1)
        self.assertEqual([code for kind, code in outcomes if kind == "err"], ["approval_already_settled"])
        self.assertEqual(self._status(), winner[0])

    def test_concurrent_approve_and_cancel_ends_cancelled(self):
        outcomes = self._race(lambda: self._transition("allow_once"),
                              lambda: {"status": cancel_task_turn(
                                  self.root, self.turn_id, state_dir=self.state)["status"]})
        self.assertEqual(self._status(), "cancelled")
        self.assertIn(("ok", "cancelled"), outcomes)

    def test_concurrent_approve_and_expire_keeps_single_terminal(self):
        def expire():
            rows = ap.expire_stale_approvals(
                self.turns, active_turns=iter_active_turns(self.root, state_dir=self.state),
                update_turn=self._update, now_ts=2000, read_turn=self._read)
            return rows[0] if rows else {}

        outcomes = self._race(lambda: self._transition("allow_once", now_ts=1001), expire)
        expected = "cancelled" if any(kind == "err" for kind, _ in outcomes) else "queued"
        self.assertEqual(self._status(), expected)

class LayeringTests(unittest.TestCase):
    def test_import_orders_and_shared_lock_identity(self):
        pairs = (("synodx.orchestration.mobile.mobile_task_turn_store", "synodx.orchestration.mobile.mobile_task_turn_approval"),
                 ("synodx.orchestration.mobile.mobile_task_turn_approval", "synodx.orchestration.mobile.mobile_task_turn_store"),
                 ("synodx.orchestration.mobile.mobile_task_turn_isolation", "synodx.orchestration.mobile.mobile_task_turn_store"),
                 ("synodx.orchestration.mobile.mobile_task_turn_store", "synodx.orchestration.mobile.mobile_task_turn_isolation"))
        for first, second in pairs:
            done = subprocess.run([sys.executable, "-B", "-c", f"import {first}; import {second}"],
                                  capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(done.returncode, 0, (first, second, done.stderr))
        with tempfile.TemporaryDirectory(prefix="approval-lock-") as folder:
            root, state = Path(folder), Path(folder) / "state"
            turns = resolve_turn_store_dir(root, state)
            self.assertIs(dir_lock(turns), dir_lock(turns))
            self.assertIs(turn_dir_lock(root, state), dir_lock(turns))

if __name__ == "__main__":
    unittest.main()
