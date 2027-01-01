"""Cross-module acceptance tests for review tiers, quorum seats, and lookback proofs."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from synodx.policy.lifecycle.lookback_contract_policy import (
    COMPLETENESS_MANIFEST_SCHEMA, EXIT_DRIFT, EXIT_UNVERIFIED, compute_lookback_exit,
    evaluate_dogfood_proof_binding, find_unverified_manifest_capabilities,
    summarize_principle_quality, validate_completeness_manifest)
from synodx.policy.plan_review.plan_shortage import (
    DUAL_SEATS, SHORTAGE_SEATS, allocate_review_group, enabled as shortage_enabled,
    review_group_tiers, reviewer_roles)
from synodx.policy.plan_review.review_scope_cascade_rules import (
    RoutineReviewScopePolicyError, is_advisory_only_code_scope_eligible,
    is_canonical_review_seat, validate_formal_plan_seats, validate_plan_scope_invariants)
from synodx.policy.plan_review.routine_review_scope_policy import (
    default_routine_package_review_policy, resolve_effective_review_scope)
from synodx.policy.plan_review.working_tree_quorum_rules import (
    classify_seat_row, evaluate_working_tree_entry_quorum,
    evaluate_working_tree_result_quorum, is_single_reviewer_scope_eligible,
    resolve_working_tree_formal_floors)
from synodx.policy.quorum.family_quorum_policy import (
    compute_tainted_origins, revalidate_quorum_state)
from tests.fixtures_quorum_tiers import make_author_attempt, make_vote


def _effective_config(*, policy=None, **overrides):
    routine = default_routine_package_review_policy()
    routine.update({"min_formal_seats": 1, "milestone_enabled": True,
                    "milestone_max_write_set_files": 24, "milestone_min_formal_seats": 1})
    routine.update(policy or {})
    cfg = {"audit_quorum_shortage_strategy": "advisory_plus_1r1s",
           "advisory_seats_enabled": True, "advisory_seat_count": 1,
           "quorum_min_reviewers": 2, "quorum_min_supervisors": 1,
           "plan_cross_review_mode": "on_disagreement",
           "protected_paths": ["AGENTS.md"], "tier_taxonomy_version": 2,
           "routine_package_review_policy": routine}
    cfg.update(overrides)
    return cfg


def _row(role, family, tier, *, advisory=False):
    return {"role": role, "ok": True, "family": family, "tier": tier,
            "tier_taxonomy_version": 2, "advisory_only": advisory,
            "voting_weight": 0 if advisory else 1,
            "verdict": "CLEAR" if advisory else "PASS"}


class AuditTierQuorumAcceptanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def _scope(self, effective, name="routine"):
        return resolve_effective_review_scope(
            effective, requested_scope=name, raw_write_set=["src/a.py"], project_root=self.root)

    def test_l1_l2_single_reviewer_depth_and_no_supervisor(self):
        effective = _effective_config()
        for name, depth in (("routine", "lightweight"), ("milestone", "deep")):
            scope = self._scope(effective, name)
            self.assertEqual((scope["effective_scope"], scope["review_depth"],
                              scope["min_formal_seats"]), (name, depth, 1))
            self.assertEqual(scope["effective_cross_review_mode"], "on_disagreement")
            self.assertFalse(scope["escalated_to_major"])
            self.assertTrue(is_single_reviewer_scope_eligible(effective, scope))
            seats = validate_formal_plan_seats(["REVIEW-1"], min_formal_seats=1)
            self.assertEqual(validate_plan_scope_invariants(
                review_scope=name, review_depth=depth, min_formal_seats=1,
                cross_review_mode="on_disagreement", required_seats=seats), ["REVIEW-1"])
            self.assertEqual(resolve_working_tree_formal_floors(
                effective, formal_roles=["REVIEW-1"], scope_res=scope), (1, 0, True))
            evaluate_working_tree_entry_quorum(effective, ["REVIEW-1"], scope_res=scope)
            with self.assertRaisesRegex(ValueError, "single_reviewer_must_be_review_role"):
                evaluate_working_tree_entry_quorum(effective, ["SUP-1"], scope_res=scope)

    def test_same_origin_and_zero_weight_advisory_cannot_count_formal(self):
        effective = _effective_config()
        scope = self._scope(effective)
        advisory = _row("ADVISORY-1", "fam-author", "tier_s1", advisory=True)
        self.assertEqual(classify_seat_row(advisory), ("advisory", None))
        ok, distinct, collision, _ = evaluate_working_tree_result_quorum(
            effective, [advisory], ["fam-author"], scope_res=scope)
        self.assertFalse(ok)
        self.assertEqual((distinct, collision), ([], False))
        zero_weight_formal = _row("REVIEW-1", "fam-review", "tier_s1", advisory=True)
        self.assertEqual(classify_seat_row(zero_weight_formal),
                         (None, "review_receipt_integrity_failed"))
        self.assertFalse(evaluate_working_tree_result_quorum(
            effective, [zero_weight_formal], ["fam-author"], scope_res=scope)[0])
        tainted = compute_tainted_origins([make_author_attempt(
            origin_family="family_alpha", actor_id="actor-1", session_id="sess-1")])
        vote = make_vote("v-1", "REVIEW-SPEC", "family_alpha", "actor-1", "sess-1",
                         "PASS", "input-digest", "policy-digest")
        state = revalidate_quorum_state([vote], [], tainted, "input-digest",
            "policy-digest", [], audit_seats=("REVIEW-SPEC",), min_audit_rank=2)
        self.assertFalse(state["quorum_passed"])
        self.assertEqual(state["counted_votes"], {})
        self.assertEqual(state["retired_votes"][0]["reason"], "tainted_author_origin")

    def test_major_shortage_may_use_three_reviewers_without_supervisor(self):
        config = _effective_config(s1_review_mode="dual_s1_or_mixed",
                                   plan_cross_review_mode="always")
        scope = self._scope(config, "major")
        self.assertEqual((scope["effective_scope"], scope["review_depth"],
                          scope["min_formal_seats"]), ("major", "deep", 2))
        self.assertTrue(shortage_enabled(config))
        self.assertTrue(reviewer_roles(config, SHORTAGE_SEATS, scope))
        dual_only = _effective_config(s1_review_mode="dual_s1",
                                      plan_cross_review_mode="always")
        self.assertFalse(reviewer_roles(dual_only, SHORTAGE_SEATS, scope))
        rows = [_row("REVIEW-1", "f1", "tier_s1"), _row("REVIEW-2", "f2", "tier_s2"),
                _row("REVIEW-3", "f3", "tier_s2")]
        self.assertEqual(review_group_tiers(rows, config, scope), (True, None))
        self.assertEqual(review_group_tiers([{**rows[0], "tier": "tier_s2"}, *rows[1:]],
                                            config, scope),
                         (False, "review_receipt_tier_invalid"))
        self.assertTrue(evaluate_working_tree_result_quorum(
            config, rows, ["author-family"], scope_res=scope)[0])
        calls = []

        def available(seats, tiers, budget):
            calls.append((tuple(seats), dict(tiers), budget))
            if len(calls) == 1:
                return {"ok": False, "hold": {"code": "insufficient_distinct_audit_families"},
                        "probe_budget": {"remaining": 0}}
            return {"ok": True}

        outcome, seats, reason = allocate_review_group(available, "dual_s1_or_mixed", 2)
        self.assertTrue(outcome["ok"])
        self.assertEqual(seats, SHORTAGE_SEATS)
        self.assertEqual(reason, "insufficient_distinct_audit_families")
        self.assertTrue(all(is_canonical_review_seat(seat) for seat in seats))
        self.assertEqual(calls[0][0], DUAL_SEATS)
        self.assertEqual(calls[1][1], {"REVIEW": "tier_s2", "SUP": "tier_s1",
                                       "REVIEW-1": "tier_s1"})

    def test_optional_advisory_versus_strict_mode(self):
        advisory_policy = {"routine_plan_review_mode": "advisory_only",
                           "routine_code_review_mode": "advisory_only"}
        optional = _effective_config(policy=advisory_policy)
        scope = self._scope(optional)
        self.assertEqual((scope["routine_plan_review_mode"],
                          scope["routine_code_review_mode"], scope["plan_min_formal_seats"],
                          scope["code_min_formal_seats"]),
                         ("advisory_only", "advisory_only", 0, 0))
        self.assertTrue(is_advisory_only_code_scope_eligible(optional, scope))
        evaluate_working_tree_entry_quorum(optional, ["ADVISORY-1"], scope_res=scope)
        disabled = _effective_config(policy=advisory_policy, advisory_seats_enabled=False)
        disabled_scope = self._scope(disabled)
        self.assertEqual((disabled_scope["routine_plan_review_mode"],
                          disabled_scope["routine_code_review_mode"],
                          disabled_scope["plan_min_formal_seats"]), ("formal", "formal", 1))
        self.assertFalse(is_advisory_only_code_scope_eligible(disabled, disabled_scope))
        with self.assertRaisesRegex(ValueError, "advisory_seats_disabled"):
            evaluate_working_tree_entry_quorum(disabled, ["ADVISORY-1"],
                                               scope_res=disabled_scope)
        strict = _effective_config(audit_quorum_shortage_strategy="strict_hold",
                                   policy=advisory_policy)
        strict_scope = self._scope(strict)
        self.assertEqual((strict_scope["min_formal_seats"],
                          strict_scope["routine_plan_review_mode"],
                          strict_scope["code_min_formal_seats"]), (2, "formal", 2))
        self.assertFalse(is_single_reviewer_scope_eligible(strict, strict_scope))
        self.assertEqual(resolve_working_tree_formal_floors(
            strict, formal_roles=["REVIEW-1"], scope_res=strict_scope), (2, 1, False))
        with self.assertRaisesRegex(ValueError, "insufficient_formal_audit_roles"):
            evaluate_working_tree_entry_quorum(strict, ["REVIEW-1"], scope_res=strict_scope)
        with self.assertRaisesRegex(ValueError, "formal_audit_roles_required"):
            evaluate_working_tree_entry_quorum(strict, ["ADVISORY-1"], scope_res=strict_scope)

    def test_lookback_missing_and_stale_proofs_never_pass(self):
        capability = {"capability_id": "cap_a", "scoped_paths": ["synodx/a.py"]}
        missing_norm, missing_findings = validate_completeness_manifest(
            {"schema": COMPLETENESS_MANIFEST_SCHEMA, "capabilities": [capability]})
        self.assertEqual(missing_findings, [])
        self.assertEqual(find_unverified_manifest_capabilities(missing_norm), ["cap_a"])
        stale_proof = {"capability_id": "cap_a",
                       "artifact_schema": "working-tree-audit-receipt/1",
                       "artifact_path": "receipts/r1.json", "artifact_digest": "2" * 64,
                       "code_anchor_commit": "a" * 40, "artifact_code_anchor_commit": "c" * 40,
                       "scoped_tree_sha256": "1" * 64,
                       "artifact_scoped_tree_sha256": "1" * 64,
                       "audited_write_set": ["synodx/a.py"]}
        stale_norm, stale_findings = validate_completeness_manifest(
            {"schema": COMPLETENESS_MANIFEST_SCHEMA, "capabilities": [capability],
             "dogfood_proofs": [stale_proof]})
        self.assertEqual(stale_norm["dogfood_proofs"], [])
        self.assertTrue(any(f["code"] == "manifest_invalid_dogfood_proof"
                            for f in stale_findings))
        self.assertEqual(find_unverified_manifest_capabilities(stale_norm), ["cap_a"])
        missing = evaluate_dogfood_proof_binding(
            capability_id="cap_a", artifact_anchor_commit=None, proof_anchor_commit=None,
            head_commit="b" * 40, is_ancestor_with_empty_diff=False,
            tree_sha_artifact=None, tree_sha_proof=None, tree_sha_live=None)
        self.assertEqual((missing["status"], missing["verified"]),
                         ("unverified_no_dogfood_proof", False))
        stale = evaluate_dogfood_proof_binding(
            capability_id="cap_a", artifact_anchor_commit="a" * 40,
            proof_anchor_commit="a" * 40, head_commit="b" * 40,
            is_ancestor_with_empty_diff=False, tree_sha_artifact="1" * 64,
            tree_sha_proof="1" * 64, tree_sha_live="1" * 64)
        self.assertEqual((stale["status"], stale["verified"]), ("drift", False))
        principle = summarize_principle_quality(
            thin_hard_kernel="pass", pluggable_soft_plugins="pass",
            intra_task_freedom="pass")
        self.assertEqual(compute_lookback_exit(
            {"axis2_manifest": {"status": "unverified"}}, principle, mode="fast"),
            ("unverified", EXIT_UNVERIFIED))
        self.assertEqual(compute_lookback_exit(
            {"axis2_manifest": {"status": "drift"}}, principle, mode="full"),
            ("drift", EXIT_DRIFT))


if __name__ == "__main__":
    unittest.main()
