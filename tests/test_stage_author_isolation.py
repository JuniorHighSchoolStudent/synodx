"""Regression tests for per-stage author isolation in audit voting."""

import os
import shutil
import tempfile
import unittest

import tests.test_business_dag_and_parallel_claims as fx
from synodx.orchestration.dispatch.business_dag_orchestrator import OrchestrationError


def _vote(stage_id, seat, origin_family, actor_id, session_id):
    return {
        "seat": seat,
        "verdict": "PASS",
        "origin_family": origin_family,
        "actor_id": actor_id,
        "session_id": session_id,
        "input_digest": "in-" + stage_id,
        "policy_digest": "pol-" + stage_id,
    }


class StageAuthorIsolationTest(unittest.TestCase):
    def setUp(self):
        self._root = tempfile.mkdtemp(prefix="coop-stage-author-")

    def tearDown(self):
        shutil.rmtree(self._root, ignore_errors=True)

    def _two_stages_awaiting_audit(self):
        orch, _tracker = fx._new_dag(self._root)
        writes, audits = fx._candidates()
        journal = os.path.join(self._root, "journal")
        wave = orch.dispatch_ready_wave(writes + audits, now_ts=1000)
        dispatched = {item["stage_id"]: item for item in wave["dispatched"]}
        self.assertEqual(set(dispatched), {"stage_core", "stage_util"})

        for stage_id, item in dispatched.items():
            orch.commit_stage_files(
                stage_id,
                {fx._SPEC_FILES[stage_id]: b"payload-" + stage_id.encode("utf-8")},
                journal_dir=journal,
            )
            self.assertEqual(
                orch.finish_execution_and_verify(
                    stage_id, verification_passed=True, qualified_stop_proven=True, now_ts=1100
                ),
                "verified_awaiting_audit",
            )
            self.assertIsNotNone(item["planned_audit_assignments"])

        return orch, dispatched

    @unittest.skipUnless(os.name == "nt", "NTFS fencing")
    def test_author_family_can_audit_other_stage_but_not_own_stage(self):
        orch, dispatched = self._two_stages_awaiting_audit()
        own_stage = "stage_core"
        other_stage = "stage_util"
        own_item = dispatched[own_stage]
        other_item = dispatched[other_stage]
        author = own_item["exec_profile"]
        author_session = "session:" + own_item["claim"]["claim_id"]
        self.assertNotEqual(
            author["origin_family"],
            other_item["exec_profile"]["origin_family"],
        )

        # The executor family of one stage may legitimately audit an independent stage.
        first_seat = fx.SEATS[0]
        cross_vote = _vote(
            other_stage,
            first_seat,
            author["origin_family"],
            author["profile_id"],
            author_session,
        )
        cross_result = orch.record_audit_vote(other_stage, cross_vote)
        self.assertEqual(cross_result["status"], "verified_awaiting_audit")
        self.assertFalse(cross_result["quorum_met"])
        for seat in fx.SEATS[1:]:
            assigned = other_item["planned_audit_assignments"][seat]
            result = orch.record_audit_vote(
                other_stage,
                _vote(
                    other_stage,
                    seat,
                    assigned["origin_family"],
                    assigned["profile_id"],
                    "audit-session-" + other_stage + "-" + seat,
                ),
            )
        self.assertTrue(result["quorum_met"])
        self.assertEqual(orch.stage_status(other_stage), "accepted")

        # The same family/actor/session is tainted for the stage it authored.
        self.assertEqual(orch.stage_status(own_stage), "verified_awaiting_audit")
        tainted_vote = _vote(
            own_stage,
            first_seat,
            author["origin_family"],
            author["profile_id"],
            author_session,
        )
        with self.assertRaises(OrchestrationError) as rejected:
            orch.record_audit_vote(own_stage, tainted_vote)
        self.assertEqual(rejected.exception.code, "tainted_author_origin")
        self.assertEqual(orch.stage_status(own_stage), "verified_awaiting_audit")
        self.assertEqual(orch.pending_decision_gates(), [])

        # The rejected vote neither occupies the seat nor contributes to quorum.
        assigned = own_item["planned_audit_assignments"][first_seat]
        first_result = orch.record_audit_vote(
            own_stage,
            _vote(
                own_stage,
                first_seat,
                assigned["origin_family"],
                assigned["profile_id"],
                "audit-session-" + own_stage + "-" + first_seat,
            ),
        )
        self.assertEqual(first_result["status"], "verified_awaiting_audit")
        self.assertFalse(first_result["quorum_met"])
        self.assertEqual(orch.stage_status(own_stage), "verified_awaiting_audit")
        for seat in fx.SEATS[1:]:
            assigned = own_item["planned_audit_assignments"][seat]
            orch.record_audit_vote(
                own_stage,
                _vote(
                    own_stage,
                    seat,
                    assigned["origin_family"],
                    assigned["profile_id"],
                    "audit-session-" + own_stage + "-" + seat,
                ),
            )
        self.assertEqual(orch.pending_decision_gates(), [own_stage])
        self.assertEqual(orch.stage_status(own_stage), "awaiting_decision_gate")


if __name__ == "__main__":
    unittest.main()
