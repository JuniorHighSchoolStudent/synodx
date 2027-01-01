"""Regression tests for S1 admission and recoverable automated plan review."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from synodx.orchestration.plan_review import automated_plan_review_runner as runner
from synodx.orchestration.plan_review import automated_plan_review_seats as seats
from synodx.runtime.evidence.capability_evidence_tiers import derive_tier
from synodx.storage.ledgers.store_plan_cross_review import load_plan_review_ledger
from synodx.storage.ledgers.store_project_capability_matrix import load_project_active_cooldowns
from tests.test_automated_plan_dual_review import _fake_quorum, _init_git_repo, _sample_grounded_plan_markdown


class ReviewRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        _init_git_repo(self.root)
        self.quorum = _fake_quorum(self.root)
        self.quorum["advisory_seats"] = []
        self.quorum["formal_seats"].append({
            **self.quorum["formal_seats"][0], "seat": "REVIEW-2",
            "pool": "gemini-pool", "model": "third", "origin_family": "google-gemini",
        })
        self.calls = []
        self.failing = {"gpt-6.3-astra"}
        self.args = dict(author_family="author", plan_id="p1", plan_markdown=_sample_grounded_plan_markdown(),
                         executor_runner=self.execute)

    def execute(self, entry, prompt, root, **kwargs):
        model = entry["resolved_model"]
        r1 = "Round 1 Blind Review Task" in prompt
        self.calls.append((model, r1))
        if model in self.failing:
            return {"exit_code": 1, "error_code": "timeout"}
        reply = {"verdict": "PASS", "summary": "review complete", "findings": [],
                 "new_findings": [], "cross_examinations": []}
        return {"ok": True, "exit_code": 0, "reply_text": json.dumps(reply)}

    def review(self, **kwargs):
        with patch.object(runner, "allocate_plan_review_quorum", return_value=self.quorum):
            return runner.run_automated_plan_cross_review(self.root, **{**self.args, **kwargs})

    def record(self):
        return load_plan_review_ledger(runner.default_plan_review_ledger_path(self.root))["plans"]["p1"]

    def test_timeout_preserves_peers_and_resume_only_missing(self):
        with patch.object(seats, "record_dispatch_telemetry") as telemetry:
            result = self.review()
        self.assertFalse(result["approved"])
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["missing_seats"], ["REVIEW-1"])
        self.assertEqual(len(self.record()["r1_submissions"]), 2)
        self.assertFalse(self.record()["r1_bundle_sha256"])
        failed = next(c.kwargs for c in telemetry.call_args_list if not c.kwargs["ok"])
        self.assertTrue(failed["timed_out"])
        self.assertTrue(load_project_active_cooldowns(self.root))
        with self.assertRaisesRegex(ValueError, "resume"):
            self.review(resume=True, plan_markdown=self.args["plan_markdown"] + "drift")
        self.quorum["formal_seats"][0]["model"] = "new"
        self.assertTrue(self.review(resume=True)["approved"])
        self.assertEqual(sum(r1 for _, r1 in self.calls), 4)
        self.assertEqual(len(self.record()["r2_submissions"]), 3)

    def test_replace_one_before_seal_and_use_actual_actor_in_r2(self):
        self.quorum["scanned_models"] = [
            {"pool": "codex-pool", "model": model, "family": family, "tier": tier}
            for model, family, tier in [("author", "author", "tier_s1"), ("low", "fourth", "tier_s2"),
                                        ("busy", "google-gemini", "tier_s1"), ("backup", "fourth", "tier_s1")]
        ]
        with patch("synodx.orchestration.plan_review.plan_binding_verifier.emit_plan_review_progress") as emit:
            result = self.review()
        self.assertTrue(result["approved"])
        self.assertIn(("backup", False), self.calls)
        self.assertEqual(len(self.calls), 7)
        self.assertIn("verdict=PASS", str(emit.call_args_list))
        self.assertNotIn("verdict=None", str(emit.call_args_list))
        self.assertEqual(self.record()["r2_seat_roster"]["REVIEW-1"]["actor_id"], "codex-pool:backup")

    def test_bad_advisory_does_not_remove_formal_votes(self):
        self.quorum["advisory_seats"] = [dict(self.quorum["formal_seats"][0],
            seat="ADVISORY-1", is_advisory=True, model="offline", origin_family="author")]
        self.failing = {"offline"}
        result = self.review()
        self.assertTrue(result["approved"])
        self.assertEqual(result["advisory_verdicts"], {"ADVISORY-1": "UNAVAILABLE"})


    def test_r2_timeout_resume_preserves_seal_and_peer_votes(self):
        self.failing.clear()
        def fail_r2(entry, prompt, root, **kwargs):
            if "Round 2" in prompt and entry["resolved_model"] == "third":
                raise TimeoutError
            return self.execute(entry, prompt, root)

        with self.assertRaisesRegex(ValueError, "third"):
            self.review(executor_runner=fail_r2)
        sealed = self.record()["r1_bundle_sha256"]
        self.assertEqual(len(self.record()["r2_submissions"]), 2)
        self.calls.clear()
        self.assertTrue(self.review(resume=True)["approved"])
        self.assertEqual(self.calls, [("third", False)])
        self.assertEqual(self.record()["r1_bundle_sha256"], sealed)

    def test_scheduler_replaces_only_failed_seat_with_live_evidence(self):
        from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config
        from tests.test_routine_review_scope_e2e import _setup_s2_pools
        bind_testcase_owner_key(self, self.root)
        write_active_test_config(self.root, {"project_id": "demo", "require_plan_review": True,
                                           "advisory_seats_enabled": False})
        _setup_s2_pools(self.root, include_standby=True)
        def fail_first(entry, prompt, root, **kwargs):
            if "Round 1" in prompt and "REVIEW-1" in prompt and not self.failing:
                self.failing.add(entry["resolved_model"])
            return self.execute(entry, prompt, root)

        self.failing.clear()
        result = runner.run_automated_plan_cross_review(
            self.root, **{**self.args, "executor_runner": fail_first},
            review_scope="routine", audit_roles=["REVIEW-1", "SUP-1"],
            write_set=["src/app.py"], global_config_path=self.root / "global.json",
            now_ts=3000, cross_review_mode="always",
        )
        self.assertTrue(result["approved"], result)
        self.assertEqual(sum(first for _, first in self.calls), 3)
        self.assertFalse(self.failing.intersection(s["model"] for s in result["formal_seats"]))


class TierCapTests(unittest.TestCase):
    def test_implicit_s1_ceiling_never_promotes_unknown_or_lower_tier(self):
        overrides = {"@implicit_s1": "tier_s2", "pool:approved": "tier_s1"}
        def tier(model, probed):
            return derive_tier(model, model_tier_overrides=overrides, probed_tier=probed, pool="pool")
        self.assertEqual(tier("new-pro", "tier_s1"), "tier_s2")
        self.assertEqual(tier("approved", "tier_s2"), "tier_s1")
        self.assertEqual(tier("lite", "tier_s3"), "tier_s3")
        self.assertIsNone(tier("unknown", None))

class BackgroundTests(unittest.TestCase):
    def test_bounded_wait_and_status_of_real_child(self):
        import time
        from synodx.interfaces.remote.mcp_plan_review_tools import tool_review_plan

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            base = {"review_metadata": {"kind": "architecture_change"}, "plan_id": "background", "author_family": "author"}
            started = tool_review_plan(root, None, None, dict(base, plan_markdown="missing priors", wait_seconds=0))
            self.assertEqual(started["state"], "running")
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                status = tool_review_plan(root, None, None, dict(base, action="status"))
                if status["state"] != "running":
                    break
                time.sleep(.05)
            self.assertEqual(status["code"], "missing_architecture_external_priors")
            self.assertFalse(status["approved"])
            with self.assertRaises(ValueError):
                tool_review_plan(root, None, None, dict(base, action="status", author_family="other"))


class ActiveReviewTests(unittest.TestCase):
    def test_live_worker_is_not_missing_seats(self):
        from concurrent.futures import ThreadPoolExecutor
        from synodx.orchestration.plan_review.plan_review_recovery import _review_lock, review_is_running

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            with ThreadPoolExecutor(max_workers=1) as pool:
                with _review_lock(root, "plan-busy"):
                    self.assertTrue(pool.submit(review_is_running, root, "plan-busy").result(timeout=5))
                self.assertFalse(pool.submit(review_is_running, root, "plan-busy").result(timeout=5))
