"""Tests for Layer 2 plan cross-review policy and Layer 3 locked store."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx import plan_cross_review_policy as policy
from synodx import store_plan_cross_review as store
from synodx.plan_cross_review_engine import (
    PlanCrossReviewEngineError,
    check_plan_approval_gate,
    finalize_plan_review,
    freeze_plan_candidate,
    register_r2_replacement_seat,
    seal_r1_and_start_r2,
    start_blind_round1,
    submit_r1_review,
    submit_r2_cross_review,
)
from synodx.plan_cross_review_policy import (
    ALLOWED_TRANSITIONS,
    PLAN_STATES,
    TERMINAL_STATES,
    PlanCrossReviewPolicyError,
    evaluate_plan_convergence,
    normalize_finding,
    normalize_r1_submission,
    normalize_r2_submission,
    normalize_semantic_anchor,
    round_visibility,
    select_cross_review_seats,
    should_trigger_r2,
    validate_state_transition,
)
from synodx.store_locked_json import canonical_digest
from synodx.store_plan_cross_review import (
    PLAN_LEDGER_SCHEMA,
    PlanCrossReviewCorruptError,
    PlanCrossReviewLockError,
    empty_plan_review_ledger,
    load_plan_approval_receipt,
    load_plan_review_ledger,
    mutate_plan_review_ledger,
    save_plan_review_ledger,
    validate_plan_review_ledger,
    write_plan_approval_receipt,
)

PLAN_SHA = "a" * 64
BASE_COMMIT = "b" * 40
BUNDLE_SHA = "c" * 64
GOAL_DIGEST = "d" * 64


def _anchor(plan_id: str = "plan-1", **overrides: object) -> dict:
    value = {
        "schema": "semantic-anchor/1",
        "plan_id": plan_id,
        "plan_sha256": PLAN_SHA,
        "base_commit": BASE_COMMIT,
        "goal_digest": GOAL_DIGEST,
        "acceptance_criteria": ["all required gates pass"],
        "non_goals": ["unrelated refactor"],
    }
    value.update(overrides)
    return value


def _finding(finding_id: str = "F1", severity: str = "Blocker", **overrides: object) -> dict:
    value = {
        "finding_id": finding_id,
        "severity": severity,
        "category": "contract",
        "claim": "missing required guard",
        "evidence": "line 1",
        "suggested_fix": "add guard",
    }
    value.update(overrides)
    return value


def _r1(seat: str = "REVIEW-1", family: str = "family-a",
        verdict: str = "PASS", findings: list[dict] | None = None,
        **overrides: object) -> dict:
    value = {
        "seat": seat,
        "origin_family": family,
        "actor_id": f"actor-{seat}",
        "capability_tier": "tier_s1",
        "plan_sha256": PLAN_SHA,
        "verdict": verdict,
        "findings": findings or [],
    }
    value.update(overrides)
    return value


def _r2(seat: str = "REVIEW-1", family: str = "family-a",
        verdict: str = "PASS", cross_examinations: list[dict] | None = None,
        new_findings: list[dict] | None = None, **overrides: object) -> dict:
    value = {
        "seat": seat,
        "origin_family": family,
        "actor_id": f"actor-{seat}",
        "capability_tier": "tier_s1",
        "plan_sha256": PLAN_SHA,
        "r1_bundle_sha256": BUNDLE_SHA,
        "verdict": verdict,
        "cross_examinations": cross_examinations or [],
        "new_findings": new_findings or [],
    }
    value.update(overrides)
    return value


def _plan_record(state: str = "r1_blind", **overrides: object) -> dict:
    record = {
        "plan_id": "plan-1",
        "plan_sha256": PLAN_SHA,
        "state": state,
        "cross_review_mode": "on_disagreement",
        "required_seats": ["REVIEW-1", "REVIEW-2", "SUP-1"],
        "anchor": _anchor(),
        "r1_submissions": [],
        "r2_submissions": [],
    }
    record.update(overrides)
    return record


def _valid_ledger_plan(plan_id: str = "plan-1", **overrides: object) -> dict:
    plan = {
        "plan_id": plan_id,
        "state": "draft",
        "anchor": _anchor(plan_id),
        "tainted_families": ["author-family"],
        "required_seats": ["REVIEW-1", "REVIEW-2"],
        "cross_review_mode": "on_disagreement",
        "r1_submissions": [],
        "r2_submissions": [],
    }
    plan.update(overrides)
    return plan


def _valid_receipt(**overrides: object) -> dict:
    body = {
        "schema": "plan-approval-receipt/1",
        "plan_id": "plan-1",
        "plan_sha256": PLAN_SHA,
        "base_commit": BASE_COMMIT,
        "status": "approved",
        "open_blocker_ids": [],
        "r1_bundle_sha256": BUNDLE_SHA,
        "tainted_families": ["author-family"],
        "r1_seats": [{"seat": "REVIEW-1", "origin_family": "family-a"}],
        "r2_seats": [],
    }
    body.update(overrides)
    body.pop("receipt_digest", None)
    body["receipt_digest"] = canonical_digest(body)
    return body


class StateMachineTests(unittest.TestCase):
    def test_all_allowed_transitions_pass(self) -> None:
        self.assertEqual(set(ALLOWED_TRANSITIONS), set(PLAN_STATES))
        for current, next_states in ALLOWED_TRANSITIONS.items():
            for next_state in next_states:
                validate_state_transition(current, next_state)

    def test_invalid_transitions_raise_code(self) -> None:
        invalid = [
            ("draft", "r1_blind"), ("draft", "approved"), ("frozen", "r2_cross"),
            ("frozen", "approved"), ("r1_blind", "draft"), ("r1_blind", "frozen"),
            ("r2_cross", "r1_blind"), ("approved", "draft"), ("approved", "r1_blind"),
            ("changes_requested", "r2_cross"), ("superseded", "approved"),
        ]
        for current, next_state in invalid:
            with self.assertRaises(PlanCrossReviewPolicyError) as caught:
                validate_state_transition(current, next_state)
            self.assertEqual(caught.exception.code, "invalid_state_transition")

    def test_terminal_states_cannot_return_to_active_review(self) -> None:
        active = {"draft", "frozen", "r1_blind", "r2_cross", "approved", "changes_requested"}
        for terminal in TERMINAL_STATES:
            for target in active - {terminal}:
                with self.assertRaises(PlanCrossReviewPolicyError):
                    validate_state_transition(terminal, target)
        for target in PLAN_STATES:
            with self.assertRaises(PlanCrossReviewPolicyError):
                validate_state_transition("gc_archived", target)


class AnchorAndFindingTests(unittest.TestCase):
    def test_anchor_defaults_non_goals_and_schema(self) -> None:
        raw = _anchor()
        raw.pop("schema")
        raw.pop("non_goals")
        normalized = normalize_semantic_anchor(raw)
        self.assertEqual(normalized["schema"], "semantic-anchor/1")
        self.assertEqual(normalized["non_goals"], [])
        self.assertEqual(normalized["plan_id"], "plan-1")

    def test_anchor_rejects_bad_schema_digest_and_criteria(self) -> None:
        bad_values = [
            (_anchor(schema="wrong/1"), "invalid_semantic_anchor_schema"),
            (_anchor(plan_sha256="short"), "invalid_semantic_anchor_plan_sha256"),
            (_anchor(base_commit="short"), "invalid_semantic_anchor_base_commit"),
            (_anchor(goal_digest=""), "invalid_semantic_anchor_goal_digest"),
            (_anchor(acceptance_criteria=[]), "invalid_semantic_anchor_acceptance_criteria"),
            (_anchor(non_goals="none"), "invalid_semantic_anchor_non_goals"),
        ]
        for value, code in bad_values:
            with self.assertRaises(PlanCrossReviewPolicyError) as caught:
                normalize_semantic_anchor(value)
            self.assertEqual(caught.exception.code, code)

    def test_finding_valid_and_invalid(self) -> None:
        normalized = normalize_finding(_finding())
        self.assertEqual(normalized["finding_id"], "F1")
        self.assertEqual(normalized["severity"], "Blocker")
        for overrides in (
            {"finding_id": ""}, {"severity": "Critical"}, {"category": ""},
            {"claim": ""}, {"evidence": ""}, {"suggested_fix": ""},
        ):
            with self.assertRaises(PlanCrossReviewPolicyError):
                normalize_finding(_finding(**overrides))


class R1SubmissionTests(unittest.TestCase):
    def _normalize(self, submission: dict, existing: list[dict] | None = None,
                   tainted: set[str] | None = None) -> dict:
        return normalize_r1_submission(
            submission,
            expected_plan_sha256=PLAN_SHA,
            tainted_families=tainted or {"author-family"},
            existing_submissions=existing or [],
            required_seats=("REVIEW-1", "REVIEW-2"),
        )

    def test_valid_submission_and_findings_normalized(self) -> None:
        submitted = _r1(findings=[_finding()], pool="pool-a", model="model-a")
        normalized = self._normalize(submitted)
        self.assertEqual(normalized["seat"], "REVIEW-1")
        self.assertEqual(normalized["findings"][0]["finding_id"], "F1")
        self.assertEqual(normalized["pool"], "pool-a")
        self.assertEqual(normalized["model"], "model-a")

    def test_tainted_author_origin_rejected(self) -> None:
        with self.assertRaises(PlanCrossReviewPolicyError) as caught:
            self._normalize(_r1(family="author-family"))
        self.assertEqual(caught.exception.code, "tainted_author_origin")

    def test_sibling_family_collision_and_duplicate_seat(self) -> None:
        existing = [self._normalize(_r1("REVIEW-1", "family-a"))]
        with self.assertRaises(PlanCrossReviewPolicyError) as same_family:
            self._normalize(_r1("REVIEW-2", "family-a"), existing)
        self.assertEqual(same_family.exception.code, "sibling_family_collision")
        with self.assertRaises(PlanCrossReviewPolicyError) as duplicate:
            self._normalize(_r1("REVIEW-1", "family-b"), existing)
        self.assertEqual(duplicate.exception.code, "duplicate_seat_submission")

    def test_weak_tier_stale_digest_and_unknown_family_rejected(self) -> None:
        for overrides, code in (
            ({"capability_tier": "tier_s2"}, "insufficient_auditor_capability_tier"),
            ({"capability_tier": "tier_e1"}, "insufficient_auditor_capability_tier"),
            ({"plan_sha256": "e" * 64}, "stale_plan_digest"),
            ({"origin_family": "unknown"}, "invalid_origin_family"),
            ({"verdict": "MAYBE"}, "invalid_verdict"),
        ):
            with self.assertRaises(PlanCrossReviewPolicyError) as caught:
                self._normalize(_r1(**overrides))
            self.assertEqual(caught.exception.code, code)

    def test_duplicate_finding_id_across_submissions_rejected(self) -> None:
        existing = [self._normalize(_r1("REVIEW-1", "family-a", findings=[_finding("F1")]))]
        with self.assertRaises(PlanCrossReviewPolicyError) as caught:
            self._normalize(_r1("REVIEW-2", "family-b", findings=[_finding("F1")]), existing)
        self.assertEqual(caught.exception.code, "duplicate_finding_id")


class R2SubmissionTests(unittest.TestCase):
    def _normalize(self, submission: dict, existing: list[dict] | None = None,
                   owners: dict[str, str] | None = None,
                   known: set[str] | None = None,
                   tainted: set[str] | None = None) -> dict:
        return normalize_r2_submission(
            submission,
            expected_plan_sha256=PLAN_SHA,
            expected_r1_bundle_sha256=BUNDLE_SHA,
            known_finding_ids=known if known is not None else {"F1", "F2"},
            r1_seat_owners=owners if owners is not None else {
                "REVIEW-1": "family-a", "REVIEW-2": "family-b",
            },
            tainted_families=tainted or {"author-family"},
            existing_r2=existing or [],
            allowed_seats=("REVIEW-1", "REVIEW-2"),
        )

    def test_valid_r2_submission_cross_examinations_and_new_findings(self) -> None:
        submitted = _r2(
            "REVIEW-2", "family-b", "PASS",
            cross_examinations=[
                {"finding_ref": "F1", "stance": "challenge", "rationale": "not reproducible"},
                {"finding_ref": "F2", "stance": "supplement", "rationale": "extra evidence"},
            ],
            new_findings=[_finding("F3", "Minor")],
        )
        normalized = self._normalize(submitted)
        self.assertEqual(normalized["cross_examinations"][0]["stance"], "challenge")
        self.assertEqual(normalized["new_findings"][0]["finding_id"], "F3")

    def test_stale_digests_and_unknown_ref_rejected(self) -> None:
        cases = [
            (_r2(plan_sha256="e" * 64), "stale_plan_digest"),
            (_r2(r1_bundle_sha256="e" * 64), "stale_r1_bundle_digest"),
            (_r2(cross_examinations=[
                {"finding_ref": "MISSING", "stance": "endorse", "rationale": "ok"}]),
             "unknown_finding_ref"),
            (_r2(cross_examinations=[
                {"finding_ref": "F1", "stance": "agree", "rationale": "ok"}]),
             "invalid_stance"),
            (_r2(cross_examinations=[
                {"finding_ref": "F1", "stance": "endorse", "rationale": ""}]),
             "invalid_cross_examination_rationale"),
        ]
        for submission, code in cases:
            with self.assertRaises(PlanCrossReviewPolicyError) as caught:
                self._normalize(submission)
            self.assertEqual(caught.exception.code, code)

    def test_family_continuity_and_replacement_rules(self) -> None:
        with self.assertRaises(PlanCrossReviewPolicyError) as mismatch:
            self._normalize(_r2("REVIEW-1", "family-b"))
        self.assertEqual(mismatch.exception.code, "cross_round_family_collision")
        with self.assertRaises(PlanCrossReviewPolicyError) as collision:
            self._normalize(_r2("REVIEW-1", "family-b", replacement=True))
        self.assertEqual(collision.exception.code, "sibling_family_collision")
        normalized = self._normalize(_r2("REVIEW-1", "family-c", replacement=True))
        self.assertEqual(normalized["origin_family"], "family-c")

    def test_self_cross_examination_forbidden(self) -> None:
        cases = [
            _r2("REVIEW-1", "family-a", cross_examinations=[
                {"finding_ref": "F1", "stance": "endorse", "rationale": "self",
                 "author_seat": "REVIEW-1"}]),
            _r2("REVIEW-1", "family-a", cross_examinations=[
                {"finding_ref": "F2", "stance": "challenge", "rationale": "self",
                 "author_seat": "REVIEW-1"}]),
        ]
        for submission in cases:
            with self.assertRaises(PlanCrossReviewPolicyError) as caught:
                self._normalize(submission)
            self.assertEqual(caught.exception.code, "self_cross_examination_forbidden")
        allowed = self._normalize(_r2("REVIEW-1", "family-a", cross_examinations=[
            {"finding_ref": "F1", "stance": "supplement", "rationale": "my own evidence"}]))
        self.assertEqual(allowed["cross_examinations"][0]["stance"], "supplement")

    def test_duplicate_r2_seat_and_weak_tier_rejected(self) -> None:
        existing = [self._normalize(_r2("REVIEW-1", "family-a"))]
        with self.assertRaises(PlanCrossReviewPolicyError) as duplicate:
            self._normalize(_r2("REVIEW-1", "family-a"), existing=existing)
        self.assertEqual(duplicate.exception.code, "duplicate_seat_submission")
        with self.assertRaises(PlanCrossReviewPolicyError) as weak:
            self._normalize(_r2("REVIEW-2", "family-b", capability_tier="tier_s2"))
        self.assertEqual(weak.exception.code, "insufficient_auditor_capability_tier")


class TriggerR2Tests(unittest.TestCase):
    def test_modes(self) -> None:
        clean = [_r1("REVIEW-1", "family-a"), _r1("REVIEW-2", "family-b")]
        self.assertEqual(should_trigger_r2(clean, "off"), (False, "mode_off"))
        self.assertEqual(should_trigger_r2(clean, "always"), (True, "mode_always"))
        self.assertEqual(
            should_trigger_r2(clean, "on_disagreement"),
            (False, "unanimous_clean_r1"),
        )

    def test_on_disagreement_triggers_for_disagreement_dissent_and_high_severity(self) -> None:
        cases = [
            [_r1("REVIEW-1", "family-a", "PASS"),
             _r1("REVIEW-2", "family-b", "CHANGES_REQUESTED")],
            [_r1("REVIEW-1", "family-a", "HOLD")],
            [_r1("REVIEW-1", "family-a", "PASS", [_finding("F1", "Major")])],
            [_r1("REVIEW-1", "family-a", "PASS", [_finding("F1", "Blocker")])],
        ]
        for submissions in cases:
            self.assertEqual(
                should_trigger_r2(submissions, "on_disagreement"),
                (True, "disagreement_or_high_severity"),
            )

    def test_invalid_mode_raises(self) -> None:
        with self.assertRaises(PlanCrossReviewPolicyError) as caught:
            should_trigger_r2([], "sometimes")
        self.assertEqual(caught.exception.code, "invalid_cross_review_mode")


class ConvergenceTests(unittest.TestCase):
    def test_all_required_pass_is_approved_and_missing_seat_blocks(self) -> None:
        required = ["REVIEW-1", "REVIEW-2", "SUP-1"]
        submissions = [
            _r1("REVIEW-1", "family-a", "PASS"),
            _r1("REVIEW-2", "family-b", "PASS"),
            _r1("SUP-1", "family-c", "PASS"),
        ]
        record = _plan_record(required_seats=required, r1_submissions=submissions)
        result = evaluate_plan_convergence(record)
        self.assertEqual(result["converged_status"], "approved")
        self.assertTrue(result["all_required_seats_voted"])
        self.assertEqual(result["missing_seats"], [])
        self.assertEqual(result["open_blocker_ids"], [])
        self.assertFalse(result["majority_override_blocked"])
        missing_record = _plan_record(required_seats=required, r1_submissions=submissions[:2])
        missing_result = evaluate_plan_convergence(missing_record)
        self.assertEqual(missing_result["converged_status"], "changes_requested")
        self.assertFalse(missing_result["all_required_seats_voted"])
        self.assertEqual(missing_result["missing_seats"], ["SUP-1"])

    def test_majority_pass_never_overrides_unresolved_required_blocker(self) -> None:
        required = ["REVIEW-1", "REVIEW-2", "SUP-1"]
        submissions = [
            _r1("REVIEW-1", "family-a", "CHANGES_REQUESTED", [_finding("F1", "Blocker")]),
            _r1("REVIEW-2", "family-b", "PASS"),
            _r1("SUP-1", "family-c", "PASS"),
        ]
        record = _plan_record(
            state="r2_cross", required_seats=required, r1_submissions=submissions,
            r2_submissions=[
                _r2("REVIEW-2", "family-b", "PASS", cross_examinations=[
                    {"finding_ref": "F1", "stance": "challenge", "rationale": "unsupported"}]),
                _r2("SUP-1", "family-c", "PASS"),
            ],
        )
        result = evaluate_plan_convergence(record)
        self.assertEqual(result["converged_status"], "changes_requested")
        self.assertEqual(result["open_blocker_ids"], ["F1"])
        self.assertTrue(result["majority_override_blocked"])
        self.assertIn("F1", result["disputed_findings"])

    def test_blocker_resolved_by_author_r2_pass_or_owner_resolution(self) -> None:
        required = ["REVIEW-1", "REVIEW-2", "SUP-1"]
        r1 = [
            _r1("REVIEW-1", "family-a", "CHANGES_REQUESTED", [_finding("F1", "Blocker")]),
            _r1("REVIEW-2", "family-b", "PASS"),
            _r1("SUP-1", "family-c", "PASS"),
        ]
        retracted = _plan_record(
            state="r2_cross", required_seats=required, r1_submissions=r1,
            r2_submissions=[_r2("REVIEW-1", "family-a", "PASS",
                                retracted_finding_ids=["F1"])],
        )
        result = evaluate_plan_convergence(retracted)
        self.assertEqual(result["converged_status"], "approved")
        self.assertEqual(result["open_blocker_ids"], [])
        resolved = _plan_record(
            required_seats=required,
            r1_submissions=[
                _r1("REVIEW-1", "family-a", "PASS", [_finding("F1", "Blocker")]),
                _r1("REVIEW-2", "family-b", "PASS"),
                _r1("SUP-1", "family-c", "PASS"),
            ],
            owner_resolution={
                "action": "retracted_with_counter_evidence",
                "finding_id": "F1", "evidence": "verified counter example",
            },
        )
        self.assertEqual(evaluate_plan_convergence(resolved)["converged_status"], "approved")

    def test_owner_resolution_cannot_override_dissenting_required_seat(self) -> None:
        required = ["REVIEW-1", "REVIEW-2", "SUP-1"]
        record = _plan_record(
            required_seats=required,
            r1_submissions=[
                _r1("REVIEW-1", "family-a", "CHANGES_REQUESTED", [_finding("F1", "Blocker")]),
                _r1("REVIEW-2", "family-b", "PASS"),
                _r1("SUP-1", "family-c", "PASS"),
            ],
            owner_resolution={
                "action": "retracted_with_counter_evidence",
                "finding_id": "F1", "evidence": "counter evidence"},
        )
        result = evaluate_plan_convergence(record)
        self.assertEqual(result["converged_status"], "changes_requested")
        self.assertEqual(result["open_blocker_ids"], ["F1"])
        self.assertTrue(result["majority_override_blocked"])

    def test_owner_resolution_validation_rejects_wildcard_and_missing_evidence(self) -> None:
        invalid = [
            {"action": "retracted_with_counter_evidence", "evidence": "x"},
            {"action": "retracted_with_counter_evidence", "finding_ids": [],
             "evidence": "x"},
            {"action": "retracted_with_counter_evidence", "finding_id": "F1"},
            {"action": "retracted_with_counter_evidence", "finding_id": "F1",
             "evidence": "  "},
            {"action": "other", "finding_id": "F1", "evidence": "x"},
            {"finding_id": "F1", "evidence": "x"},
            "not-a-dict",
        ]
        for raw in invalid:
            with self.assertRaises(PlanCrossReviewPolicyError):
                policy.normalize_owner_resolution(raw)
        valid = policy.normalize_owner_resolution({
            "action": "retracted_with_counter_evidence",
            "finding_ids": ["F1", "F2"], "evidence": "verified counter example",
        })
        self.assertEqual(valid["finding_ids"], ["F1", "F2"])
        self.assertEqual(valid["finding_id"], "F1")
        self.assertEqual(valid["evidence"], "verified counter example")

    def test_owner_resolution_only_targets_exact_finding_id(self) -> None:
        record = _plan_record(
            required_seats=["REVIEW-1", "REVIEW-2"],
            r1_submissions=[
                _r1("REVIEW-1", "family-a", "PASS", [_finding("F1", "Blocker")]),
                _r1("REVIEW-2", "family-b", "PASS"),
            ],
            owner_resolution={
                "action": "retracted_with_counter_evidence",
                "finding_id": "F2", "evidence": "targets another finding",
            },
        )
        result = evaluate_plan_convergence(record)
        self.assertEqual(result["converged_status"], "changes_requested")
        self.assertEqual(result["open_blocker_ids"], ["F1"])
        invalid = copy.deepcopy(record)
        invalid["owner_resolution"] = {
            "action": "retracted_with_counter_evidence", "evidence": "wildcard"}
        with self.assertRaises(PlanCrossReviewPolicyError):
            evaluate_plan_convergence(invalid)

    def test_consensus_and_disputed_findings(self) -> None:
        record = _plan_record(
            state="r2_cross", required_seats=["REVIEW-1", "REVIEW-2"],
            r1_submissions=[
                _r1("REVIEW-1", "family-a", "PASS", [
                    _finding("F1", "Major"), _finding("F2", "Minor")]),
                _r1("REVIEW-2", "family-b", "PASS"),
            ],
            r2_submissions=[
                _r2("REVIEW-2", "family-b", "PASS", cross_examinations=[
                    {"finding_ref": "F1", "stance": "endorse", "rationale": "confirmed"},
                    {"finding_ref": "F2", "stance": "challenge", "rationale": "wrong"},
                ]),
            ],
        )
        result = evaluate_plan_convergence(record)
        self.assertEqual(result["consensus_findings"], ["F1"])
        self.assertEqual(result["disputed_findings"], ["F2"])
        self.assertEqual(result["converged_status"], "approved")

class VisibilityTests(unittest.TestCase):
    def _record(self, state: str = "r1_blind") -> dict:
        return _plan_record(
            state=state,
            required_seats=["REVIEW-1", "REVIEW-2"],
            r1_submissions=[
                _r1("REVIEW-1", "family-a", "PASS", [_finding("F1", "Minor")],
                    pool="secret-pool-a", model="secret-model-a"),
                _r1("REVIEW-2", "family-b", "CHANGES_REQUESTED",
                    [_finding("F2", "Blocker", claim="secret sibling claim")],
                    pool="secret-pool-b", model="secret-model-b"),
            ],
            r2_submissions=[
                _r2("REVIEW-1", "family-a", "PASS", cross_examinations=[
                    {"finding_ref": "F2", "stance": "challenge", "rationale": "checked"}]),
            ],
            approval_receipt_digest="e" * 64,
        )

    def test_blind_reviewer_sees_only_own_submission(self) -> None:
        record = self._record("r1_blind")
        own = round_visibility(record, actor_role="reviewer",
                               actor_seat="REVIEW-1", actor_family="family-a")
        self.assertTrue(own["blind_isolated"])
        self.assertEqual(len(own["r1_submissions"]), 1)
        self.assertEqual(own["r1_submissions"][0]["seat"], "REVIEW-1")
        serialized = json.dumps(own, ensure_ascii=False)
        self.assertNotIn("secret sibling claim", serialized)
        self.assertNotIn("secret-pool-b", serialized)
        self.assertNotIn("CHANGES_REQUESTED", serialized)
        wrong_family = round_visibility(
            record, actor_role="reviewer", actor_seat="REVIEW-1", actor_family="family-z")
        self.assertEqual(wrong_family["r1_submissions"], [])
        missing = round_visibility(record, actor_role="supervisor", actor_seat="REVIEW-1")
        self.assertEqual(missing["r1_submissions"], [])
        other = round_visibility(record, actor_role="supervisor",
                                 actor_seat="SUP-1", actor_family="family-c")
        self.assertEqual(other["r1_submissions"], [])

    def test_blind_viewer_gets_strict_redacted_summary(self) -> None:
        record = self._record("r1_blind")
        view = round_visibility(record, actor_role="viewer")
        self.assertEqual(set(view), {
            "plan_id", "state", "r1_count", "required_seat_count", "blind_isolated"})
        self.assertTrue(view["blind_isolated"])
        self.assertEqual(view["r1_count"], 2)
        self.assertEqual(view["required_seat_count"], 2)
        text = json.dumps(view, ensure_ascii=False)
        for forbidden in ("secret-pool", "secret-model", "origin_family", "family-a",
                          "secret sibling claim", "F2", "CHANGES_REQUESTED"):
            self.assertNotIn(forbidden, text)

    def test_sealed_viewer_gets_only_whitelisted_summary(self) -> None:
        record = self._record("approved")
        view = round_visibility(record, actor_role="viewer")
        self.assertEqual(set(view), {
            "plan_id", "plan_sha256", "state", "cross_review_mode", "converged_status",
            "open_blocker_count", "r1_count", "r2_count", "blind_isolated",
            "approval_receipt_digest",
        })
        self.assertFalse(view["blind_isolated"])
        self.assertEqual(view["plan_sha256"], PLAN_SHA)
        self.assertEqual(view["r1_count"], 2)
        self.assertEqual(view["r2_count"], 1)
        self.assertEqual(view["open_blocker_count"], 1)
        self.assertEqual(view["approval_receipt_digest"], "e" * 64)
        text = json.dumps(view, ensure_ascii=False)
        for forbidden in ("secret-pool", "secret-model", "origin_family", "family-a",
                          "secret sibling claim", "missing required guard", "evidence"):
            self.assertNotIn(forbidden, text)

    def test_sealed_privileged_roles_get_full_copy(self) -> None:
        record = self._record("changes_requested")
        for role in ("operator", "owner", "reviewer", "supervisor"):
            view = round_visibility(record, actor_role=role)
            self.assertFalse(view["blind_isolated"])
            self.assertEqual(view["plan_id"], "plan-1")
            self.assertEqual(view["r1_submissions"][1]["origin_family"], "family-b")
            view["r1_submissions"].clear()
        self.assertEqual(len(record["r1_submissions"]), 2)

    def test_blind_operator_and_owner_get_redacted_progress_only(self) -> None:
        record = self._record("r1_blind")
        record["required_seats"] = ["REVIEW-1", "REVIEW-2", "SUP-1"]
        record["tainted_families"] = ["author-family"]
        for state in ("draft", "frozen", "r1_blind"):
            record["state"] = state
            for role in ("operator", "owner"):
                view = round_visibility(record, actor_role=role)
                self.assertEqual(set(view), {
                    "plan_id", "state", "cross_review_mode", "required_seats",
                    "tainted_families", "semantic_anchor", "r1_sealed",
                    "r1_submitted_count", "r1_pending_seats", "r1_reviews",
                    "r2_reviews", "blind_r1_redacted",
                })
                self.assertFalse(view["r1_sealed"])
                self.assertTrue(view["blind_r1_redacted"])
                self.assertEqual(view["r1_reviews"], [])
                self.assertEqual(view["r2_reviews"], [])
                self.assertEqual(view["r1_submitted_count"], 2)
                self.assertEqual(view["r1_pending_seats"], ["SUP-1"])
                text = json.dumps(view, ensure_ascii=False)
                for forbidden in ("secret-pool", "secret-model", "family-a",
                                  "secret sibling claim", "CHANGES_REQUESTED",
                                  "r1_submissions"):
                    self.assertNotIn(forbidden, text)

    def test_unknown_actor_role_rejected(self) -> None:
        with self.assertRaises(PlanCrossReviewPolicyError) as caught:
            round_visibility(self._record("r1_blind"), actor_role="guest")
        self.assertEqual(caught.exception.code, "invalid_actor_role")


class SeatSelectionTests(unittest.TestCase):
    def _assignments(self) -> list[dict]:
        return [
            {"seat": "REVIEW-1", "origin_family": "family-a", "actor_id": "a1",
             "capability_tier": "tier_s1"},
            {"seat": "REVIEW-2", "origin_family": "family-b", "actor_id": "a2",
             "capability_tier": "tier_s1"},
            {"seat": "SUP-1", "origin_family": "family-c", "actor_id": "a3",
             "capability_tier": "tier_s1"},
        ]

    def test_keeps_r1_seats_and_replaces_unavailable_with_disjoint_high_tier(self) -> None:
        candidates = [
            {"actor_id": "bad-tainted", "origin_family": "author-family",
             "capability_tier": "tier_s1"},
            {"actor_id": "bad-collision", "origin_family": "family-a",
             "capability_tier": "tier_s1"},
            {"actor_id": "bad-weak", "origin_family": "family-d",
             "capability_tier": "tier_s2"},
            {"actor_id": "good", "origin_family": "family-e",
             "capability_tier": "tier_s1"},
        ]
        result = select_cross_review_seats(
            self._assignments(), candidates,
            tainted_families={"author-family"},
            unavailable_seats={"REVIEW-2"},
        )
        self.assertEqual(result["kept_seats"], ["REVIEW-1", "SUP-1"])
        self.assertEqual(result["replaced_seats"], ["REVIEW-2"])
        seats = {item["seat"]: item for item in result["seats"]}
        self.assertEqual(seats["REVIEW-1"]["origin_family"], "family-a")
        self.assertEqual(seats["REVIEW-2"]["origin_family"], "family-e")
        self.assertTrue(seats["REVIEW-2"]["replacement"])
        self.assertEqual(seats["REVIEW-2"]["capability_tier"], "tier_s1")

    def test_fails_closed_when_no_disjoint_candidate_meets_floor(self) -> None:
        candidates = [
            {"origin_family": "author-family", "capability_tier": "tier_s1"},
            {"origin_family": "family-a", "capability_tier": "tier_s1"},
            {"origin_family": "family-d", "capability_tier": "tier_s2"},
        ]
        with self.assertRaises(PlanCrossReviewPolicyError) as caught:
            select_cross_review_seats(
                self._assignments(), candidates,
                tainted_families={"author-family"},
                unavailable_seats={"SUP-1"},
            )
        self.assertEqual(caught.exception.code, "cross_review_seat_replacement_unavailable")

    def test_formal_min_tier_floor_is_tier_s1(self) -> None:
        self.assertEqual(policy._AUDITOR_TIERS, ("tier_s1",))
        for seat in ("SUP-1", "REVIEW-1", "REVIEW-2", "OTHER"):
            self.assertEqual(policy._default_min_tier(seat), "tier_s1")

    def test_min_tiers_and_sup_floor_enforced(self) -> None:
        """v2 tier_s2 and v1 tier_s are rejected for formal replacement; tier_s1 wins."""
        assignments = self._assignments()
        candidates = [
            {"origin_family": "family-e", "capability_tier": "tier_s",
             "tier_taxonomy_version": 1},
            {"origin_family": "family-d", "capability_tier": "tier_s2",
             "tier_taxonomy_version": 2},
            {"origin_family": "family-f", "capability_tier": "tier_s1",
             "tier_taxonomy_version": 2},
        ]
        result = select_cross_review_seats(
            assignments, candidates,
            tainted_families=set(), unavailable_seats={"REVIEW-2"})
        self.assertEqual(result["seats"][1]["origin_family"], "family-f")
        self.assertEqual(result["seats"][1]["capability_tier"], "tier_s1")
        for weak in candidates[:2]:
            with self.subTest(weak=weak):
                for seat in ("REVIEW-2", "SUP-1"):
                    with self.assertRaises(PlanCrossReviewPolicyError) as caught:
                        select_cross_review_seats(
                            assignments, [weak],
                            tainted_families=set(), unavailable_seats={seat})
                    self.assertEqual(
                        caught.exception.code,
                        "cross_review_seat_replacement_unavailable")
                with self.assertRaises(PlanCrossReviewPolicyError) as override:
                    select_cross_review_seats(
                        assignments, [weak], tainted_families=set(),
                        unavailable_seats={"REVIEW-2"},
                        min_tiers={"REVIEW-2": "tier_s2"})
                self.assertEqual(override.exception.code, "invalid_min_tier")
        custom = select_cross_review_seats(
            assignments, candidates, tainted_families=set(),
            unavailable_seats={"REVIEW-2"}, min_tiers={"REVIEW-2": "tier_s1"})
        self.assertEqual(custom["seats"][1]["origin_family"], "family-f")

    def test_replacement_avoids_future_kept_sibling_family(self) -> None:
        candidates = [{"origin_family": "family-b", "capability_tier": "tier_s1"}]
        with self.assertRaises(PlanCrossReviewPolicyError) as caught:
            select_cross_review_seats(
                self._assignments(), candidates,
                tainted_families=set(), unavailable_seats={"REVIEW-1"})
        self.assertEqual(caught.exception.code, "cross_review_seat_replacement_unavailable")

    def test_tainted_or_colliding_kept_seat_rejected(self) -> None:
        with self.assertRaises(PlanCrossReviewPolicyError) as tainted:
            select_cross_review_seats(
                self._assignments(), [], tainted_families={"family-a"})
        self.assertEqual(tainted.exception.code, "tainted_author_origin")
        colliding = [
            {"seat": "REVIEW-1", "origin_family": "family-a"},
            {"seat": "REVIEW-2", "origin_family": "family-a"},
        ]
        with self.assertRaises(PlanCrossReviewPolicyError) as collision:
            select_cross_review_seats(colliding, [], tainted_families=set())
        self.assertEqual(collision.exception.code, "sibling_family_collision")


class LedgerStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.ledger_path = self.base / "state" / "plan-review-ledger.json"

    def test_empty_ledger_shape(self) -> None:
        self.assertEqual(empty_plan_review_ledger(), {
            "schema": PLAN_LEDGER_SCHEMA, "plans": {}, "receipts": {}})
        self.assertEqual(load_plan_review_ledger(self.ledger_path), empty_plan_review_ledger())

    def test_save_load_and_recursive_submission_validation(self) -> None:
        r1 = normalize_r1_submission(
            _r1("REVIEW-1", "family-a", "PASS", [_finding("F1", "Major")]),
            expected_plan_sha256=PLAN_SHA, tainted_families={"author-family"},
            existing_submissions=[], required_seats=["REVIEW-1", "REVIEW-2"])
        plan = _valid_ledger_plan(
            state="r1_blind",
            r1_submissions=[r1],
            r1_bundle_sha256=BUNDLE_SHA,
        )
        ledger = {
            "schema": PLAN_LEDGER_SCHEMA,
            "plans": {"plan-1": plan},
            "receipts": {},
        }
        saved = save_plan_review_ledger(self.ledger_path, ledger)
        loaded = load_plan_review_ledger(self.ledger_path)
        self.assertEqual(loaded, saved)
        self.assertEqual(loaded["plans"]["plan-1"]["state"], "r1_blind")
        self.assertEqual(
            loaded["plans"]["plan-1"]["r1_submissions"][0]["findings"][0]["finding_id"], "F1")

    def test_mutate_is_atomic_and_revalidates(self) -> None:
        def mutator(ledger: dict) -> str:
            ledger["plans"]["plan-1"] = _valid_ledger_plan()
            return "mutated"

        ledger, result = mutate_plan_review_ledger(self.ledger_path, mutator)
        self.assertEqual(result, "mutated")
        self.assertIn("plan-1", ledger["plans"])
        loaded = load_plan_review_ledger(self.ledger_path)
        self.assertEqual(loaded, ledger)

        original = self.ledger_path.read_bytes()

        def bad_mutator(payload: dict) -> None:
            payload["plans"]["plan-1"]["state"] = "bogus"

        with self.assertRaises(PlanCrossReviewCorruptError):
            mutate_plan_review_ledger(self.ledger_path, bad_mutator)
        self.assertEqual(self.ledger_path.read_bytes(), original)

    def test_corrupt_file_fails_closed_and_is_preserved(self) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        self.ledger_path.write_bytes(b"{broken")
        with self.assertRaises(PlanCrossReviewCorruptError) as caught:
            load_plan_review_ledger(self.ledger_path)
        self.assertEqual(caught.exception.code, "plan_review_ledger_corrupt")
        self.assertEqual(self.ledger_path.read_bytes(), b"{broken")
        with self.assertRaises(PlanCrossReviewCorruptError):
            mutate_plan_review_ledger(self.ledger_path, lambda payload: payload.clear())
        self.assertEqual(self.ledger_path.read_bytes(), b"{broken")

    def test_invalid_schema_state_anchor_and_nested_fields_rejected(self) -> None:
        good = {
            "schema": PLAN_LEDGER_SCHEMA,
            "plans": {"plan-1": _valid_ledger_plan()},
            "receipts": {},
        }
        validate_plan_review_ledger(good)
        corrupted = [
            {"schema": "wrong/1", "plans": {}, "receipts": {}},
            {"schema": PLAN_LEDGER_SCHEMA, "plans": [], "receipts": {}},
            {"schema": PLAN_LEDGER_SCHEMA, "plans": {}, "receipts": []},
            {"schema": PLAN_LEDGER_SCHEMA, "plans": {
                "plan-1": _valid_ledger_plan(state="bogus")}, "receipts": {}},
            {"schema": PLAN_LEDGER_SCHEMA, "plans": {
                "plan-1": _valid_ledger_plan(anchor=_anchor(plan_sha256="bad"))},
             "receipts": {}},
            {"schema": PLAN_LEDGER_SCHEMA, "plans": {
                "plan-1": _valid_ledger_plan(tainted_families="not-a-list")},
             "receipts": {}},
            {"schema": PLAN_LEDGER_SCHEMA, "plans": {
                "plan-1": _valid_ledger_plan(cross_review_mode="sometimes")},
             "receipts": {}},
            {"schema": PLAN_LEDGER_SCHEMA, "plans": {
                "plan-1": _valid_ledger_plan(r1_submissions=[{"seat": "REVIEW-1"}])},
             "receipts": {}},
            {"schema": PLAN_LEDGER_SCHEMA, "plans": {
                "plan-1": _valid_ledger_plan(owner_resolutions=[
                    {"action": "retracted_with_counter_evidence", "finding_id": "F1"}])},
             "receipts": {}},
            {"schema": PLAN_LEDGER_SCHEMA, "plans": {
                "plan-1": _valid_ledger_plan(state="r2_cross", r2_seat_roster=None)},
             "receipts": {}},
        ]
        for payload in corrupted:
            with self.assertRaises(PlanCrossReviewCorruptError):
                validate_plan_review_ledger(payload)

    def test_lock_failure_fails_closed_without_write(self) -> None:
        with mock.patch.object(
            store, "locked_file",
            side_effect=PlanCrossReviewLockError("plan_review_ledger_lock_failed"),
        ):
            with self.assertRaises(PlanCrossReviewLockError) as caught:
                save_plan_review_ledger(
                    self.ledger_path,
                    {"schema": PLAN_LEDGER_SCHEMA, "plans": {}, "receipts": {}})
        self.assertEqual(caught.exception.code, "plan_review_ledger_lock_failed")
        self.assertFalse(self.ledger_path.exists())


class ReceiptStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.receipt_path = self.base / "receipts" / "plan-approval-receipt.json"

    def test_write_and_load_verified_receipt(self) -> None:
        receipt = _valid_receipt()
        written = write_plan_approval_receipt(self.receipt_path, receipt)
        self.assertEqual(written["receipt_digest"], receipt["receipt_digest"])
        loaded = load_plan_approval_receipt(self.receipt_path)
        self.assertEqual(loaded, receipt)
        write_plan_approval_receipt(self.receipt_path, receipt)

    def test_immutable_conflict_refuses_overwrite(self) -> None:
        first = _valid_receipt()
        write_plan_approval_receipt(self.receipt_path, first)
        original = self.receipt_path.read_bytes()
        second = _valid_receipt(plan_id="plan-2")
        with self.assertRaises(PlanCrossReviewCorruptError) as caught:
            write_plan_approval_receipt(self.receipt_path, second)
        self.assertIn("immutable_receipt_conflict", str(caught.exception))
        self.assertEqual(self.receipt_path.read_bytes(), original)

    def test_tampered_receipt_rejected(self) -> None:
        receipt = _valid_receipt()
        write_plan_approval_receipt(self.receipt_path, receipt)
        tampered = copy.deepcopy(receipt)
        tampered["plan_id"] = "tampered"
        self.receipt_path.write_text(json.dumps(tampered), encoding="utf-8")
        with self.assertRaises(PlanCrossReviewCorruptError) as caught:
            load_plan_approval_receipt(self.receipt_path)
        self.assertEqual(caught.exception.code, "plan_review_ledger_corrupt")

    def test_invalid_receipts_and_corrupt_json_rejected(self) -> None:
        invalid = [
            _valid_receipt(schema="wrong/1"),
            _valid_receipt(status="changes_requested"),
            _valid_receipt(open_blocker_ids=["F1"]),
            {key: value for key, value in _valid_receipt().items() if key != "receipt_digest"},
            dict(_valid_receipt(), receipt_digest="0" * 64),
            _valid_receipt(tainted_families="not-a-list"),
            _valid_receipt(tainted_families=["family-a"]),
            _valid_receipt(r1_seats=[{"seat": "REVIEW-1"}]),
            _valid_receipt(r1_seats=["REVIEW-1"]),
            _valid_receipt(r2_seats=[{"seat": "REV-2", "origin_family": "author-family"}]),
        ]
        for index, receipt in enumerate(invalid):
            path = self.base / f"invalid-{index}.json"
            with self.assertRaises(PlanCrossReviewCorruptError):
                write_plan_approval_receipt(path, receipt)
            self.assertFalse(path.exists())
        self.receipt_path.parent.mkdir(parents=True, exist_ok=True)
        self.receipt_path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(PlanCrossReviewCorruptError):
            load_plan_approval_receipt(self.receipt_path)


class AdditionalEdgeTests(unittest.TestCase):
    def test_r2_new_blocker_is_not_auto_resolved_by_its_own_submission(self) -> None:
        record = _plan_record(
            state="r2_cross", required_seats=["REVIEW-1"],
            r1_submissions=[_r1("REVIEW-1", "family-a", "PASS")],
            r2_submissions=[_r2("REVIEW-1", "family-a", "PASS",
                                new_findings=[_finding("F9", "Blocker")])],
        )
        result = evaluate_plan_convergence(record)
        self.assertEqual(result["open_blocker_ids"], ["F9"])
        self.assertEqual(result["converged_status"], "changes_requested")

    def test_self_cross_examination_detected_from_finding_owner_map(self) -> None:
        submission = _r2("REVIEW-1", "family-a", cross_examinations=[
            {"finding_ref": "F2", "stance": "endorse", "rationale": "owner map"}])
        with self.assertRaises(PlanCrossReviewPolicyError) as caught:
            normalize_r2_submission(
                submission,
                expected_plan_sha256=PLAN_SHA,
                expected_r1_bundle_sha256=BUNDLE_SHA,
                known_finding_ids={"F1", "F2"},
                r1_seat_owners={"F2": "REVIEW-1"},
                tainted_families=set(),
                existing_r2=[],
                allowed_seats=("REVIEW-1", "REVIEW-2"),
            )
        self.assertEqual(caught.exception.code, "self_cross_examination_forbidden")


class FormalTierS1EndToEndTests(unittest.TestCase):
    """TS1-R1-001 E2E: formal R1/R2/replacement/approval/gate strictly require tier_s1."""

    SEATS = ("REVIEW-1", "REVIEW-2", "SUP-1")
    FAMILIES = {
        "REVIEW-1": "family-a", "REVIEW-2": "family-b", "SUP-1": "family-c",
    }

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ledger = self.root / "ledger.json"
        self.receipt_path = self.root / "receipt.json"
        self.plan_id = "plan-tier-s1-e2e"
        freeze_plan_candidate(
            self.ledger,
            plan_id=self.plan_id,
            plan_sha256=PLAN_SHA,
            base_commit=BASE_COMMIT,
            goal_digest=GOAL_DIGEST,
            acceptance_criteria=["all required gates pass"],
            required_seats=list(self.SEATS),
            tainted_families=["author-family"],
            cross_review_mode="always",
            now_ts=100,
        )
        start_blind_round1(self.ledger, plan_id=self.plan_id, now_ts=101)

    def _r1(self, seat: str, *, tier: str = "tier_s1",
            version: int = 2) -> dict:
        return {
            "seat": seat,
            "origin_family": self.FAMILIES[seat],
            "actor_id": f"actor-{seat}",
            "capability_tier": tier,
            "tier_taxonomy_version": version,
            "plan_sha256": PLAN_SHA,
            "verdict": "PASS",
            "findings": [],
        }

    def _submit_r1(self, *, sup_tier: str = "tier_s1",
                   sup_version: int = 2) -> None:
        record = load_plan_review_ledger(self.ledger)["plans"][self.plan_id]
        existing = {item["seat"] for item in record["r1_submissions"]}
        for seat in self.SEATS:
            if seat in existing:
                continue
            tier = sup_tier if seat == "SUP-1" else "tier_s1"
            version = sup_version if seat == "SUP-1" else 2
            submit_r1_review(
                self.ledger, plan_id=self.plan_id,
                submission=self._r1(seat, tier=tier, version=version),
                now_ts=102,
            )

    def _r2(self, seat: str, family: str, bundle_sha: str, *,
            replacement: bool = False) -> dict:
        return {
            "seat": seat,
            "origin_family": family,
            "actor_id": f"actor-r2-{seat}",
            "capability_tier": "tier_s1",
            "tier_taxonomy_version": 2,
            "plan_sha256": PLAN_SHA,
            "r1_bundle_sha256": bundle_sha,
            "verdict": "PASS",
            "cross_examinations": [],
            "new_findings": [],
            "replacement": replacement,
        }

    def _gate(self) -> dict:
        return check_plan_approval_gate(
            receipt_path=self.receipt_path,
            ledger_path=self.ledger,
            require_ledger=True,
            expected_plan_sha256=PLAN_SHA,
            expected_base_commit=BASE_COMMIT,
            expected_tainted_families={"author-family"},
        )

    def _finish_full_s1(self) -> dict:
        self._submit_r1()
        sealed = seal_r1_and_start_r2(
            self.ledger, plan_id=self.plan_id,
            failed_seats=["REVIEW-1"],
            replacement_candidates=[{
                "origin_family": "family-d", "capability_tier": "tier_s1",
                "tier_taxonomy_version": 2}],
            now_ts=103,
        )
        bundle = sealed["r1_bundle_sha256"]
        families = dict(self.FAMILIES, **{"REVIEW-1": "family-d"})
        for seat in self.SEATS:
            submit_r2_cross_review(
                self.ledger, plan_id=self.plan_id,
                submission=self._r2(
                    seat, families[seat], bundle,
                    replacement=seat == "REVIEW-1"),
                now_ts=104,
            )
        return finalize_plan_review(
            self.ledger, plan_id=self.plan_id,
            receipt_path=self.receipt_path, now_ts=105)

    def test_scenario_a_sup1_v2_tier_s2_rejected(self) -> None:
        with self.assertRaises(PlanCrossReviewPolicyError) as caught:
            self._submit_r1(sup_tier="tier_s2", sup_version=2)
        self.assertEqual(
            caught.exception.code, "insufficient_auditor_capability_tier")
        with self.assertRaises(PlanCrossReviewEngineError) as seal_err:
            seal_r1_and_start_r2(self.ledger, plan_id=self.plan_id, now_ts=103)
        self.assertEqual(seal_err.exception.code, "r1_seats_incomplete")
        gate = check_plan_approval_gate(
            ledger_path=self.ledger, plan_id=self.plan_id)
        self.assertFalse(gate["ok"])

    def test_scenario_b_review1_r2_replacement_v2_tier_s2_rejected(self) -> None:
        self._submit_r1()
        weak = {
            "origin_family": "family-d", "capability_tier": "tier_s2",
            "tier_taxonomy_version": 2,
        }
        with self.assertRaises(PlanCrossReviewPolicyError) as weak_err:
            seal_r1_and_start_r2(
                self.ledger, plan_id=self.plan_id,
                failed_seats=["REVIEW-1"], replacement_candidates=[weak],
                now_ts=103)
        self.assertEqual(
            weak_err.exception.code, "cross_review_seat_replacement_unavailable")
        with self.assertRaises(PlanCrossReviewPolicyError) as override_err:
            seal_r1_and_start_r2(
                self.ledger, plan_id=self.plan_id,
                failed_seats=["REVIEW-1"], replacement_candidates=[weak],
                role_min_tiers={"REVIEW-1": "tier_s2"}, now_ts=103)
        self.assertEqual(override_err.exception.code, "invalid_min_tier")
        seal_r1_and_start_r2(
            self.ledger, plan_id=self.plan_id,
            failed_seats=["REVIEW-1"],
            replacement_candidates=[{
                "origin_family": "family-d", "capability_tier": "tier_s1",
                "tier_taxonomy_version": 2}],
            now_ts=104)
        with self.assertRaises(PlanCrossReviewPolicyError) as reg_err:
            register_r2_replacement_seat(
                self.ledger, self.plan_id, failed_seat="REVIEW-2",
                candidates=[weak], role_min_tiers={"REVIEW-2": "tier_s2"},
                now_ts=105)
        self.assertEqual(reg_err.exception.code, "invalid_min_tier")
        self.assertFalse(check_plan_approval_gate(
            ledger_path=self.ledger, plan_id=self.plan_id)["ok"])

    def test_scenario_c_sup1_and_review1_replacement_v2_tier_s2_rejected(self) -> None:
        with self.assertRaises(PlanCrossReviewPolicyError) as sup_err:
            self._submit_r1(sup_tier="tier_s2", sup_version=2)
        self.assertEqual(
            sup_err.exception.code, "insufficient_auditor_capability_tier")
        self._submit_r1()
        with self.assertRaises(PlanCrossReviewPolicyError) as rep_err:
            seal_r1_and_start_r2(
                self.ledger, plan_id=self.plan_id,
                failed_seats=["REVIEW-1"],
                replacement_candidates=[{
                    "origin_family": "family-d", "capability_tier": "tier_s2",
                    "tier_taxonomy_version": 2}],
                now_ts=103)
        self.assertEqual(
            rep_err.exception.code, "cross_review_seat_replacement_unavailable")
        self.assertFalse(check_plan_approval_gate(
            ledger_path=self.ledger, plan_id=self.plan_id)["ok"])

    def test_scenario_d_full_tier_s1_approved_and_gate_ok(self) -> None:
        approved = self._finish_full_s1()
        self.assertEqual(approved["state"], "approved")
        gate = self._gate()
        self.assertTrue(gate["ok"], gate)
        self.assertEqual(
            gate["receipt_digest"], approved["receipt"]["receipt_digest"])

    def test_tampered_non_s1_ledger_and_receipt_rejected(self) -> None:
        self._finish_full_s1()
        self.assertTrue(self._gate()["ok"])
        receipt = json.loads(self.receipt_path.read_text(encoding="utf-8"))
        receipt["r1_seats"][0]["capability_tier"] = "tier_s2"
        receipt["r1_seats"][0]["tier_taxonomy_version"] = 2
        receipt.pop("receipt_digest")
        receipt["receipt_digest"] = canonical_digest(receipt)
        bad_path = self.root / "bad-receipt.json"
        bad_path.write_text(json.dumps(receipt), encoding="utf-8")
        bad = check_plan_approval_gate(
            receipt_path=bad_path, ledger_path=self.ledger, require_ledger=True)
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["reason"], "formal_seat_tier_not_s1")
        def _tamper_roster(ledger: dict) -> None:
            roster = ledger["plans"][self.plan_id]["r2_seat_roster"]
            roster["SUP-1"]["capability_tier"] = "tier_s2"
        mutate_plan_review_ledger(self.ledger, _tamper_roster)
        blocked = self._gate()
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["reason"], "r2_seat_roster_invalid_tier")


class HistoricalUnversionedTierS1GateTests(unittest.TestCase):
    """TS1-R2-001: frozen unversioned R1/R2 submissions keep exact hash binding."""

    SEATS = ("REVIEW-1", "REVIEW-2", "SUP-1")
    FAMILIES = {"REVIEW-1": "family-a", "REVIEW-2": "family-b", "SUP-1": "family-c"}

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ledger_path = self.root / "plan-review-ledger.json"
        self.receipt_path = self.root / "plan-approval-receipt.json"
        self.plan_id = "plan-historical-unversioned"
        self.r1 = [
            {
                "seat": seat,
                "origin_family": self.FAMILIES[seat],
                "actor_id": f"actor-{seat}",
                "capability_tier": "tier_s1",
                "plan_sha256": PLAN_SHA,
                "verdict": "PASS",
                "findings": [],
                "submitted_at": 102,
            }
            for seat in self.SEATS
        ]
        self.bundle_sha = canonical_digest(
            sorted(self.r1, key=lambda item: item["seat"]))
        self.r2 = [
            {
                "seat": seat,
                "origin_family": self.FAMILIES[seat],
                "actor_id": f"actor-r2-{seat}",
                "capability_tier": "tier_s1",
                "plan_sha256": PLAN_SHA,
                "r1_bundle_sha256": self.bundle_sha,
                "verdict": "PASS",
                "cross_examinations": [],
                "new_findings": [],
                "submitted_at": 104,
            }
            for seat in self.SEATS
        ]
        anchor = _anchor(self.plan_id)
        receipt = _valid_receipt(
            plan_id=self.plan_id,
            required_seats=list(self.SEATS),
            r1_bundle_sha256=self.bundle_sha,
            anchor_digest=canonical_digest(anchor),
            r1_seats=[{"seat": s, "origin_family": self.FAMILIES[s]}
                      for s in self.SEATS],
            r2_seats=[{"seat": s, "origin_family": self.FAMILIES[s]}
                      for s in self.SEATS],
            cross_review_mode="always",
        )
        plan = _valid_ledger_plan(
            self.plan_id,
            state="approved",
            anchor=anchor,
            tainted_families=["author-family"],
            required_seats=list(self.SEATS),
            cross_review_mode="always",
            r1_bundle_sha256=self.bundle_sha,
            approval_receipt_digest=receipt["receipt_digest"],
            r1_submissions=copy.deepcopy(self.r1),
            r2_submissions=copy.deepcopy(self.r2),
        )
        ledger = {
            "schema": PLAN_LEDGER_SCHEMA,
            "plans": {self.plan_id: plan},
            "receipts": {self.plan_id: copy.deepcopy(receipt)},
        }
        save_plan_review_ledger(self.ledger_path, ledger)
        write_plan_approval_receipt(self.receipt_path, receipt)

    def _gate(self) -> dict:
        return check_plan_approval_gate(
            receipt_path=self.receipt_path,
            ledger_path=self.ledger_path,
            require_ledger=True,
            expected_plan_sha256=PLAN_SHA,
            expected_base_commit=BASE_COMMIT,
            expected_tainted_families={"author-family"},
        )

    def test_historical_unversioned_approved_plan_passes_gate(self) -> None:
        loaded = load_plan_review_ledger(self.ledger_path)
        plan = loaded["plans"][self.plan_id]
        self.assertNotIn("tier_taxonomy_version", plan["r1_submissions"][0])
        self.assertNotIn("tier_taxonomy_version", plan["r2_submissions"][0])
        self.assertEqual(
            canonical_digest(sorted(plan["r1_submissions"],
                                    key=lambda item: item["seat"])),
            self.bundle_sha)
        gate = self._gate()
        self.assertTrue(gate["ok"], gate)

    def test_tampered_historical_r1_field_still_rejected(self) -> None:
        for field, value in (("actor_id", "tampered-actor"),
                             ("findings", [_finding("F-TAMPER", "Minor")])):
            with self.subTest(field=field):
                def _tamper(ledger: dict) -> None:
                    ledger["plans"][self.plan_id]["r1_submissions"][0][field] = value
                mutate_plan_review_ledger(self.ledger_path, _tamper)
                blocked = self._gate()
                self.assertFalse(blocked["ok"])
                self.assertEqual(blocked["reason"], "r1_bundle_digest_mismatch")

    def test_stamp_version_controls_normalization_injection(self) -> None:
        kwargs = {
            "expected_plan_sha256": PLAN_SHA,
            "tainted_families": set(),
            "existing_submissions": [],
            "required_seats": list(self.SEATS),
        }
        unversioned = self.r1[0]
        stamped = normalize_r1_submission(unversioned, **kwargs)
        self.assertEqual(stamped["tier_taxonomy_version"], 2)
        historical = normalize_r1_submission(
            unversioned, stamp_version=False, **kwargs)
        self.assertNotIn("tier_taxonomy_version", historical)
        self.assertEqual(historical, unversioned)
        r2_kwargs = {
            "expected_plan_sha256": PLAN_SHA,
            "expected_r1_bundle_sha256": self.bundle_sha,
            "known_finding_ids": set(),
            "r1_seat_owners": {},
            "tainted_families": set(),
            "existing_r2": [],
            "allowed_seats": list(self.SEATS),
        }
        r2_stamped = normalize_r2_submission(self.r2[0], **r2_kwargs)
        self.assertEqual(r2_stamped["tier_taxonomy_version"], 2)
        r2_historical = normalize_r2_submission(
            self.r2[0], stamp_version=False, **r2_kwargs)
        self.assertNotIn("tier_taxonomy_version", r2_historical)


if __name__ == "__main__":
    unittest.main()