"""Unit tests for the pure stage review budget gate (in-memory dicts only)."""

import copy
import unittest

from synodx.policy.lifecycle.stage_review_budget import evaluate_stage_budget


def base_policy(**overrides):
    policy = {
        "stage": "implementation",
        "scope": "project-a",
        "version": 2,
        "cost_enabled": True,
        "cost_limit": 100,
        "time_limit": 60,
        "count_limit": 5,
        "max_revisions": 3,
        "max_stall": 2,
        "min_independent_evidence": 2,
        "required_formal_voters": ["reviewer-a", "reviewer-b"],
        "auto_approval_enabled": True,
    }
    policy.update(overrides)
    return policy


def base_state(**overrides):
    state = {
        "stage": "implementation",
        "scope": "project-a",
        "version": 2,
        "budget_state": "valid",
        "user_authorized": True,
        "blockers": [],
        "cost_used": 10,
        "time_used": 10,
        "count_used": 1,
        "cost_reserved": 5,
        "time_reserved": 5,
        "count_reserved": 1,
        "plan_approved": True,
        "implementation_authorized": True,
        "plan_reopened": False,
        "formal_votes": [
            {"voter": "reviewer-a", "verdict": "pass"},
            {"voter": "reviewer-b", "verdict": "pass"},
        ],
        "evidence": [
            {"evidence_id": "ev-1", "passed": True, "independent": True},
            {"evidence_id": "ev-2", "passed": True, "independent": True},
        ],
        "review_comments": ["clarify scope item"],
        "user_revision_allowed": True,
        "revision_count": 1,
        "stall_count": 0,
    }
    state.update(overrides)
    return state


