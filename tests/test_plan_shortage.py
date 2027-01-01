"""Major plan shortage: real ledger, receipt and gate with isolated executor fixtures."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from synodx.orchestration.plan_review import automated_plan_review_runner as runner
from synodx.orchestration.plan_review.plan_shortage_allocation import ShortageDecision
from synodx.orchestration.plan_review.plan_review_gate_checker import check_plan_approval_gate
from synodx.policy.plan_review.plan_shortage import SHORTAGE_TIERS, SHORTAGE_KEY
from synodx.storage.ledgers.store_plan_cross_review import load_plan_review_ledger
from tests.test_automated_plan_dual_review import _fake_quorum, _init_git_repo, _sample_grounded_plan_markdown


class PlanShortageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        _init_git_repo(self.root)
        path = self.root / ".git/synodx/project-config.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({
            "project_id": "scope-demo", "s1_review_mode": "dual_s1_or_mixed",
            "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
            "advisory_seats_enabled": True, "advisory_seat_count": 1,
        }), encoding="utf-8")
        q = self.quorum = _fake_quorum(self.root)
        q["formal_seats"][1].update(seat="REVIEW-3", capability_tier="tier_s2")
        q["formal_seats"].append(dict(q["advisory_seats"][0], seat="REVIEW-2",
                                      capability_tier="tier_s2", is_advisory=False))
        q["advisory_seats"] = []
        for i, (entry, seat) in enumerate(zip(q["executors"], q["formal_seats"])):
            entry["pool"] = f"pool-{i}"
            seat.update(pool=entry["pool"], model=f"model-{i}", origin_family=f"family-{i}")
        q["scope_resolution"] = {"effective_scope": "major", "effective_audit_role_min_tiers": SHORTAGE_TIERS,
                                 "min_formal_seats": 3}
        q["shortage_decision"] = ShortageDecision(
            q["policy_digest"], "scope-demo", "family-0", "insufficient_distinct_audit_families", "a"*64, 1000, True)
        self.calls = []
        self.ledger = runner.default_plan_review_ledger_path(self.root)
        self.receipt = self.ledger.parent / "approval.json"

    def execute(self, entry, prompt, root, **kwargs):
        self.calls.append(entry["resolved_model"])
        return {"ok": True, "exit_code": 0, "reply_text": json.dumps({
            "verdict": "PASS", "summary": "OK", "findings": [], "new_findings": [], "cross_examinations": []})}

    def review(self, *, resume=False):
        with patch.object(runner, "allocate_plan_review_quorum", return_value=self.quorum):
            return runner.run_automated_plan_cross_review(
                self.root, author_family="author", plan_id="plan-a", plan_markdown=_sample_grounded_plan_markdown(),
                cross_review_mode="always", write_set=["src/app.py"], now_ts=1000,
                receipt_output=self.receipt, executor_runner=self.execute, resume=resume)

    def gate(self, **options):
        return check_plan_approval_gate(
            receipt_path=self.receipt, ledger_path=self.ledger, require_ledger=True,
            project_root=self.root, plan_id="plan-a", expected_write_set=["src/app.py"],
            expected_review_scope="major", expected_audit_role_min_tiers={"REVIEW":"tier_s1","SUP":"tier_s1"},
            **{"effective_config": self.quorum["effective"], **options})

    def fail_first(self, occurrence, candidates):
        original = self.execute
        self.quorum["scanned_models"] = [
            dict(pool="standby", model_id=f"model-{i}", origin_family=family,
                 capability_tier=tier, tier_taxonomy_version=2)
            for i, (family, tier) in enumerate(candidates, 3)
        ]
        self.quorum["executors"].append(dict(self.quorum["executors"][0], pool="standby"))

        def execute(entry, *args, **kwargs):
            result = original(entry, *args, **kwargs)
            if entry["resolved_model"] == "model-0" and self.calls.count("model-0") == occurrence:
                raise TimeoutError()
            return result
        self.execute = execute

    def test_first_blind_replacement_requires_independent_s1(self):
        self.fail_first(1, [("family-3", "tier_s2"), ("author", "tier_s1"),
                            ("family-1", "tier_s1"), ("family-6", "tier_s1")])
        self.assertTrue(self.review()["approved"])
        self.assertTrue(self.gate()["ok"])
        self.assertEqual(self.calls.count("model-6"), 2)
        self.assertFalse(set(self.calls) & {"model-3", "model-4", "model-5"})
        plan = load_plan_review_ledger(self.ledger)["plans"]["plan-a"]
        self.assertEqual(plan[SHORTAGE_KEY]["s1_family"], "family-0")
        self.assertEqual(plan["s1_replacements"], {"r1": "family-6"})
        self.assertEqual(plan["r2_seat_roster"]["REVIEW-1"]["origin_family"], "family-6")

    def test_cross_replacement_can_reuse_vacated_family_but_not_actor(self):
        self.fail_first(2, [("family-0", "tier_s1")])
        self.assertTrue(self.review()["approved"])
        self.assertEqual(self.calls.count("model-3"), 1)
        self.assertTrue(self.gate()["ok"])

    def test_first_cross_replacement_keeps_original_blind_family(self):
        self.fail_first(2, [("family-3", "tier_s1")])
        self.assertTrue(self.review()["approved"])
        self.assertTrue(self.gate()["ok"])
        plan = load_plan_review_ledger(self.ledger)["plans"]["plan-a"]
        self.assertEqual(plan["s1_replacements"], {"r2": "family-3"})
        self.assertEqual(plan["r2_seat_roster"]["REVIEW-1"]["origin_family"], "family-3")

    def test_failed_cross_replacement_can_resume_with_fresh_s1_only(self):
        self.fail_first(2, [("family-3", "tier_s1")])
        first = self.execute

        def timeout_standby(entry, *args, **kwargs):
            result = first(entry, *args, **kwargs)
            if entry["resolved_model"] == "model-3":
                raise TimeoutError()
            return result

        self.execute = timeout_standby
        blocked = self.review()
        self.assertEqual(blocked["missing_seats"], ["REVIEW-1"])
        self.assertTrue(blocked["recoverable"])
        self.assertFalse(self.receipt.exists())
        self.quorum["formal_seats"][0].update(model="model-4", origin_family="family-4")
        self.assertTrue(self.review(resume=True)["approved"])
        self.assertTrue(self.gate()["ok"])
        self.assertEqual(len(self.calls), 8)
        plan = load_plan_review_ledger(self.ledger)["plans"]["plan-a"]
        self.assertEqual(plan["s1_replacements"], {"r2": "family-4"})
        self.assertEqual(plan["r2_seat_roster"]["REVIEW-1"]["actor_id"], "pool-0:model-4")

    def test_missing_cross_standby_blocks_and_resumes_only_missing_seat(self):
        self.fail_first(2, [("family-3", "tier_s2")])
        blocked = self.review()
        self.assertTrue(blocked["recoverable"])
        self.assertEqual(blocked["missing_seats"], ["REVIEW-1"])
        self.assertFalse(self.receipt.exists())
        self.assertTrue(self.review(resume=True)["approved"])
        self.assertEqual(len(self.calls), 7)

    def test_missing_blind_standby_resumes_with_new_s1_family(self):
        from dataclasses import replace
        self.fail_first(1, [("family-3", "tier_s2")])
        blocked = self.review()
        self.assertTrue(blocked["recoverable"])
        self.assertEqual(blocked["missing_seats"], ["REVIEW-1"])
        self.assertFalse(self.receipt.exists())
        self.quorum["formal_seats"][0].update(model="model-4", origin_family="family-4")
        self.quorum["shortage_decision"] = replace(self.quorum["shortage_decision"], s1_family="family-4")
        self.assertTrue(self.review(resume=True)["approved"])
        self.assertTrue(self.gate()["ok"])
        self.assertEqual(len(self.calls), 7)

    def test_readiness_uses_same_ordered_quorums_as_dispatch(self):
        from synodx.interfaces.cli import cli_self_host_status as status
        pools = [dict(pool=f"pool-{i}", usage_weight=1, ready_for_work=False,
                      ready_for_readonly_audit=True, probeable_for_readonly_audit=True,
                      verified_audit_families=[f"family-{i}"]) for i in range(3)]
        calls = []

        def select(root, **kwargs):
            calls.append(kwargs)
            if len(kwargs["audit_roles"]) == 2:
                return {"ok": False, "hold": {"code": "insufficient_distinct_audit_families"}}
            return {"ok": True}

        with patch.object(status, "select_seats", side_effect=select):
            block, ready = status._summarize_quorum_and_readiness(
                self.root, pools, self.quorum["config_view"], self.quorum["effective"],
                {}, [], {}, {}, {}, 1000)
        self.assertTrue(ready["cross_family_audit_ready"])
        self.assertEqual(block["audit_roles"], ["REVIEW-1", "REVIEW-2", "REVIEW-3"])
        self.assertEqual(block["min_reviewers"], 3)
        self.assertEqual([len(call["audit_roles"]) for call in calls], [2, 3])
        self.assertEqual(calls[1]["selection_policy"]["audit_role_min_tiers"]["REVIEW-1"], "tier_s1")
        self.assertTrue(all(c["probe_budget"] == 0 and not c["advisory_seats_enabled"] for c in calls))

    def test_full_gate(self):
        self.assertTrue(self.review()["approved"])
        self.assertEqual(len(self.calls), 6)
        plan = load_plan_review_ledger(self.ledger)["plans"]["plan-a"]
        self.assertEqual(plan["min_formal_seats"], 3)
        self.assertEqual(len(plan["r2_submissions"]), 3)
        self.assertTrue(self.gate()["ok"], self.gate())
        self.assertFalse(self.gate(effective_config=dict(self.quorum["effective"], s1_review_mode="legacy"))["ok"])
        bound = check_plan_approval_gate(receipt_path=self.receipt, project_root=self.root,
                                         effective_config=self.quorum["effective"])
        self.assertTrue(bound["ok"], bound)
        self.assertFalse(check_plan_approval_gate(receipt_path=self.receipt)["ok"])

    def test_two_s1_reviewers_never_need_a_supervisor(self):
        self.quorum["formal_seats"] = self.quorum["formal_seats"][:2]
        self.quorum["formal_seats"][1].update(seat="REVIEW-2", capability_tier="tier_s1")
        self.quorum["shortage_decision"] = ShortageDecision(
            self.quorum["policy_digest"], "scope-demo", "family-0", "full_s1", "b"*64, 1000, False)
        self.quorum["scope_resolution"].update(
            effective_audit_role_min_tiers={"REVIEW": "tier_s1", "SUP": "tier_s1"}, min_formal_seats=2)
        self.assertTrue(self.review()["approved"])
        self.assertTrue(self.gate()["ok"], self.gate())
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(sorted(json.loads(self.receipt.read_text())["required_seats"]), ["REVIEW-1", "REVIEW-2"])

    def test_receipt_tamper_and_disabled_policy_fail_closed(self):
        from synodx.storage.ledgers.store_locked_json import canonical_digest
        self.review()
        original = self.receipt.read_bytes()
        for change in ("missing", "wrong_tier", "family", "policy", "r2", "actor"):
            value = json.loads(original)
            if change == "missing":
                del value[SHORTAGE_KEY]
            elif change == "wrong_tier":
                value["r1_seats"][0]["capability_tier"] = "tier_s2"
            elif change == "family":
                value["r2_seats"][1]["origin_family"] = value["r2_seats"][0]["origin_family"]
            elif change == "policy":
                value[SHORTAGE_KEY]["policy_digest"] = "b" * 64
            elif change == "r2":
                value["r2_seats"].pop()
            else:
                value["r2_seats"][0]["seat"] = "SUP-1"
            del value["receipt_digest"]
            value["receipt_digest"] = canonical_digest(value)
            self.receipt.write_text(json.dumps(value), encoding="utf8")
            self.assertFalse(self.gate()["ok"], change)

    def test_allocation_never_spends_extra_budget_or_retries_non_shortage(self):
        from synodx.policy.plan_review.plan_shortage import allocate_review_group
        calls = []
        def allocate(roles, tiers, budget):
            calls.append((roles, tiers, budget))
            return {"ok": False, "hold": {"code": reason}, "probe_budget": {"remaining": 0}}
        for reason, mode, count in [
            ("invalid_request", "dual_s1_or_mixed", 1),
            ("insufficient_distinct_audit_families", "dual_s1", 1),
            ("insufficient_distinct_audit_families", "dual_s1_or_mixed", 2),
        ]:
            calls.clear()
            self.assertFalse(allocate_review_group(allocate, mode, 3)[0]["ok"])
            self.assertEqual(len(calls), count)
        self.assertEqual(calls[1][0], ("REVIEW-1", "REVIEW-2", "REVIEW-3"))
        self.assertEqual(calls[1][1]["REVIEW-1"], "tier_s1")
        self.assertEqual(calls[1][2], 0)

    def test_major_code_review_uses_same_quorum_and_excludes_authors(self):
        from synodx.policy.plan_review.working_tree_quorum_rules import evaluate_working_tree_result_quorum
        rows = [dict(role="REVIEW-"+str(n), tier=tier, family="family-"+str(n),
                     tier_taxonomy_version=2, ok=True, verdict="PASS", is_advisory=False)
                for n, tier in enumerate(["tier_s1", "tier_s2", "tier_s2"], 1)]
        def check(data, author="author", mode="dual_s1_or_mixed"):
            return evaluate_working_tree_result_quorum(
                dict(self.quorum["effective"], s1_review_mode=mode), data, [author],
                scope_res={"effective_scope": "major"})[0]
        self.assertTrue(check(rows))
        self.assertFalse(check(rows[:2]))
        self.assertFalse(check(rows, "family-2"))
        self.assertFalse(check(rows, mode="dual_s1"))
        self.assertFalse(check(rows, mode="legacy"))
        self.assertFalse(check([dict(r, tier="tier_s2") for r in rows]))
        self.assertTrue(check([dict(r, tier="tier_s1") for r in rows[:2]]))

    def test_configured_quorum_and_normal_pair_preference(self):
        from synodx.policy.quorum.dispatch_quorum import resolve_audit_seats
        from synodx.policy.plan_review.plan_shortage import allocate_review_group
        roles, q = resolve_audit_seats({"effective": self.quorum["effective"]})
        self.assertEqual(roles, ("REVIEW-1", "REVIEW-2"))
        self.assertEqual(q["supervisors"], 0)
        called = []
        def available(names, tiers, budget):
            called.append((names, tiers, budget))
            return {"ok": True}
        result, seats, why = allocate_review_group(available, "dual_s1_or_mixed", 2)
        self.assertTrue(result["ok"])
        self.assertEqual((seats, why), (roles, "full_s1"))
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0][1]["REVIEW"], "tier_s1")

    def test_normalization_and_legacy_policy(self):
        from synodx.policy.config.layered_config_manager import preview_config_patch
        from synodx.policy.quorum.dispatch_quorum import resolve_audit_seats
        with self.assertRaisesRegex(ValueError, "s1_review_mode_invalid"):
            preview_config_patch(self.root, {"s1_review_mode": "made_up"})
        old = preview_config_patch(self.root, {"s1_review_mode": "legacy"})["next_effective"]
        self.assertIn("SUP-1", resolve_audit_seats({"effective": old})[0])

    def test_fresh_probe_may_restore_two_flagships(self):
        from synodx.policy.plan_review.plan_shortage import allocate_review_group
        calls = []
        def recover(group, tiers, budget):
            calls.append((group, budget))
            if len(calls) == 1:
                return {"ok": False, "probe_budget": {"remaining": 1},
                        "hold": {"code": "insufficient_distinct_audit_families"}}
            return {"ok": True}
        _, roles, reason = allocate_review_group(recover, "dual_s1_or_mixed", 2)
        self.assertEqual([n for _, n in calls], [2, 1, 0])
        self.assertEqual(roles, ("REVIEW-1", "REVIEW-2"))
        self.assertEqual(reason, "full_s1")
