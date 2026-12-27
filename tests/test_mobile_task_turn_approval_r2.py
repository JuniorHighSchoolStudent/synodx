"""S5 审批摘要绑定回归：首次放行与重放均严格核对显式 approval_digest。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from synodx.orchestration.mobile import mobile_task_turn_approval as ap
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn, get_task_turn, resolve_turn_store_dir, update_task_turn


def _executor() -> dict:
    return {"pool": "pool-a", "modes": ["ask", "work"], "argv_template": ["run"],
            "stdin_mode": "prompt", "output_mode": "stdout", "timeout_sec": 30,
            "idle_timeout_sec": 10, "liveness_mode": "process_activity",
            "graceful_stop_sec": 3.0, "declared_readonly": True, "cwd_override": None,
            "resolved_model": "model-a", "model_id": "model-a"}


class ApprovalDigestBindingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="approval-digest-")
        self.root = Path(self.tmp.name)
        self.turns = resolve_turn_store_dir(self.root)
        self.turn_id = "trn-digest-1"
        binding = ap.build_approval_binding(
            self.root, turn_id=self.turn_id, project_id="p", session_id="s",
            revision="rev-1", mode="ask", prompt="hello",
            required_permission="readonly", chosen_executor=_executor(),
            created_at=1000, ttl_sec=1800)
        self.digest = binding["approval_digest"]
        self.turn = create_task_turn(
            self.root, prompt="hello", turn_id=self.turn_id, revision="rev-1",
            initial_status="awaiting_approval",
            extra_fields={"approval_required": True, "project_id": "p",
                          "session_id": "s", **binding},
            now_ts=1000)

    def tearDown(self):
        self.tmp.cleanup()

    def _transition(self, digest=None, action="allow_once", actor_id="owner", now_ts=1001):
        return ap.transition_approval_turn(
            self.turns, turn_id=self.turn_id, action=action, actor_id=actor_id,
            actor_role="owner", live_revision="rev-1",
            read_turn=lambda tid, strict_corrupt=False: get_task_turn(
                self.root, tid, strict_corrupt=strict_corrupt),
            update_turn=lambda tid, patch: update_task_turn(self.root, tid, patch),
            now_ts=now_ts, approval_digest=digest)

    def test_first_approval_rejects_wrong_digest(self):
        with self.assertRaises(ap.ApprovalError) as caught:
            self._transition("wrong-digest")
        self.assertEqual((caught.exception.code, caught.exception.status_code),
                         ("approval_digest_mismatch", 409))
        self.assertEqual(get_task_turn(self.root, self.turn_id)["status"], "awaiting_approval")

    def test_first_approval_accepts_exact_digest_then_replay_checks(self):
        allowed = self._transition(self.digest)
        self.assertEqual((allowed["status"], allowed["approval_action"]),
                         ("queued", "allow_once"))
        replay = self._transition(self.digest)
        self.assertEqual((replay["status"], replay["approval_action"]),
                         ("queued", "allow_once"))
        with self.assertRaises(ap.ApprovalError) as wrong:
            self._transition("wrong-digest")
        self.assertEqual((wrong.exception.code, wrong.exception.status_code),
                         ("approval_already_settled", 409))

    def test_replay_without_digest_keeps_compatible_action_and_actor_check(self):
        self._transition(self.digest)
        legacy = self._transition()
        self.assertEqual((legacy["status"], legacy["approval_action"]),
                         ("queued", "allow_once"))
        with self.assertRaises(ap.ApprovalError) as other:
            self._transition(action="deny")
        self.assertEqual(other.exception.code, "approval_already_settled")


if __name__ == "__main__":
    unittest.main()