class StageReviewBudgetTest(unittest.TestCase):
    def assertHold(self, result, reason=None):
        self.assertEqual(result["decision"], "hold")
        self.assertIsInstance(result["reason"], str)
        if reason is not None:
            self.assertEqual(result["reason"], reason)

    def assertAllow(self, result, action):
        self.assertEqual(result["decision"], "allow")
        self.assertEqual(result["reason"], f"{action}_allowed")

    def test_allow_all_actions_on_valid_snapshot(self):
        for action in ("submit", "revise", "approve"):
            with self.subTest(action=action):
                result = evaluate_stage_budget(
                    base_state(), base_policy(), action=action
                )
                self.assertAllow(result, action)

    def test_invalid_action_and_inputs_rejected(self):
        for action in ("unknown", "", None, 1, "cancel"):
            with self.subTest(action=action):
                self.assertHold(
                    evaluate_stage_budget(base_state(), base_policy(), action=action),
                    "invalid_action",
                )
        self.assertHold(
            evaluate_stage_budget(None, base_policy(), action="submit"),
            "invalid_input",
        )
        self.assertHold(
            evaluate_stage_budget(base_state(), [], action="submit"),
            "invalid_input",
        )

    def test_identity_scope_version_and_stage_isolation(self):
        cases = (
            ({"stage": "design"}, "stage_mismatch"),
            ({"stage": "unknown"}, "invalid_state"),
            ({"scope": "project-b"}, "scope_mismatch"),
            ({"version": 3}, "version_mismatch"),
            ({"version": True}, "invalid_state"),
        )
        for override, reason in cases:
            for action in ("submit", "revise", "approve"):
                with self.subTest(action=action, override=override):
                    result = evaluate_stage_budget(
                        base_state(**override), base_policy(), action=action
                    )
                    self.assertHold(result, reason)

    def test_missing_and_unknown_fields_rejected(self):
        state = base_state()
        del state["user_authorized"]
        self.assertHold(
            evaluate_stage_budget(state, base_policy(), action="submit"),
            "missing_state_field",
        )
        state = base_state(extra="x")
        self.assertHold(
            evaluate_stage_budget(state, base_policy(), action="submit"),
            "unknown_state_field",
        )
        policy = base_policy()
        del policy["cost_enabled"]
        self.assertHold(
            evaluate_stage_budget(base_state(), policy, action="submit"),
            "missing_policy_field",
        )
        policy = base_policy(extra="x")
        self.assertHold(
            evaluate_stage_budget(base_state(), policy, action="submit"),
            "unknown_policy_field",
        )

    def test_user_authorization_required_for_every_action(self):
        for action in ("submit", "revise", "approve"):
            for value in (False, 1, "yes"):
                with self.subTest(action=action, value=value):
                    state = base_state(user_authorized=value)
                    result = evaluate_stage_budget(
                        state, base_policy(), action=action
                    )
                    if value is False:
                        self.assertHold(result, "user_authorization_missing")
                    else:
                        self.assertHold(result, "invalid_state")

    def test_budget_state_must_be_valid(self):
        for action in ("submit", "revise", "approve"):
            for value in ("unknown", "exhausted", "invalid"):
                with self.subTest(action=action, value=value):
                    state = base_state(budget_state=value)
                    result = evaluate_stage_budget(
                        state, base_policy(), action=action
                    )
                    self.assertHold(result, "budget_state_invalid")

    def test_blockers_block_all_actions(self):
        for action in ("submit", "revise", "approve"):
            with self.subTest(action=action):
                state = base_state(blockers=["blocker-1"])
                result = evaluate_stage_budget(
                    state, base_policy(), action=action
                )
                expected = "blocker_present" if action == "approve" else "pending_blocker"
                self.assertHold(result, expected)
        self.assertHold(
            evaluate_stage_budget(
                base_state(blockers=[{"id": "b"}]), base_policy(), action="approve"
            ),
            "invalid_state",
        )

    def test_budget_limits_include_reserved_for_all_dimensions(self):
        cases = (
            ("cost", {"cost_used": 96, "cost_reserved": 5}, "cost_budget_exceeded"),
            ("time", {"time_used": 56, "time_reserved": 5}, "time_budget_exceeded"),
            ("count", {"count_used": 4, "count_reserved": 2}, "count_budget_exceeded"),
        )
        for name, override, reason in cases:
            with self.subTest(dimension=name):
                result = evaluate_stage_budget(
                    base_state(**override), base_policy(), action="approve"
                )
                self.assertHold(result, reason)
        exactly = evaluate_stage_budget(
            base_state(cost_used=95, cost_reserved=5), base_policy(), action="approve"
        )
        self.assertAllow(exactly, "approve")

    def test_budget_types_reject_bool_float_and_negative(self):
        int_fields = (
            "version", "cost_used", "time_used", "count_used",
            "cost_reserved", "time_reserved", "count_reserved",
            "revision_count", "stall_count",
        )
        for field in int_fields:
            for value in (True, False, 1.0, "1", -1, None):
                with self.subTest(field=field, value=value):
                    result = evaluate_stage_budget(
                        base_state(**{field: value}), base_policy(), action="submit"
                    )
                    self.assertHold(result, "invalid_state")
        policy_fields = (
            "version", "cost_limit", "time_limit", "count_limit",
            "max_revisions", "max_stall", "min_independent_evidence",
        )
        for field in policy_fields:
            for value in (True, False, 1.0, "1", -1, None):
                with self.subTest(field=field, value=value):
                    result = evaluate_stage_budget(
                        base_state(), base_policy(**{field: value}), action="submit"
                    )
                    self.assertHold(result)

    def test_cost_disabled_requires_explicit_boolean_marker(self):
        for value in (None, 0, 1, "false"):
            with self.subTest(value=value):
                result = evaluate_stage_budget(
                    base_state(),
                    base_policy(cost_enabled=value),
                    action="submit",
                )
                self.assertHold(result)
        result = evaluate_stage_budget(
            base_state(cost_used=0, cost_reserved=0),
            base_policy(cost_enabled=False, cost_limit=0),
            action="submit",
        )
        self.assertAllow(result, "submit")

    def test_disabled_cost_cannot_coexist_with_charge_or_reservation(self):
        self.assertHold(evaluate_stage_budget(
            base_state(), base_policy(cost_enabled=False), action="submit"), "disabled_cost_must_be_zero")

    def test_explicit_formal_dissent_blocks_approval(self):
        state = base_state()
        state["formal_votes"].append({"voter": "other", "verdict": "fail"})
        self.assertHold(evaluate_stage_budget(state, base_policy(), action="approve"), "formal_dissent")

    def test_submit_requires_prior_approval_and_authorization(self):
        self.assertHold(
            evaluate_stage_budget(
                base_state(plan_approved=False), base_policy(), action="submit"
            ),
            "submit_plan_not_approved",
        )
        self.assertHold(
            evaluate_stage_budget(
                base_state(implementation_authorized=False),
                base_policy(),
                action="submit",
            ),
            "submit_not_implementation_authorized",
        )
        self.assertHold(
            evaluate_stage_budget(
                base_state(plan_reopened=True), base_policy(), action="submit"
            ),
            "plan_reopen_forbidden",
        )

    def test_revise_requires_comments_permission_and_limits(self):
        self.assertHold(
            evaluate_stage_budget(
                base_state(review_comments=[]), base_policy(), action="revise"
            ),
            "revision_comments_missing",
        )
        self.assertHold(
            evaluate_stage_budget(
                base_state(user_revision_allowed=False),
                base_policy(),
                action="revise",
            ),
            "revision_not_allowed",
        )
        self.assertHold(
            evaluate_stage_budget(
                base_state(revision_count=3), base_policy(), action="revise"
            ),
            "revision_limit_reached",
        )
        self.assertHold(
            evaluate_stage_budget(
                base_state(stall_count=2), base_policy(), action="revise"
            ),
            "stall_limit_reached",
        )
        allowed = evaluate_stage_budget(
            base_state(revision_count=2, stall_count=1),
            base_policy(),
            action="revise",
        )
        self.assertAllow(allowed, "revise")

    def test_zero_revision_limit_allows_first_submit_and_same_version_approval(self):
        policy = base_policy(max_revisions=0)
        state = base_state(revision_count=0)
        self.assertAllow(
            evaluate_stage_budget(state, policy, action="submit"), "submit"
        )
        self.assertAllow(
            evaluate_stage_budget(state, policy, action="approve"), "approve"
        )
        self.assertHold(
            evaluate_stage_budget(state, policy, action="revise"),
            "revision_limit_reached",
        )

    def test_reaching_revision_limit_does_not_block_same_version_approval(self):
        policy = base_policy(max_revisions=2)
        state = base_state(revision_count=2)
        self.assertAllow(
            evaluate_stage_budget(state, policy, action="approve"), "approve"
        )
        self.assertHold(
            evaluate_stage_budget(state, policy, action="revise"),
            "revision_limit_reached",
        )

    def test_zero_stall_and_zero_evidence_limits_rejected(self):
        self.assertHold(
            evaluate_stage_budget(
                base_state(), base_policy(max_stall=0), action="revise"
            ),
            "invalid_max_stall",
        )
        self.assertHold(
            evaluate_stage_budget(
                base_state(),
                base_policy(min_independent_evidence=0),
                action="approve",
            ),
            "invalid_min_evidence",
        )
        for value in (False, 0, -1, 1.0):
            with self.subTest(value=value):
                self.assertHold(
                    evaluate_stage_budget(
                        base_state(),
                        base_policy(min_independent_evidence=value),
                        action="approve",
                    )
                )

    def test_approve_requires_auto_approval_and_formal_votes(self):
        self.assertHold(
            evaluate_stage_budget(
                base_state(),
                base_policy(auto_approval_enabled=False),
                action="approve",
            ),
            "auto_approval_disabled",
        )
        missing_vote = base_state(formal_votes=[{"voter": "reviewer-a", "verdict": "pass"}])
        self.assertHold(
            evaluate_stage_budget(missing_vote, base_policy(), action="approve"),
            "formal_votes_incomplete",
        )
        failed_vote = base_state(formal_votes=[
            {"voter": "reviewer-a", "verdict": "pass"},
            {"voter": "reviewer-b", "verdict": "fail"},
        ])
        self.assertHold(
            evaluate_stage_budget(failed_vote, base_policy(), action="approve"),
            "formal_votes_incomplete",
        )
        unknown_vote = base_state(formal_votes=[
            {"voter": "reviewer-a", "verdict": "unknown"},
            {"voter": "reviewer-b", "verdict": "pass"},
        ])
        self.assertHold(
            evaluate_stage_budget(unknown_vote, base_policy(), action="approve"),
            "unknown_formal_vote_verdict",
        )
        conflicting = base_state(formal_votes=[
            {"voter": "reviewer-a", "verdict": "pass"},
            {"voter": "reviewer-a", "verdict": "fail"},
            {"voter": "reviewer-b", "verdict": "pass"},
        ])
        self.assertHold(
            evaluate_stage_budget(conflicting, base_policy(), action="approve"),
            "formal_vote_conflict",
        )
        duplicate_same = base_state(formal_votes=[
            {"voter": "reviewer-a", "verdict": "pass"},
            {"voter": "reviewer-a", "verdict": "pass"},
            {"voter": "reviewer-b", "verdict": "pass"},
        ])
        self.assertAllow(
            evaluate_stage_budget(duplicate_same, base_policy(), action="approve"),
            "approve",
        )

    def test_approve_requires_unique_independent_passing_evidence(self):
        duplicate = base_state(evidence=[
            {"evidence_id": "ev-1", "passed": True, "independent": True},
            {"evidence_id": "ev-1", "passed": True, "independent": True},
        ])
        self.assertHold(
            evaluate_stage_budget(duplicate, base_policy(), action="approve"),
            "evidence_insufficient",
        )
        non_independent = base_state(evidence=[
            {"evidence_id": "ev-1", "passed": True, "independent": True},
            {"evidence_id": "ev-2", "passed": True, "independent": False},
        ])
        self.assertHold(
            evaluate_stage_budget(non_independent, base_policy(), action="approve"),
            "evidence_insufficient",
        )
        failed = base_state(evidence=[
            {"evidence_id": "ev-1", "passed": True, "independent": True},
            {"evidence_id": "ev-2", "passed": False, "independent": True},
        ])
        self.assertHold(
            evaluate_stage_budget(failed, base_policy(), action="approve"),
            "evidence_insufficient",
        )
        conflict = base_state(evidence=[
            {"evidence_id": "ev-1", "passed": True, "independent": True},
            {"evidence_id": "ev-1", "passed": False, "independent": True},
            {"evidence_id": "ev-2", "passed": True, "independent": True},
        ])
        self.assertHold(
            evaluate_stage_budget(conflict, base_policy(), action="approve"),
            "evidence_conflict",
        )
        bad_bool = base_state(evidence=[
            {"evidence_id": "ev-1", "passed": 1, "independent": True},
            {"evidence_id": "ev-2", "passed": True, "independent": True},
        ])
        self.assertHold(
            evaluate_stage_budget(bad_bool, base_policy(), action="approve"),
            "invalid_state",
        )

    def test_validation_rejects_malformed_collections(self):
        for field in ("formal_votes", "evidence", "review_comments"):
            with self.subTest(field=field):
                self.assertHold(
                    evaluate_stage_budget(
                        base_state(**{field: "not-a-list"}),
                        base_policy(),
                        action="approve",
                    )
                )
        bad_comment = base_state(review_comments=[""])
        self.assertHold(
            evaluate_stage_budget(bad_comment, base_policy(), action="revise"),
            "invalid_state",
        )

    def test_pure_function_does_not_mutate_inputs(self):
        state = base_state()
        policy = base_policy()
        state_before = copy.deepcopy(state)
        policy_before = copy.deepcopy(policy)
        for action in ("submit", "revise", "approve"):
            evaluate_stage_budget(state, policy, action=action)
        self.assertEqual(state, state_before)
        self.assertEqual(policy, policy_before)


if __name__ == "__main__":
    unittest.main()
