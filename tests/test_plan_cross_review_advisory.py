"""Tests for 0-vote advisory seats in plan cross-review policy, store, engine and CLI."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path

from synodx import cli
from synodx.plan_cross_review_engine import (
    PlanCrossReviewEngineError,
    check_plan_approval_gate,
    finalize_plan_review,
    freeze_plan_candidate,
    get_visible_plan_review,
    seal_r1_and_start_r2,
    start_blind_round1,
    submit_advisory_review,
    submit_r1_review,
    submit_r2_cross_review,
    supersede_plan_review,
)
from synodx.plan_cross_review_policy import (
    PlanCrossReviewPolicyError,
    evaluate_plan_convergence,
    is_r1_actually_sealed,
    normalize_advisory_submission,
    normalize_r1_submission,
    normalize_r2_submission,
    round_visibility,
    select_cross_review_seats,
    should_trigger_r2,
)
from synodx.store_locked_json import canonical_digest
from synodx.store_plan_cross_review import (
    PLAN_LEDGER_SCHEMA,
    PlanCrossReviewCorruptError,
    load_plan_approval_receipt,
    load_plan_review_ledger,
    save_plan_review_ledger,
    validate_plan_review_ledger,
    write_plan_approval_receipt,
)

PLAN_SHA = "a" * 64
BASE_COMMIT = "b" * 40
BUNDLE_SHA = "c" * 64
GOAL_DIGEST = "d" * 64


def _finding(finding_id: str = "F1", severity: str = "Blocker") -> dict:
    return {
        "finding_id": finding_id,
        "severity": severity,
        "category": "contract",
        "claim": f"claim for {finding_id}",
        "evidence": f"evidence for {finding_id}",
        "suggested_fix": f"fix for {finding_id}",
    }


def _anchor(plan_id: str = "plan-1") -> dict:
    return {
        "schema": "semantic-anchor/1",
        "plan_id": plan_id,
        "plan_sha256": PLAN_SHA,
        "base_commit": BASE_COMMIT,
        "goal_digest": GOAL_DIGEST,
        "acceptance_criteria": ["all required gates pass"],
        "non_goals": ["unrelated refactor"],
    }


def _advisory(seat: str = "ADVISORY-1", family: str = "family-a",
              verdict: str = "CLEAR", findings: list[dict] | None = None,
              **overrides: object) -> dict:
    value = {
        "seat": seat,
        "origin_family": family,
        "actor_id": f"actor-{seat.lower()}",
        "capability_tier": "tier_s1",
        "plan_sha256": PLAN_SHA,
        "verdict": verdict,
        "findings": findings or [],
    }
    value.update(overrides)
    return value


def _r1(seat: str = "REVIEW-1", family: str = "family-a",
        verdict: str = "PASS", findings: list[dict] | None = None,
        **overrides: object) -> dict:
    value = {
        "seat": seat,
        "origin_family": family,
        "actor_id": f"actor-{seat.lower()}",
        "capability_tier": "tier_s1",
        "plan_sha256": PLAN_SHA,
        "verdict": verdict,
        "findings": findings or [],
    }
    value.update(overrides)
    return value


def _r2(seat: str = "REVIEW-1", family: str = "family-a",
        bundle_sha: str = BUNDLE_SHA, verdict: str = "PASS",
        cross_examinations: list[dict] | None = None,
        new_findings: list[dict] | None = None, **overrides: object) -> dict:
    value = {
        "seat": seat,
        "origin_family": family,
        "actor_id": f"actor-{seat.lower()}",
        "capability_tier": "tier_s1",
        "plan_sha256": PLAN_SHA,
        "r1_bundle_sha256": bundle_sha,
        "verdict": verdict,
        "cross_examinations": cross_examinations or [],
        "new_findings": new_findings or [],
    }
    value.update(overrides)
    return value


def _receipt(**overrides: object) -> dict:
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


def _record(state: str = "r1_blind", **overrides: object) -> dict:
    value = {
        "plan_id": "plan-1",
        "plan_sha256": PLAN_SHA,
        "state": state,
        "cross_review_mode": "on_disagreement",
        "required_seats": ["REVIEW-1", "REVIEW-2"],
        "tainted_families": ["author-family"],
        "r1_submissions": [],
        "r2_submissions": [],
    }
    value.update(overrides)
    return value


def _ledger_plan(plan_id: str = "plan-1", **overrides: object) -> dict:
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


def _freeze(ledger: Path, plan_id: str = "plan-1",
            seats: tuple[str, ...] = ("REVIEW-1", "REVIEW-2"),
            tainted: list[str] | None = None, mode: str = "on_disagreement") -> dict:
    return freeze_plan_candidate(
        ledger,
        plan_id=plan_id,
        plan_sha256=PLAN_SHA,
        base_commit=BASE_COMMIT,
        goal_digest=GOAL_DIGEST,
        acceptance_criteria=["c1"],
        required_seats=list(seats),
        tainted_families=tainted if tainted is not None else ["author-family"],
        cross_review_mode=mode,
        now_ts=100,
    )


class FormalQuorumRejectsAdvisoryTests(unittest.TestCase):
    def test_required_seats_reject_advisory_everywhere(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.json"
            with self.assertRaises(PlanCrossReviewPolicyError) as caught:
                _freeze(ledger, seats=("REVIEW-1", "ADVISORY-1"))
            self.assertEqual(
                caught.exception.code, "advisory_seat_forbidden_in_formal_quorum")
            self.assertFalse(ledger.exists())
        payload = {
            "schema": PLAN_LEDGER_SCHEMA,
            "plans": {"plan-1": _ledger_plan(
                required_seats=["REVIEW-1", "ADVISORY-1"])},
            "receipts": {},
        }
        with self.assertRaises(PlanCrossReviewCorruptError) as corrupt:
            validate_plan_review_ledger(payload)
        self.assertIn("advisory_seat_forbidden_in_formal_quorum", str(corrupt.exception))

    def test_r1_r2_and_replacement_reject_advisory(self) -> None:
        with self.assertRaises(PlanCrossReviewPolicyError) as r1_err:
            normalize_r1_submission(
                _r1("ADVISORY-1", "family-a"),
                expected_plan_sha256=PLAN_SHA,
                tainted_families=set(),
                existing_submissions=[],
                required_seats=("REVIEW-1", "ADVISORY-1"),
            )
        self.assertEqual(r1_err.exception.code, "advisory_seat_forbidden_in_formal_quorum")
        for payload in (
            _r1("REVIEW-1", "family-a", advisory_only=True),
            _r1("REVIEW-1", "family-a", voting_weight=0),
            _r2("ADVISORY-1", "family-a"),
            _r2("REVIEW-1", "family-a", advisory_only=True),
        ):
            normalize = (normalize_r1_submission if "findings" in payload
                         else normalize_r2_submission)
            kwargs = {
                "expected_plan_sha256": PLAN_SHA, "tainted_families": set(),
            }
            if normalize is normalize_r1_submission:
                kwargs.update(existing_submissions=[],
                              required_seats=("REVIEW-1", "ADVISORY-1"))
            else:
                kwargs.update(
                    expected_r1_bundle_sha256=BUNDLE_SHA, known_finding_ids=set(),
                    r1_seat_owners={"REVIEW-1": "family-a"}, existing_r2=[],
                    allowed_seats=("REVIEW-1", "ADVISORY-1"))
            with self.assertRaises(PlanCrossReviewPolicyError) as caught:
                normalize(payload, **kwargs)
            self.assertEqual(
                caught.exception.code, "advisory_seat_forbidden_in_formal_quorum")
        assignments = [{"seat": "REVIEW-1", "origin_family": "family-a"}]
        for bad in (
            [{"seat": "ADVISORY-1", "origin_family": "family-b"}],
            [{"role": "ADVISORY-1", "origin_family": "family-b"}],
            [{"origin_family": "family-b", "advisory_only": True}],
        ):
            with self.assertRaises(PlanCrossReviewPolicyError) as caught:
                select_cross_review_seats(
                    assignments, bad, tainted_families=set(),
                    unavailable_seats={"REVIEW-1"})
            self.assertEqual(
                caught.exception.code, "advisory_seat_forbidden_in_formal_quorum")

    def test_receipt_store_and_gate_reject_advisory_in_formal_slots(self) -> None:
        bad_receipts = [
            _receipt(required_seats=["REVIEW-1", "ADVISORY-1"]),
            _receipt(r1_seats=[{"seat": "ADVISORY-1", "origin_family": "family-a"}]),
            _receipt(r1_seats=[{
                "seat": "REVIEW-1", "origin_family": "family-a", "voting_weight": 0}]),
            _receipt(r1_seats=[{
                "seat": "REVIEW-1", "origin_family": "family-a", "advisory_only": True}]),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for index, receipt in enumerate(bad_receipts):
                path = root / f"bad-{index}.json"
                with self.assertRaises(PlanCrossReviewCorruptError) as caught:
                    write_plan_approval_receipt(path, receipt)
                self.assertIn(
                    "advisory_seat_forbidden_in_formal_quorum", str(caught.exception))
                self.assertFalse(path.exists())
            gate_path = root / "gate-bad.json"
            gate_path.write_text(json.dumps(bad_receipts[1]), encoding="utf-8")
            result = check_plan_approval_gate(receipt_path=gate_path)
            self.assertFalse(result["ok"])
            self.assertEqual(
                result["reason"], "advisory_seat_forbidden_in_formal_quorum")
            invalid_adv = _receipt(advisory_seats=[{
                "seat": "ADVISORY-1", "origin_family": "family-a",
                "capability_tier": "tier_s1", "voting_weight": 1,
                "advisory_only": True, "verdict": "CLEAR"}])
            with self.assertRaises(PlanCrossReviewCorruptError):
                write_plan_approval_receipt(root / "bad-adv.json", invalid_adv)
            invalid_tier = _receipt(advisory_seats=[{
                "seat": "ADVISORY-1", "origin_family": "family-a",
                "capability_tier": "tier_s", "voting_weight": 0,
                "advisory_only": True, "verdict": "CLEAR"}])
            with self.assertRaises(PlanCrossReviewCorruptError):
                write_plan_approval_receipt(root / "bad-tier.json", invalid_tier)


class AdvisorySubmissionTests(unittest.TestCase):
    def test_normalize_advisory_defaults_and_rejections(self) -> None:
        normalized = normalize_advisory_submission(
            _advisory(family="author-family", disposition="note",
                      host_attestation_ref="att-1", raw_receipt_sha256="e" * 64),
            expected_plan_sha256=PLAN_SHA,
            existing_advisory_submissions=[],
            existing_formal_finding_ids={"F-OTHER"},
            allowed_formal_seats=("REVIEW-1", "REVIEW-2"),
        )
        self.assertEqual(normalized["voting_weight"], 0)
        self.assertIs(normalized["advisory_only"], True)
        self.assertEqual(normalized["verdict"], "CLEAR")
        self.assertEqual(normalized["disposition"], "note")
        self.assertEqual(normalized["host_attestation_ref"], "att-1")
        self.assertEqual(normalized["raw_receipt_sha256"], "e" * 64)
        clear = normalize_advisory_submission(
            _advisory(seat="ADVISORY-2", verdict="CONCERNS",
                      findings=[_finding("F-CONCERN", "Blocker")]),
            expected_plan_sha256=PLAN_SHA,
            existing_advisory_submissions=[normalized],
            allowed_formal_seats=("REVIEW-1", "REVIEW-2"),
        )
        self.assertEqual(clear["verdict"], "CONCERNS")
        cases = [
            (_advisory(seat="REVIEW-1"), "invalid_advisory_seat"),
            (_advisory(seat="ADVISORY-0"), "invalid_advisory_seat"),
            (_advisory(capability_tier="tier_s"), "insufficient_advisory_capability_tier"),
            (_advisory(origin_family="unknown"), "invalid_origin_family"),
            (_advisory(actor_id=""), "invalid_actor_id"),
            (_advisory(plan_sha256="e" * 64), "stale_plan_digest"),
            (_advisory(verdict="PASS"), "invalid_advisory_verdict"),
            (_advisory(voting_weight=1), "invalid_advisory_voting_weight"),
            (_advisory(voting_weight=False), "invalid_advisory_voting_weight"),
            (_advisory(advisory_only=False), "invalid_advisory_only_flag"),
        ]
        for submission, code in cases:
            with self.assertRaises(PlanCrossReviewPolicyError) as caught:
                normalize_advisory_submission(
                    submission,
                    expected_plan_sha256=PLAN_SHA,
                    existing_advisory_submissions=[],
                    allowed_formal_seats=("REVIEW-1", "REVIEW-2"),
                )
            self.assertEqual(caught.exception.code, code)
        with self.assertRaises(PlanCrossReviewPolicyError) as dup:
            normalize_advisory_submission(
                _advisory(), expected_plan_sha256=PLAN_SHA,
                existing_advisory_submissions=[normalized],
                allowed_formal_seats=("REVIEW-1", "REVIEW-2"))
        self.assertEqual(dup.exception.code, "duplicate_advisory_seat_submission")
        with self.assertRaises(PlanCrossReviewPolicyError) as dup_finding:
            normalize_advisory_submission(
                _advisory(findings=[_finding("F-FORMAL")]),
                expected_plan_sha256=PLAN_SHA,
                existing_advisory_submissions=[],
                existing_formal_finding_ids={"F-FORMAL"},
                allowed_formal_seats=("REVIEW-1", "REVIEW-2"))
        self.assertEqual(dup_finding.exception.code, "duplicate_finding_id")

    def _open_plan(self, ledger: Path, plan_id: str,
                   mode: str = "on_disagreement") -> None:
        _freeze(ledger, plan_id=plan_id, mode=mode)
        start_blind_round1(ledger, plan_id=plan_id, now_ts=101)

    def test_advisory_cannot_count_veto_trigger_r2_or_replace_missing_seat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.json"
            _freeze(ledger, mode="on_disagreement")
            submit_advisory_review(
                ledger, plan_id="plan-1",
                submission=_advisory(
                    seat="ADVISORY-1", family="author-family",
                    verdict="CLEAR",
                    disposition="frozen-time advisory"),
                now_ts=100)
            start_blind_round1(ledger, plan_id="plan-1", now_ts=101)
            submit_advisory_review(
                ledger, plan_id="plan-1",
                submission=_advisory(
                    seat="ADVISORY-2", family="author-family",
                    verdict="CONCERNS",
                    findings=[_finding("F-ADV-BLOCKER", "Blocker")]),
                now_ts=102)
            submit_r1_review(
                ledger, plan_id="plan-1",
                submission=_r1("REVIEW-1", "family-a"), now_ts=103)
            stored = load_plan_review_ledger(ledger)["plans"]["plan-1"]
            partial = evaluate_plan_convergence(stored)
            self.assertFalse(partial["all_required_seats_voted"])
            self.assertEqual(partial["missing_seats"], ["REVIEW-2"])
            self.assertEqual(partial["converged_status"], "changes_requested")
            self.assertEqual(partial["open_blocker_ids"], [])
            with self.assertRaises(PlanCrossReviewEngineError) as incomplete:
                seal_r1_and_start_r2(ledger, plan_id="plan-1", now_ts=104)
            self.assertEqual(incomplete.exception.code, "r1_seats_incomplete")
            submit_r1_review(
                ledger, plan_id="plan-1",
                submission=_r1("REVIEW-2", "family-b"), now_ts=105)
            stored = load_plan_review_ledger(ledger)["plans"]["plan-1"]
            self.assertEqual(
                should_trigger_r2(stored["r1_submissions"], "on_disagreement"),
                (False, "unanimous_clean_r1"))
            sealed = seal_r1_and_start_r2(ledger, plan_id="plan-1", now_ts=106)
            self.assertFalse(sealed["r2_triggered"])
            self.assertEqual(sealed["state"], "r1_blind")
            done = finalize_plan_review(
                ledger, plan_id="plan-1",
                receipt_path=Path(tmp) / "receipt.json", now_ts=107)
            self.assertEqual(done["state"], "approved")
            self.assertEqual(done["convergence"]["open_blocker_ids"], [])
            self.assertTrue(done["convergence"]["all_required_seats_voted"])
            receipt = done["receipt"]
            self.assertEqual(
                set(receipt["r1_seats"][0]), {"seat", "origin_family"})
            self.assertEqual(
                [item["seat"] for item in receipt["advisory_seats"]],
                ["ADVISORY-1", "ADVISORY-2"])
            for item in receipt["advisory_seats"]:
                self.assertEqual(set(item), {
                    "seat", "origin_family", "capability_tier",
                    "voting_weight", "advisory_only", "verdict"})
                self.assertEqual(item["voting_weight"], 0)
                self.assertIs(item["advisory_only"], True)
            gate = check_plan_approval_gate(
                receipt_path=Path(tmp) / "receipt.json",
                ledger_path=ledger, require_ledger=True,
                expected_plan_sha256=PLAN_SHA,
                expected_base_commit=BASE_COMMIT,
                expected_tainted_families={"author-family"})
            self.assertTrue(gate["ok"], gate)
            with self.assertRaises(PlanCrossReviewEngineError) as closed:
                submit_advisory_review(
                    ledger, plan_id="plan-1",
                    submission=_advisory(seat="ADVISORY-3"), now_ts=108)
            self.assertEqual(closed.exception.code, "plan_not_open_for_advisory")


class BidirectionalFindingIdConflictTests(unittest.TestCase):
    def test_advisory_then_formal_r1_and_formal_then_advisory_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.json"
            _freeze(ledger)
            start_blind_round1(ledger, plan_id="plan-1", now_ts=101)
            submit_advisory_review(
                ledger, plan_id="plan-1",
                submission=_advisory(findings=[_finding("F-DUP")]), now_ts=102)
            with self.assertRaises(PlanCrossReviewPolicyError) as caught:
                submit_r1_review(
                    ledger, plan_id="plan-1",
                    submission=_r1("REVIEW-1", "family-a",
                                   findings=[_finding("F-DUP")]),
                    now_ts=103)
            self.assertEqual(caught.exception.code, "duplicate_finding_id")
            self.assertNotIsInstance(caught.exception, PlanCrossReviewCorruptError)
            stored = load_plan_review_ledger(ledger)["plans"]["plan-1"]
            self.assertEqual(stored["r1_submissions"], [])
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.json"
            _freeze(ledger)
            start_blind_round1(ledger, plan_id="plan-1", now_ts=101)
            submit_r1_review(
                ledger, plan_id="plan-1",
                submission=_r1("REVIEW-1", "family-a",
                               findings=[_finding("F-DUP")]),
                now_ts=102)
            with self.assertRaises(PlanCrossReviewPolicyError) as caught:
                submit_advisory_review(
                    ledger, plan_id="plan-1",
                    submission=_advisory(findings=[_finding("F-DUP")]),
                    now_ts=103)
            self.assertEqual(caught.exception.code, "duplicate_finding_id")
            stored = load_plan_review_ledger(ledger)["plans"]["plan-1"]
            self.assertNotIn("advisory_submissions", stored)

    def test_advisory_and_formal_r2_conflict_both_directions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger_a = root / "ledger-a.json"
            _freeze(ledger_a, mode="always")
            start_blind_round1(ledger_a, plan_id="plan-1", now_ts=101)
            submit_r1_review(ledger_a, plan_id="plan-1",
                             submission=_r1("REVIEW-1", "family-a"), now_ts=102)
            submit_r1_review(ledger_a, plan_id="plan-1",
                             submission=_r1("REVIEW-2", "family-b"), now_ts=103)
            sealed = seal_r1_and_start_r2(ledger_a, plan_id="plan-1", now_ts=104)
            bundle = sealed["r1_bundle_sha256"]
            submit_advisory_review(
                ledger_a, plan_id="plan-1",
                submission=_advisory(findings=[_finding("F-R2-DUP")]), now_ts=105)
            with self.assertRaises(PlanCrossReviewPolicyError) as caught:
                submit_r2_cross_review(
                    ledger_a, plan_id="plan-1",
                    submission=_r2("REVIEW-1", "family-a", bundle,
                                   new_findings=[_finding("F-R2-DUP")]),
                    now_ts=106)
            self.assertEqual(caught.exception.code, "duplicate_finding_id")
            ledger_b = root / "ledger-b.json"
            _freeze(ledger_b, mode="always")
            start_blind_round1(ledger_b, plan_id="plan-1", now_ts=101)
            submit_r1_review(ledger_b, plan_id="plan-1",
                             submission=_r1("REVIEW-1", "family-a"), now_ts=102)
            submit_r1_review(ledger_b, plan_id="plan-1",
                             submission=_r1("REVIEW-2", "family-b"), now_ts=103)
            bundle_b = seal_r1_and_start_r2(
                ledger_b, plan_id="plan-1", now_ts=104)["r1_bundle_sha256"]
            submit_r2_cross_review(
                ledger_b, plan_id="plan-1",
                submission=_r2("REVIEW-1", "family-a", bundle_b,
                               new_findings=[_finding("F-R2-DUP")]),
                now_ts=105)
            with self.assertRaises(PlanCrossReviewPolicyError) as caught_b:
                submit_advisory_review(
                    ledger_b, plan_id="plan-1",
                    submission=_advisory(findings=[_finding("F-R2-DUP")]),
                    now_ts=106)
            self.assertEqual(caught_b.exception.code, "duplicate_finding_id")
            self.assertNotIsInstance(caught_b.exception, PlanCrossReviewCorruptError)


class AdvisoryVisibilityTests(unittest.TestCase):
    def _visibility_record(self, state: str = "r1_blind",
                           bundle_sha: str | None = None) -> dict:
        record = _record(
            state=state,
            r1_submissions=[
                _r1("REVIEW-1", "family-a", "PASS",
                    [_finding("F-FORMAL-SECRET", "Minor")],
                    pool="secret-pool-a", model="secret-model-a"),
                _r1("REVIEW-2", "family-b", "CHANGES_REQUESTED",
                    [_finding("F-SIBLING-SECRET", "Blocker")]),
            ],
            advisory_submissions=[
                _advisory(
                    seat="ADVISORY-1", family="family-a", verdict="CONCERNS",
                    findings=[_finding("F-ADV-SECRET", "Blocker")],
                    disposition="secret-advisory-note"),
            ],
        )
        if bundle_sha is not None:
            record["r1_bundle_sha256"] = bundle_sha
        return record

    def test_is_r1_actually_sealed_truth_table(self) -> None:
        for state in ("draft", "frozen", "r1_blind"):
            self.assertFalse(is_r1_actually_sealed(
                _record(state=state, r1_bundle_sha256=BUNDLE_SHA)))
        for state in ("r2_cross", "approved", "changes_requested"):
            self.assertTrue(is_r1_actually_sealed(_record(state=state)))
        for state in ("superseded", "gc_archived"):
            self.assertFalse(is_r1_actually_sealed(_record(state=state)))
            self.assertFalse(is_r1_actually_sealed(
                _record(state=state, r1_bundle_sha256="  ")))
            self.assertTrue(is_r1_actually_sealed(
                _record(state=state, r1_bundle_sha256=BUNDLE_SHA)))

    def test_unsealed_superseded_and_gc_archived_stay_isolated(self) -> None:
        for state in ("superseded", "gc_archived"):
            record = self._visibility_record(state=state)
            self.assertFalse(is_r1_actually_sealed(record))
            viewer = round_visibility(record, actor_role="viewer")
            self.assertTrue(viewer["blind_isolated"])
            self.assertEqual(set(viewer), {
                "plan_id", "state", "r1_count", "required_seat_count",
                "blind_isolated", "advisory_count"})
            viewer_text = json.dumps(viewer, ensure_ascii=False)
            for forbidden in ("secret-pool", "F-FORMAL-SECRET",
                              "F-ADV-SECRET", "family-a", "actor-advisory-1",
                              "secret-advisory-note"):
                self.assertNotIn(forbidden, viewer_text)
            for role in ("operator", "owner"):
                progress = round_visibility(record, actor_role=role)
                self.assertTrue(progress["blind_r1_redacted"])
                self.assertFalse(progress["r1_sealed"])
                self.assertEqual(progress["r1_reviews"], [])
                self.assertEqual(progress["advisory_reviews"], [])
                self.assertEqual(progress["advisory_submitted_count"], 1)
                self.assertNotIn("r1_submissions", progress)
                text = json.dumps(progress, ensure_ascii=False)
                for forbidden in ("secret-pool", "F-FORMAL-SECRET",
                                  "F-ADV-SECRET", "secret-advisory-note"):
                    self.assertNotIn(forbidden, text)
            advisor = round_visibility(
                record, actor_role="advisor",
                actor_seat="ADVISORY-1", actor_family="family-a")
            self.assertTrue(advisor["blind_isolated"])
            self.assertEqual(set(advisor), {
                "plan_id", "state", "advisory_submissions", "blind_isolated"})
            self.assertEqual(len(advisor["advisory_submissions"]), 1)
            self.assertNotIn("r1_submissions", advisor)
            advisor_text = json.dumps(advisor, ensure_ascii=False)
            for forbidden in ("F-FORMAL-SECRET", "secret-pool", "family-b"):
                self.assertNotIn(forbidden, advisor_text)
            wrong = round_visibility(
                record, actor_role="advisor",
                actor_seat="ADVISORY-1", actor_family="family-z")
            self.assertEqual(wrong["advisory_submissions"], [])
            reviewer = round_visibility(
                record, actor_role="reviewer",
                actor_seat="REVIEW-1", actor_family="family-a")
            self.assertEqual(len(reviewer["r1_submissions"]), 1)
            self.assertNotIn("advisory_submissions", reviewer)
            self.assertNotIn("F-ADV-SECRET",
                             json.dumps(reviewer, ensure_ascii=False))

    def test_sealed_superseded_releases_isolation_and_viewer_stays_redacted(self) -> None:
        record = self._visibility_record(
            state="superseded", bundle_sha=BUNDLE_SHA)
        self.assertTrue(is_r1_actually_sealed(record))
        viewer = round_visibility(record, actor_role="viewer")
        self.assertFalse(viewer["blind_isolated"])
        self.assertEqual(set(viewer), {
            "plan_id", "plan_sha256", "state", "cross_review_mode",
            "converged_status", "open_blocker_count", "r1_count", "r2_count",
            "blind_isolated", "approval_receipt_digest", "advisory_count",
            "advisory_verdicts"})
        self.assertEqual(viewer["advisory_count"], 1)
        self.assertEqual(viewer["advisory_verdicts"], {"CLEAR": 0, "CONCERNS": 1})
        viewer_text = json.dumps(viewer, ensure_ascii=False)
        for forbidden in ("secret-pool", "F-ADV-SECRET", "F-FORMAL-SECRET",
                          "family-a", "actor-advisory-1", "secret-advisory-note"):
            self.assertNotIn(forbidden, viewer_text)
        for role in ("operator", "owner", "reviewer", "supervisor", "advisor"):
            full = round_visibility(record, actor_role=role)
            self.assertFalse(full["blind_isolated"])
            self.assertEqual(
                full["advisory_submissions"][0]["seat"], "ADVISORY-1")
            full["advisory_submissions"].clear()
            full["r1_submissions"].clear()
        self.assertEqual(len(record["advisory_submissions"]), 1)
        self.assertEqual(len(record["r1_submissions"]), 2)

    def test_no_advisory_record_keeps_exact_historical_projection_keys(self) -> None:
        base = _record(
            state="r1_blind",
            anchor=_anchor(),
            r1_submissions=[_r1("REVIEW-1", "family-a")],
        )
        viewer = round_visibility(base, actor_role="viewer")
        self.assertEqual(set(viewer), {
            "plan_id", "state", "r1_count", "required_seat_count", "blind_isolated"})
        for role in ("operator", "owner"):
            progress = round_visibility(base, actor_role=role)
            self.assertEqual(set(progress), {
                "plan_id", "state", "cross_review_mode", "required_seats",
                "tainted_families", "semantic_anchor", "r1_sealed",
                "r1_submitted_count", "r1_pending_seats", "r1_reviews",
                "r2_reviews", "blind_r1_redacted"})
        base["state"] = "approved"
        sealed_viewer = round_visibility(base, actor_role="viewer")
        self.assertEqual(set(sealed_viewer), {
            "plan_id", "plan_sha256", "state", "cross_review_mode",
            "converged_status", "open_blocker_count", "r1_count", "r2_count",
            "blind_isolated", "approval_receipt_digest"})
        with_empty_advisory = copy.deepcopy(base)
        with_empty_advisory["advisory_submissions"] = []
        for role in ("operator", "owner", "reviewer", "supervisor", "advisor"):
            legacy_proj = round_visibility(base, actor_role=role)
            empty_proj = round_visibility(with_empty_advisory, actor_role=role)
            self.assertNotIn("advisory_submissions", empty_proj)
            self.assertEqual(set(empty_proj.keys()), set(legacy_proj.keys()))


class BackwardCompatibilityAndCliTests(unittest.TestCase):
    def test_historical_ledger_and_receipt_without_advisory_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger_path = root / "ledger.json"
            ledger = {
                "schema": PLAN_LEDGER_SCHEMA,
                "plans": {"plan-1": _ledger_plan()},
                "receipts": {},
            }
            saved = save_plan_review_ledger(ledger_path, ledger)
            loaded = load_plan_review_ledger(ledger_path)
            self.assertEqual(loaded, saved)
            self.assertNotIn("advisory_submissions", loaded["plans"]["plan-1"])
            receipt = _receipt()
            receipt_path = root / "receipt.json"
            write_plan_approval_receipt(receipt_path, receipt)
            loaded_receipt = load_plan_approval_receipt(receipt_path)
            self.assertEqual(loaded_receipt, receipt)
            self.assertNotIn("advisory_seats", loaded_receipt)
            body = {key: copy.deepcopy(value)
                    for key, value in receipt.items() if key != "receipt_digest"}
            self.assertEqual(receipt["receipt_digest"], canonical_digest(body))

    def test_mixed_ledger_new_and_legacy_plans_load_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger_path = root / "ledger.json"
            _freeze(ledger_path, plan_id="plan-old")
            _freeze(ledger_path, plan_id="plan-new")
            start_blind_round1(ledger_path, plan_id="plan-new", now_ts=101)
            submit_advisory_review(
                ledger_path, plan_id="plan-new",
                submission=_advisory(family="author-family"), now_ts=102)
            loaded = load_plan_review_ledger(ledger_path)
            self.assertNotIn(
                "advisory_submissions", loaded["plans"]["plan-old"])
            self.assertEqual(
                len(loaded["plans"]["plan-new"]["advisory_submissions"]), 1)
            validated = validate_plan_review_ledger(loaded)
            self.assertEqual(validated, loaded)

    def _cli_run(self, *argv: str):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.main(["plan-review", *argv])
        text = output.getvalue().strip()
        return code, (json.loads(text) if text else None)

    def test_cli_submit_advisory_end_to_end_closed_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = root / "ledger.json"
            spec = root / "freeze.json"
            spec.write_text(json.dumps({
                "plan_id": "plan-cli",
                "plan_sha256": PLAN_SHA,
                "base_commit": BASE_COMMIT,
                "goal_digest": GOAL_DIGEST,
                "acceptance_criteria": ["c1"],
                "required_seats": ["REV-1", "REV-2"],
                "tainted_families": ["author-family"],
                "cross_review_mode": "on_disagreement",
            }), encoding="utf-8")
            code, frozen = self._cli_run(
                "freeze", "--ledger", str(ledger),
                "--spec", str(spec), "--now-ts", "100")
            self.assertEqual((code, frozen["state"]), (0, "frozen"))
            self.assertEqual(self._cli_run(
                "start-r1", "--ledger", str(ledger),
                "--plan-id", "plan-cli", "--now-ts", "101")[0], 0)
            advisory_spec = root / "advisory.json"
            advisory_spec.write_text(json.dumps({
                "seat": "ADVISORY-1",
                "origin_family": "author-family",
                "actor_id": "actor-advisory-1",
                "capability_tier": "tier_s1",
                "plan_sha256": PLAN_SHA,
                "verdict": "CONCERNS",
                "findings": [_finding("F-ADV-CLI", "Blocker")],
            }), encoding="utf-8")
            code, submitted = self._cli_run(
                "submit-advisory", "--ledger", str(ledger),
                "--plan-id", "plan-cli", "--spec", str(advisory_spec),
                "--now-ts", "102")
            self.assertEqual(code, 0)
            self.assertEqual(submitted["seat"], "ADVISORY-1")
            self.assertEqual(submitted["voting_weight"], 0)
            self.assertIs(submitted["advisory_only"], True)
            self.assertEqual(submitted["submitted_at"], 102)
            for index, (seat, family) in enumerate((
                    ("REV-1", "family-a"), ("REV-2", "family-b"))):
                r1_spec = root / f"r1-{seat}.json"
                r1_spec.write_text(json.dumps(
                    _r1(seat, family)), encoding="utf-8")
                code, _ = self._cli_run(
                    "submit-r1", "--ledger", str(ledger),
                    "--plan-id", "plan-cli", "--spec", str(r1_spec),
                    "--now-ts", str(103 + index))
                self.assertEqual(code, 0)
            code, sealed = self._cli_run(
                "seal-r1", "--ledger", str(ledger),
                "--plan-id", "plan-cli", "--now-ts", "105")
            self.assertEqual(
                (code, sealed["r2_triggered"], sealed["state"]),
                (0, False, "r1_blind"))
            receipt_path = root / "receipt.json"
            code, finalized = self._cli_run(
                "finalize", "--ledger", str(ledger),
                "--plan-id", "plan-cli", "--receipt-output", str(receipt_path),
                "--now-ts", "106")
            self.assertEqual((code, finalized["state"]), (0, "approved"))
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertEqual(
                receipt["advisory_seats"],
                [{"seat": "ADVISORY-1", "origin_family": "author-family",
                  "capability_tier": "tier_s1", "voting_weight": 0,
                  "advisory_only": True, "verdict": "CONCERNS"}])
            code, passed = self._cli_run(
                "check-gate", "--receipt", str(receipt_path),
                "--plan-id", "plan-cli", "--expected-plan-sha256", PLAN_SHA,
                "--expected-base-commit", BASE_COMMIT)
            self.assertEqual((code, passed["ok"]), (0, True))
            code, rejected = self._cli_run(
                "submit-advisory", "--ledger", str(ledger),
                "--plan-id", "plan-cli", "--spec", str(advisory_spec),
                "--now-ts", "107")
            self.assertEqual(code, 1)
            self.assertEqual(rejected["code"], "plan_not_open_for_advisory")

    def test_engine_flow_without_advisory_omits_receipt_key_and_digest_stable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.json"
            _freeze(ledger)
            start_blind_round1(ledger, plan_id="plan-1", now_ts=101)
            submit_r1_review(ledger, plan_id="plan-1",
                             submission=_r1("REVIEW-1", "family-a"), now_ts=102)
            submit_r1_review(ledger, plan_id="plan-1",
                             submission=_r1("REVIEW-2", "family-b"), now_ts=103)
            seal_r1_and_start_r2(ledger, plan_id="plan-1", now_ts=104)
            done = finalize_plan_review(
                ledger, plan_id="plan-1",
                receipt_path=Path(tmp) / "receipt.json", now_ts=105)
            receipt = done["receipt"]
            self.assertNotIn("advisory_seats", receipt)
            body = {key: copy.deepcopy(value)
                    for key, value in receipt.items() if key != "receipt_digest"}
            self.assertEqual(receipt["receipt_digest"], canonical_digest(body))
            self.assertTrue(check_plan_approval_gate(
                receipt_path=Path(tmp) / "receipt.json",
                ledger_path=ledger, require_ledger=True)["ok"])


if __name__ == "__main__":
    unittest.main()
