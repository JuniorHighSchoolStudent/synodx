"""Regression test for releasing dependent pipeline stages after readiness."""

import os
import shutil
import tempfile
import unittest

import tests.test_business_dag_and_parallel_claims as fx


class PipelineBranchReleaseTest(unittest.TestCase):
    def setUp(self):
        self._root = tempfile.mkdtemp(prefix="coop-dag-release-")

    def tearDown(self):
        shutil.rmtree(self._root, ignore_errors=True)

    @unittest.skipUnless(os.name == "nt", "NTFS fencing")
    def test_dependent_stage_becomes_claimable_immediately_after_core_accepted(self):
        workflow = fx._workflow()
        workflow["stages"][2]["depends_on"] = ["stage_core"]
        orch = fx._new_dag(self._root, workflow)[0]
        writes, audits = fx._candidates()
        all_candidates = writes + audits

        self.assertEqual(orch.stage_status("stage_app"), "pending")
        initial = orch.dispatch_ready_wave(all_candidates, now_ts=1000)
        self.assertEqual([item["stage_id"] for item in initial["dispatched"]],
                         ["stage_core", "stage_util"])
        self.assertEqual(initial["deferred"], {"stage_app": "dependency_pending"})
        core, util = initial["dispatched"]
        self.assertEqual(orch.stage_status("stage_core"), "claimed_running")
        self.assertEqual(orch.stage_status("stage_util"), "claimed_running")
        self.assertEqual(orch.stage_status("stage_app"), "pending")

        fx._close_stage(self, orch, core, self._root)
        self.assertEqual(orch.stage_status("stage_core"), "accepted")
        self.assertEqual(orch.stage_status("stage_util"), "claimed_running")

        released = orch.dispatch_ready_wave(all_candidates, now_ts=1101)
        self.assertEqual([item["stage_id"] for item in released["dispatched"]], ["stage_app"])
        self.assertEqual(released["deferred"], {})
        self.assertEqual(orch.stage_status("stage_app"), "claimed_running")
        self.assertEqual(orch.stage_status("stage_util"), "claimed_running")
        util_claim = orch._stages["stage_util"]["active_claim"]
        self.assertEqual(util_claim["claim_id"], util["claim"]["claim_id"])

        repeated = orch.dispatch_ready_wave(all_candidates, now_ts=1101)
        self.assertEqual(repeated["dispatched"], [])
        self.assertEqual(repeated["deferred"], {})
        self.assertEqual(orch.stage_status("stage_app"), "claimed_running")
        self.assertEqual(orch.stage_status("stage_util"), "claimed_running")
        self.assertEqual(orch._stages["stage_util"]["active_claim"]["claim_id"],
                         util_claim["claim_id"])


if __name__ == "__main__":
    unittest.main()
