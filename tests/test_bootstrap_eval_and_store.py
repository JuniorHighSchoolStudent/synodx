"""Tests for bootstrap eval policy and locked lesson/eval/trial store."""

import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path

from synodx.bootstrap_eval_policy import (
    HOLDOUT_EVAL_SCHEMA,
    LEDGER_SCHEMA,
    LESSON_SCHEMA,
    OBSERVATION_SCHEMA,
    TRIAL_SCHEMA,
    BootstrapPolicyError,
    compute_effective_cost,
    compute_observation_event_id,
    evaluate_holdout_promotion,
    evaluate_trial_stop,
    normalize_lesson,
    normalize_observation,
    project_citation_only_entry,
    validate_eval_independence,
    validate_l2_trial_spec,
    validate_lesson_transition,
)
from synodx.store_bootstrap_lessons import (
    BootstrapLedgerCorruptError,
    append_observations,
    bind_lesson_candidate,
    bootstrap_ledger_path,
    check_and_record_holdout_eval,
    get_active_l2_trial,
    get_bootstrap_summary,
    list_lessons,
    mark_evidence_consumed,
    read_bootstrap_ledger,
    reserve_l2_trial_slot,
    settle_l2_trial_slot,
    start_l2_trial,
    stop_or_rollback_l2_trial,
    transition_lesson_state,
    upsert_lesson,
)
from synodx.store_locked_json import canonical_digest


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _observation(record_id="rec-1", **overrides):
    record = {
        "schema": OBSERVATION_SCHEMA,
        "source_kind": "verify",
        "source_record_id": record_id,
        "failed_fingerprint": "fp-1",
        "slice_id": "slice-1",
        "wp_id": "WP-T1",
        "summary": "observed failure",
        "cost_usd": 0.25,
        "tokens": 100,
        "observed_at": 1700000000,
        "citation_only": False,
    }
    record.update(overrides)
    return record


def _lesson(lesson_id="lesson-1", state="draft", **overrides):
    record = {
        "schema": LESSON_SCHEMA,
        "lesson_id": lesson_id,
        "title": "lesson title",
        "level": "L2",
        "state": state,
        "summary": "lesson summary",
        "evidence_event_ids": [_sha("event-1")],
        "citation_only": False,
        "candidate_version": "cand-v1",
        "improver_family": "family-a",
        "improver_receipt_sha256": _sha("receipt-1"),
        "created_at": "2026-12-19T00:00:00Z",
        "updated_at": "2026-12-19T00:00:00Z",
    }
    record.update(overrides)
    return record


def _holdout_spec(**overrides):
    candidate_digest = _sha("candidate-output")
    result_digest = _sha("evaluator-result")
    spec = {
        "lesson_id": "lesson-1",
        "candidate_lesson_id": "lesson-1",
        "improver_family": "Family-A",
        "evaluator_family": "family-b",
        "improver_receipt_sha256": _sha("receipt-1"),
        "improver_output_sha256": candidate_digest,
        "candidate_digest": candidate_digest,
        "evaluator_receipt_sha256": _sha("receipt-eval"),
        "evaluator_output_sha256": result_digest,
        "result_digest": result_digest,
        "holdout_digest": _sha("holdout-1"),
        "holdout_bound_in_evaluator_materials": True,
        "candidate_bound_in_evaluator_materials": True,
        "baseline_version": "base-v1",
        "candidate_version": "cand-v1",
        "candidate_version_from_artifact": "cand-v1",
        "scorer_version": "scorer-v1",
        "runtime_env_version": "env-v1",
        "sample_count": 10,
        "trial_count": 2,
        "baseline_metrics": {"pass_rate": 0.7, "effective_cost_usd": 1.0},
        "candidate_metrics": {"pass_rate": 0.8, "effective_cost_usd": 0.9},
        "quality_regressions": 0,
        "claim_cost_improvement": False,
    }
    spec.update(overrides)
    return spec


def _trial_spec(**overrides):
    spec = {
        "trial_id": "trial-1",
        "candidate_params": {"pool_usage_weights": {"pool-a": 1.5}},
        "budget_cap": 1.0,
        "max_cost_per_sample": 0.4,
        "max_tokens_per_sample": 1000,
        "max_samples": 10,
        "ttl_seconds": 3600,
        "stop_on_regression": True,
        "baseline_snapshot": {"pool_usage_weights": {"pool-a": 1.0}},
    }
    spec.update(overrides)
    return spec


def _assert_code(test_case, expected_code, func, *args, **kwargs):
    with test_case.assertRaises(BootstrapPolicyError) as ctx:
        func(*args, **kwargs)
    test_case.assertEqual(ctx.exception.code, expected_code)


class PolicyStateAndCostTests(unittest.TestCase):
    def test_lesson_transitions_and_citation_only(self):
        valid = [
            ("observation", "draft"), ("observation", "retired"),
            ("observation", "superseded"), ("draft", "verified"),
            ("draft", "retired"), ("draft", "superseded"),
            ("verified", "active"), ("verified", "retired"),
            ("verified", "superseded"), ("active", "retired"),
            ("active", "superseded"),
        ]
        for old, new in valid:
            validate_lesson_transition(old, new)
        invalid = [
            ("observation", "verified"), ("observation", "active"),
            ("draft", "active"), ("draft", "observation"),
            ("verified", "draft"), ("active", "verified"),
            ("retired", "draft"), ("superseded", "draft"),
            ("retired", "superseded"), ("draft", "draft"),
            ("unknown", "draft"), ("draft", "unknown"),
        ]
        for old, new in invalid:
            _assert_code(self, "invalid_lesson_transition",
                         validate_lesson_transition, old, new)
        source = {"citation_only": False, "nested": {"value": 1}}
        projected = project_citation_only_entry(source)
        self.assertIs(projected["citation_only"], True)
        self.assertIs(source["citation_only"], False)
        projected["nested"]["value"] = 2
        self.assertEqual(source["nested"]["value"], 1)
        normalized = normalize_lesson(_lesson())
        self.assertIs(normalized["citation_only"], True)
        self.assertEqual(normalized["level"], "L2")
        observation = normalize_observation(_observation())
        self.assertIs(observation["citation_only"], True)
        self.assertEqual(len(observation["event_id"]), 64)

    def test_event_id_and_independence_and_cost(self):
        event_id = compute_observation_event_id("verify", "rec-1", "fp-1")
        self.assertEqual(len(event_id), 64)
        int(event_id, 16)
        self.assertEqual(event_id, compute_observation_event_id(
            "verify", "rec-1", "fp-1"))
        self.assertNotEqual(event_id, compute_observation_event_id(
            "verify", "rec-2", "fp-1"))
        _assert_code(self, "invalid_source_kind",
                     compute_observation_event_id, "", "rec-1")
        self.assertEqual(
            validate_eval_independence(" Family-A ", "FAMILY-B"),
            ("family-a", "family-b"))
        _assert_code(self, "eval_self_review_forbidden",
                     validate_eval_independence, "family-a", " FAMILY-A ")
        for bad in (None, "", " ", "unknown", "UNKNOWN"):
            _assert_code(self, "invalid_family",
                         validate_eval_independence, bad, "family-b")
            _assert_code(self, "invalid_family",
                         validate_eval_independence, "family-a", bad)
        known = compute_effective_cost(0.1, 0.2, 0.3)
        self.assertEqual(known["effective_cost_usd"], 0.6)
        self.assertEqual(known["cost_source"], "known")
        self.assertEqual(known["components"], {
            "exec_cost": 0.1, "rework_cost": 0.2, "audit_cost": 0.3})
        for args in ((None, 0.2, 0.3), (0.1, None, 0.3), (0.1, 0.2, None),
                     (float("nan"), 0.2, 0.3), (0.1, float("inf"), 0.3)):
            unknown = compute_effective_cost(*args)
            self.assertIsNone(unknown["effective_cost_usd"])
            self.assertEqual(unknown["cost_source"], "unknown")
        _assert_code(self, "invalid_cost", compute_effective_cost, -0.1, 0.1, 0.1)


class HoldoutPromotionTests(unittest.TestCase):
    def test_holdout_promotion_quality_and_cost_rules(self):
        result = evaluate_holdout_promotion(_holdout_spec())
        self.assertEqual(result["schema"], HOLDOUT_EVAL_SCHEMA)
        self.assertIs(result["promoted"], True)
        self.assertEqual(result["improver_family"], "family-a")
        self.assertEqual(result["evaluator_family"], "family-b")
        regressed = evaluate_holdout_promotion(
            _holdout_spec(quality_regressions=1))
        self.assertIs(regressed["promoted"], False)
        lower_rate = evaluate_holdout_promotion(_holdout_spec(
            candidate_metrics={"pass_rate": 0.6, "effective_cost_usd": 0.5}))
        self.assertIs(lower_rate["promoted"], False)
        unknown_claim = evaluate_holdout_promotion(_holdout_spec(
            baseline_metrics={"pass_rate": 0.7, "effective_cost_usd": None},
            candidate_metrics={"pass_rate": 0.8, "effective_cost_usd": 0.5},
            claim_cost_improvement=True))
        self.assertIs(unknown_claim["promoted"], False)
        self.assertEqual(unknown_claim["cost_comparison"], "unknown")
        self.assertEqual(unknown_claim["reason"],
                         "unknown_cost_cannot_claim_improvement")
        unknown_no_claim = evaluate_holdout_promotion(_holdout_spec(
            baseline_metrics={"pass_rate": 0.7, "effective_cost_usd": None},
            candidate_metrics={"pass_rate": 0.8, "effective_cost_usd": None},
            claim_cost_improvement=False))
        self.assertIs(unknown_no_claim["promoted"], True)
        self.assertEqual(unknown_no_claim["cost_comparison"], "unknown")
        cost_regressed = evaluate_holdout_promotion(_holdout_spec(
            candidate_metrics={"pass_rate": 0.8, "effective_cost_usd": 1.5}))
        self.assertIs(cost_regressed["promoted"], False)
        self.assertEqual(cost_regressed["reason"], "effective_cost_regressed")
        zero_base = evaluate_holdout_promotion(_holdout_spec(
            baseline_metrics={"pass_rate": 0.7, "effective_cost_usd": 0.0},
            candidate_metrics={"pass_rate": 0.8, "effective_cost_usd": 0.1}))
        self.assertIs(zero_base["promoted"], False)
        self.assertEqual(zero_base["reason"], "effective_cost_regressed")

    def test_holdout_evidence_chain_rejections(self):
        spec = _holdout_spec()
        mismatches = [
            {"improver_output_sha256": _sha("other-candidate")},
            {"candidate_lesson_id": "lesson-other"},
            {"candidate_version_from_artifact": "cand-v2"},
            {"evaluator_output_sha256": _sha("other-result")},
            {"holdout_bound_in_evaluator_materials": False},
            {"candidate_bound_in_evaluator_materials": False},
            {"sample_count": 0},
            {"trial_count": 0},
            {"quality_regressions": -1},
            {"baseline_metrics": {"pass_rate": 1.2, "effective_cost_usd": 1}},
            {"candidate_metrics": {"pass_rate": 0.8, "effective_cost_usd": -1}},
            {"baseline_version": ""},
            {"improver_family": "same", "evaluator_family": "SAME"},
        ]
        for override in mismatches:
            with self.subTest(override=override):
                with self.assertRaises(BootstrapPolicyError):
                    evaluate_holdout_promotion(_holdout_spec(**override))
        bad_digest = dict(spec)
        bad_digest["holdout_digest"] = "short"
        with self.assertRaises(BootstrapPolicyError):
            evaluate_holdout_promotion(bad_digest)
        missing = dict(spec)
        del missing["result_digest"]
        with self.assertRaises(BootstrapPolicyError):
            evaluate_holdout_promotion(missing)


class L2PolicyTests(unittest.TestCase):
    def test_l2_param_whitelist_and_bounds(self):
        for key in ("permissions", "sandbox", "audit_quorum",
                    "approval_policy", "pool_gates", "core_code", "other"):
            with self.subTest(key=key):
                _assert_code(
                    self, "l2_param_key_forbidden",
                    validate_l2_trial_spec,
                    _trial_spec(candidate_params={key: True}))
        _assert_code(self, "invalid_l2_trial_spec",
                     validate_l2_trial_spec,
                     _trial_spec(candidate_params={}))
        _assert_code(self, "invalid_max_cost_per_sample",
                     validate_l2_trial_spec,
                     _trial_spec(max_cost_per_sample=0))
        _assert_code(self, "invalid_max_cost_per_sample",
                     validate_l2_trial_spec,
                     _trial_spec(max_cost_per_sample=1.5))
        _assert_code(self, "invalid_max_tokens_per_sample",
                     validate_l2_trial_spec,
                     _trial_spec(max_tokens_per_sample=0))
        _assert_code(self, "invalid_max_tokens_per_sample",
                     validate_l2_trial_spec,
                     _trial_spec(max_tokens_per_sample=True))
        _assert_code(self, "invalid_max_samples",
                     validate_l2_trial_spec,
                     _trial_spec(max_samples=0))
        _assert_code(self, "invalid_ttl_seconds",
                     validate_l2_trial_spec,
                     _trial_spec(ttl_seconds=-1))
        _assert_code(self, "l2_stop_on_regression_required",
                     validate_l2_trial_spec,
                     _trial_spec(stop_on_regression=False))
        missing_stop = _trial_spec()
        del missing_stop["stop_on_regression"]
        _assert_code(self, "l2_stop_on_regression_required",
                     validate_l2_trial_spec, missing_stop)
        _assert_code(self, "invalid_baseline_snapshot",
                     validate_l2_trial_spec,
                     _trial_spec(baseline_snapshot=[]))
        trial = validate_l2_trial_spec(_trial_spec(started_at=100))
        self.assertEqual(trial["schema"], TRIAL_SCHEMA)
        self.assertEqual(trial["status"], "active")
        self.assertEqual(trial["samples_used"], 0)
        self.assertEqual(trial["reserved_samples"], 0)
        self.assertEqual(trial["budget_used"], 0.0)
        self.assertEqual(trial["reserved_budget"], 0.0)
        self.assertEqual(trial["regressions"], 0)
        self.assertEqual(trial["active_reservations"], {})

    def test_l2_trial_spec_rejects_negative_probe_budget_per_dispatch(self):
        for bad in (-1, -100, True, False, 1.5, "4", None):
            with self.subTest(bad=bad):
                _assert_code(
                    self, "invalid_l2_param_value", validate_l2_trial_spec,
                    _trial_spec(candidate_params={
                        "probe_budget_per_dispatch": bad}))
        for valid_value in (0, 4):
            trial = validate_l2_trial_spec(_trial_spec(
                candidate_params={"probe_budget_per_dispatch": valid_value}))
            self.assertEqual(
                trial["candidate_params"]["probe_budget_per_dispatch"],
                valid_value)
        for bad_weights in (
                [], {}, {"pool-a": 0}, {"pool-a": -1}, {"pool-a": True},
                {"pool-a": "1"}, {"pool-a": float("inf")}, {"": 1}):
            with self.subTest(bad_weights=bad_weights):
                _assert_code(
                    self, "invalid_l2_param_value", validate_l2_trial_spec,
                    _trial_spec(candidate_params={
                        "pool_usage_weights": bad_weights}))
        for bad_mode in ("", "  ", 123, None):
            with self.subTest(bad_mode=bad_mode):
                _assert_code(
                    self, "invalid_l2_param_value", validate_l2_trial_spec,
                    _trial_spec(candidate_params={
                        "cost_balance_mode": bad_mode}))
        valid = validate_l2_trial_spec(_trial_spec(candidate_params={
            "pool_usage_weights": {"pool-a": 1.0},
            "cost_balance_mode": "free_first_weighted",
            "probe_budget_per_dispatch": 2,
        }))
        self.assertEqual(valid["candidate_params"]["probe_budget_per_dispatch"], 2)

    def test_l2_stop_evaluation_reasons(self):
        trial = validate_l2_trial_spec(_trial_spec(
            started_at=100, ttl_seconds=50, max_samples=2,
            budget_cap=1.0, max_cost_per_sample=0.4))
        running = evaluate_trial_stop(trial, now_ts=149)
        self.assertIs(running["should_stop"], False)
        self.assertEqual(running["remaining_samples"], 2)
        self.assertEqual(running["remaining_budget"], 1.0)
        expired = evaluate_trial_stop(trial, now_ts=150)
        self.assertIs(expired["should_stop"], True)
        self.assertIs(expired["expired"], True)
        self.assertIn("ttl_expired", expired["reasons"])
        trial["regressions"] = 1
        regressed = evaluate_trial_stop(trial, now_ts=101)
        self.assertIn("regression_detected", regressed["reasons"])
        trial["regressions"] = 0
        trial["reserved_samples"] = 2
        full = evaluate_trial_stop(trial, now_ts=101)
        self.assertIn("max_samples_reached", full["reasons"])
        self.assertEqual(full["remaining_samples"], 0)
        trial["reserved_samples"] = 0
        trial["budget_used"] = 1.0
        over = evaluate_trial_stop(trial, now_ts=101)
        self.assertIn("budget_cap_reached", over["reasons"])
        self.assertEqual(over["remaining_budget"], 0.0)
        trial["status"] = "rolled_back"
        inactive = evaluate_trial_stop(trial, now_ts=101)
        self.assertIn("trial_not_active", inactive["reasons"])


class BootstrapStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_readonly_zero_creation_and_corrupt_ledger(self):
        runtime_dir = bootstrap_ledger_path(self.root).parent
        ledger = read_bootstrap_ledger(self.root)
        self.assertEqual(ledger["schema"], LEDGER_SCHEMA)
        self.assertEqual(ledger["seen_event_ids"], [])
        self.assertEqual(ledger["observations"], [])
        self.assertEqual(ledger["lessons"], {})
        self.assertEqual(ledger["holdout_evals"], [])
        self.assertEqual(ledger["used_improver_receipts"], {})
        self.assertEqual(ledger["trials"], {})
        self.assertIsNone(ledger["active_trial_id"])
        self.assertIsNone(ledger["ingested_evidence_digest"])
        self.assertIsNone(ledger["consumed_evidence_digest"])
        self.assertEqual(list_lessons(self.root), [])
        self.assertIsNone(get_active_l2_trial(self.root))
        summary = get_bootstrap_summary(self.root, now_ts=100)
        self.assertEqual(summary["observation_count"], 0)
        self.assertFalse(runtime_dir.exists())
        self.assertFalse(bootstrap_ledger_path(self.root).exists())
        runtime_dir.mkdir(parents=True)
        path = bootstrap_ledger_path(self.root)
        for raw in ("{not json", "[]", json.dumps({"schema": "wrong/1"}),
                    json.dumps({"schema": LEDGER_SCHEMA, "observations": "bad"})):
            path.write_text(raw, encoding="utf-8")
            with self.assertRaises(BootstrapLedgerCorruptError) as ctx:
                read_bootstrap_ledger(self.root)
            self.assertEqual(ctx.exception.code, "bootstrap_ledger_corrupt")
        with self.assertRaises(BootstrapLedgerCorruptError):
            get_bootstrap_summary(self.root)

    def test_observation_idempotency_and_dual_digest(self):
        first = _observation("rec-1")
        result = append_observations(self.root, [first], now_ts=100)
        self.assertEqual(result["added"], 1)
        self.assertEqual(result["skipped_duplicates"], 0)
        self.assertEqual(result["total_observations"], 1)
        digest_one = result["ingested_evidence_digest"]
        self.assertIsNotNone(digest_one)
        self.assertIsNone(result["consumed_evidence_digest"])
        duplicate = append_observations(self.root, [first], now_ts=101)
        self.assertEqual(duplicate["added"], 0)
        self.assertEqual(duplicate["skipped_duplicates"], 1)
        self.assertEqual(duplicate["ingested_evidence_digest"], digest_one)
        second = _observation("rec-2")
        result_two = append_observations(self.root, [first, second], now_ts=102)
        self.assertEqual(result_two["added"], 1)
        self.assertEqual(result_two["skipped_duplicates"], 1)
        self.assertEqual(result_two["total_observations"], 2)
        event_ids = sorted([
            compute_observation_event_id("verify", "rec-1", "fp-1"),
            compute_observation_event_id("verify", "rec-2", "fp-1"),
        ])
        self.assertEqual(result_two["ingested_evidence_digest"],
                         canonical_digest(event_ids))
        consumed = mark_evidence_consumed(
            self.root, result_two["ingested_evidence_digest"], now_ts=103)
        self.assertEqual(consumed["consumed_evidence_digest"],
                         consumed["ingested_evidence_digest"])
        self.assertFalse(consumed["has_pending_evidence"])
        summary = get_bootstrap_summary(self.root, now_ts=104)
        self.assertFalse(summary["has_pending_evidence"])
        self.assertEqual(summary["ingested_evidence_digest"],
                         summary["consumed_evidence_digest"])
        third = append_observations(
            self.root, [_observation("rec-3")], now_ts=105)
        self.assertEqual(third["added"], 1)
        self.assertNotEqual(third["ingested_evidence_digest"], digest_one)
        summary_after = get_bootstrap_summary(self.root, now_ts=106)
        self.assertTrue(summary_after["has_pending_evidence"])
        _assert_code(self, "invalid_evidence_digest",
                     mark_evidence_consumed, self.root, " ")

    def test_lesson_upsert_transition_and_citation_projection(self):
        upsert_lesson(self.root, _lesson(state="observation"), now_ts=10)
        saved = upsert_lesson(self.root, _lesson(state="draft"), now_ts=11)
        self.assertEqual(saved["state"], "draft")
        self.assertIs(saved["citation_only"], True)
        upsert_lesson(self.root, _lesson(state="verified"), now_ts=12)
        _assert_code(self, "invalid_lesson_transition", upsert_lesson,
                     self.root, _lesson(state="observation"), now_ts=13)
        transitioned = transition_lesson_state(
            self.root, "lesson-1", "retired", reason="obsolete", now_ts=14)
        self.assertEqual(transitioned["state"], "retired")
        _assert_code(self, "invalid_lesson_transition",
                     transition_lesson_state, self.root, "lesson-1", "draft")
        lessons = list_lessons(self.root)
        self.assertEqual(len(lessons), 1)
        self.assertIs(lessons[0]["citation_only"], True)
        retired = list_lessons(self.root, state="retired")
        self.assertEqual(len(retired), 1)
        path = bootstrap_ledger_path(self.root)
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["lessons"]["lesson-1"]["citation_only"] = False
        path.write_text(json.dumps(raw), encoding="utf-8")
        projected = list_lessons(self.root)
        self.assertIs(projected[0]["citation_only"], True)

    def test_holdout_eval_recording_and_receipt_reuse(self):
        upsert_lesson(self.root, _lesson(state="draft"), now_ts=10)
        eval_record = evaluate_holdout_promotion(_holdout_spec(
            candidate_version="cand-v1"))
        recorded = check_and_record_holdout_eval(
            self.root, eval_record, now_ts=20)
        self.assertTrue(recorded["recorded"])
        self.assertTrue(recorded["lesson_promoted"])
        self.assertEqual(recorded["lesson_state"], "verified")
        ledger = read_bootstrap_ledger(self.root)
        self.assertEqual(len(ledger["holdout_evals"]), 1)
        receipt = eval_record["improver_receipt_sha256"]
        self.assertEqual(ledger["used_improver_receipts"][receipt]["lesson_id"],
                         "lesson-1")
        other_lesson = evaluate_holdout_promotion(_holdout_spec(
            lesson_id="lesson-2", candidate_lesson_id="lesson-2"))
        _assert_code(self, "improver_receipt_reused_across_lessons",
                     check_and_record_holdout_eval, self.root, other_lesson)
        other_version = evaluate_holdout_promotion(_holdout_spec(
            candidate_version="cand-v2",
            candidate_version_from_artifact="cand-v2"))
        _assert_code(self, "improver_receipt_reused_across_lessons",
                     check_and_record_holdout_eval, self.root, other_version)
        summary = get_bootstrap_summary(self.root, now_ts=30)
        self.assertEqual(summary["holdout_eval_count"], 1)
        self.assertEqual(summary["holdout_promoted_count"], 1)
        self.assertEqual(summary["holdout_pass_rate"], 1.0)
        self.assertEqual(summary["lessons_by_state"]["verified"], 1)

    def test_l2_trial_reserve_settle_stop_and_rollback(self):
        start_l2_trial(self.root, _trial_spec(), now_ts=100)
        _assert_code(self, "active_l2_trial_exists", start_l2_trial,
                     self.root, _trial_spec(trial_id="trial-2"), now_ts=101)
        for bad in (0, -1, float("nan"), float("inf")):
            _assert_code(self, "invalid_reserved_cost", reserve_l2_trial_slot,
                         self.root, "trial-1", reserved_cost=bad, now_ts=102)
        first = reserve_l2_trial_slot(
            self.root, "trial-1", reserved_cost=0.4, now_ts=103)
        self.assertTrue(first["reserved"])
        self.assertEqual(first["trial"]["reserved_samples"], 1)
        settled = settle_l2_trial_slot(
            self.root, "trial-1", first["reservation_id"],
            actual_cost=None, regressed=False, now_ts=104)
        self.assertEqual(settled["cost_accounting"], "conservative_upper_bound")
        self.assertEqual(settled["budget_used"], 0.4)
        self.assertEqual(settled["samples_used"], 1)
        self.assertEqual(settled["status"], "active")
        second = reserve_l2_trial_slot(
            self.root, "trial-1", reserved_cost=0.4, now_ts=105)
        regressed = settle_l2_trial_slot(
            self.root, "trial-1", second["reservation_id"],
            actual_cost=0.2, regressed=True, now_ts=106)
        self.assertEqual(regressed["cost_accounting"], "actual")
        self.assertEqual(regressed["budget_used"], 0.6)
        self.assertEqual(regressed["regressions"], 1)
        self.assertEqual(regressed["status"], "stopped_auto")
        self.assertIsNone(get_active_l2_trial(self.root))
        _assert_code(self, "unknown_reservation_id", settle_l2_trial_slot,
                     self.root, "trial-1", "missing", actual_cost=0.1)
        another = start_l2_trial(
            self.root, _trial_spec(trial_id="trial-2"), now_ts=200)
        self.assertEqual(another["trial_id"], "trial-2")
        result = stop_or_rollback_l2_trial(
            self.root, "trial-2", reason="manual rollback", rollback=True,
            now_ts=201)
        self.assertEqual(result["status"], "rolled_back")
        self.assertEqual(result["baseline_snapshot"],
                         {"pool_usage_weights": {"pool-a": 1.0}})
        self.assertIsNone(get_active_l2_trial(self.root))
        summary = get_bootstrap_summary(self.root, now_ts=202)
        self.assertIsNone(summary["active_trial"])
        self.assertEqual(summary["trial_count"], 2)
        self.assertEqual(len(summary["historical_trials"]), 2)

    def test_l2_concurrent_reservation_budget_protection(self):
        start_l2_trial(self.root, _trial_spec(
            trial_id="trial-concurrent", budget_cap=1.0,
            max_cost_per_sample=0.4, max_samples=10), now_ts=100)
        thread_count = 6
        barrier = threading.Barrier(thread_count)
        results = []
        errors = []
        lock = threading.Lock()

        def worker():
            try:
                barrier.wait(timeout=10)
                outcome = reserve_l2_trial_slot(
                    self.root, "trial-concurrent", reserved_cost=0.4, now_ts=101)
                with lock:
                    results.append(outcome)
            except BaseException as error:  # pragma: no cover - surfaced below
                with lock:
                    errors.append(error)

        threads = [threading.Thread(target=worker) for _ in range(thread_count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertEqual(errors, [])
        accepted = [item for item in results if item["reserved"]]
        rejected = [item for item in results if not item["reserved"]]
        self.assertEqual(len(accepted), 2)
        self.assertEqual(len(rejected), 4)
        for item in rejected:
            self.assertEqual(item["reason"],
                             "insufficient_trial_budget_or_samples")
        ledger = read_bootstrap_ledger(self.root)
        trial = ledger["trials"]["trial-concurrent"]
        self.assertEqual(trial["reserved_samples"], 2)
        self.assertEqual(trial["reserved_budget"], 0.8)
        self.assertLessEqual(trial["reserved_budget"], trial["budget_cap"])
        self.assertEqual(len(trial["active_reservations"]), 2)
        exhausted = reserve_l2_trial_slot(
            self.root, "trial-concurrent", reserved_cost=0.4, now_ts=102)
        self.assertFalse(exhausted["reserved"])
        self.assertEqual(exhausted["reason"],
                         "insufficient_trial_budget_or_samples")
        self.assertEqual(
            len(read_bootstrap_ledger(self.root)["trials"][
                "trial-concurrent"]["active_reservations"]), 2)

    def test_holdout_promotion_rejects_missing_lesson_or_candidate_version_mismatch(self):
        upsert_lesson(self.root, _lesson(
            lesson_id="lesson-v2", state="draft",
            candidate_version="cand-v2"), now_ts=10)
        mismatch = evaluate_holdout_promotion(_holdout_spec(
            lesson_id="lesson-v2", candidate_lesson_id="lesson-v2",
            candidate_version="cand-v1",
            improver_receipt_sha256=_sha("receipt-v1")))
        _assert_code(self, "lesson_candidate_version_mismatch",
                     check_and_record_holdout_eval, self.root, mismatch,
                     now_ts=11)
        missing = evaluate_holdout_promotion(_holdout_spec(
            lesson_id="lesson-missing", candidate_lesson_id="lesson-missing",
            improver_receipt_sha256=_sha("receipt-missing")))
        _assert_code(self, "lesson_not_found",
                     check_and_record_holdout_eval, self.root, missing,
                     now_ts=12)
        receipt_mismatch = evaluate_holdout_promotion(_holdout_spec(
            lesson_id="lesson-v2", candidate_lesson_id="lesson-v2",
            candidate_version="cand-v2",
            candidate_version_from_artifact="cand-v2",
            improver_receipt_sha256=_sha("receipt-other")))
        _assert_code(self, "lesson_improver_receipt_mismatch",
                     check_and_record_holdout_eval, self.root,
                     receipt_mismatch, now_ts=13)
        eval_record = evaluate_holdout_promotion(_holdout_spec(
            lesson_id="lesson-v2", candidate_lesson_id="lesson-v2",
            candidate_version="cand-v2",
            candidate_version_from_artifact="cand-v2",
            improver_receipt_sha256=_sha("receipt-1")))
        missing_field = dict(eval_record)
        del missing_field["evaluator_receipt_sha256"]
        with self.assertRaises(BootstrapPolicyError):
            check_and_record_holdout_eval(self.root, missing_field, now_ts=14)
        bad_promoted = dict(eval_record)
        bad_promoted["quality_regressions"] = 1
        with self.assertRaises(BootstrapPolicyError):
            check_and_record_holdout_eval(self.root, bad_promoted, now_ts=15)
        regressed = dict(eval_record)
        regressed["candidate_metrics"] = {
            "pass_rate": 0.6, "effective_cost_usd": 0.5}
        with self.assertRaises(BootstrapPolicyError):
            check_and_record_holdout_eval(self.root, regressed, now_ts=16)
        self.assertEqual(read_bootstrap_ledger(self.root)["holdout_evals"], [])
        self.assertEqual(
            list_lessons(self.root, state="draft")[0]["state"], "draft")

    def test_store_rejects_forged_promoted_eval_with_cost_regression_or_unknown_cost_claim(self):
        upsert_lesson(self.root, _lesson(
            lesson_id="lesson-cost", state="draft"), now_ts=10)
        regressed = evaluate_holdout_promotion(_holdout_spec(
            lesson_id="lesson-cost", candidate_lesson_id="lesson-cost",
            baseline_metrics={"pass_rate": 0.7, "effective_cost_usd": 1.0},
            candidate_metrics={"pass_rate": 0.8, "effective_cost_usd": 2.0}))
        self.assertFalse(regressed["promoted"])
        forged_regressed = dict(regressed)
        forged_regressed["promoted"] = True
        _assert_code(self, "effective_cost_regressed",
                     check_and_record_holdout_eval, self.root,
                     forged_regressed, now_ts=11)
        zero_base = evaluate_holdout_promotion(_holdout_spec(
            lesson_id="lesson-cost", candidate_lesson_id="lesson-cost",
            baseline_metrics={"pass_rate": 0.7, "effective_cost_usd": 0.0},
            candidate_metrics={"pass_rate": 0.8, "effective_cost_usd": 0.1}))
        forged_zero = dict(zero_base)
        forged_zero["promoted"] = True
        _assert_code(self, "effective_cost_regressed",
                     check_and_record_holdout_eval, self.root,
                     forged_zero, now_ts=12)
        unknown = evaluate_holdout_promotion(_holdout_spec(
            lesson_id="lesson-cost", candidate_lesson_id="lesson-cost",
            baseline_metrics={"pass_rate": 0.7, "effective_cost_usd": None},
            candidate_metrics={"pass_rate": 0.8, "effective_cost_usd": 0.5},
            claim_cost_improvement=True))
        self.assertFalse(unknown["promoted"])
        forged_unknown = dict(unknown)
        forged_unknown["promoted"] = True
        _assert_code(self, "unknown_cost_cannot_claim_improvement",
                     check_and_record_holdout_eval, self.root,
                     forged_unknown, now_ts=13)
        ledger = read_bootstrap_ledger(self.root)
        self.assertEqual(ledger["holdout_evals"], [])
        self.assertEqual(ledger["used_improver_receipts"], {})
        self.assertEqual(
            list_lessons(self.root, state="draft")[0]["state"], "draft")

    def test_unbound_auto_draft_binds_and_promotes_while_bound_mismatch_still_rejected(self):
        upsert_lesson(self.root, _lesson(
            lesson_id="lesson-auto", state="draft", candidate_version="",
            improver_family="", improver_receipt_sha256=""), now_ts=10)
        auto_eval = evaluate_holdout_promotion(_holdout_spec(
            lesson_id="lesson-auto", candidate_lesson_id="lesson-auto",
            candidate_version="cand-auto",
            candidate_version_from_artifact="cand-auto",
            improver_receipt_sha256=_sha("receipt-auto")))
        self.assertTrue(auto_eval["promoted"])
        recorded = check_and_record_holdout_eval(
            self.root, auto_eval, now_ts=11)
        self.assertTrue(recorded["lesson_promoted"])
        self.assertEqual(recorded["lesson_state"], "verified")
        lessons = {item["lesson_id"]: item for item in list_lessons(self.root)}
        bound = lessons["lesson-auto"]
        self.assertEqual(bound["state"], "verified")
        self.assertEqual(bound["candidate_version"], "cand-auto")
        self.assertEqual(bound["improver_family"], "family-a")
        self.assertEqual(bound["improver_receipt_sha256"], _sha("receipt-auto"))

        upsert_lesson(self.root, _lesson(
            lesson_id="lesson-manual", state="draft", candidate_version="",
            improver_family="", improver_receipt_sha256=""), now_ts=12)
        bound_manual = bind_lesson_candidate(
            self.root, "lesson-manual", candidate_version="cand-v1",
            improver_family="Family-B",
            improver_receipt_sha256=_sha("receipt-manual"), now_ts=13)
        self.assertEqual(bound_manual["candidate_version"], "cand-v1")
        self.assertEqual(bound_manual["improver_family"], "family-b")
        self.assertEqual(
            bound_manual["improver_receipt_sha256"], _sha("receipt-manual"))
        _assert_code(self, "lesson_candidate_already_bound",
                     bind_lesson_candidate, self.root, "lesson-manual",
                     candidate_version="cand-v2", improver_family="family-b",
                     improver_receipt_sha256=_sha("receipt-manual-2"))
        _assert_code(self, "lesson_candidate_already_bound",
                     bind_lesson_candidate, self.root, "lesson-manual",
                     candidate_version="cand-v1", improver_family="family-b",
                     improver_receipt_sha256=_sha("receipt-manual-2"))
        _assert_code(self, "invalid_family", bind_lesson_candidate,
                     self.root, "lesson-manual", candidate_version="cand-v3",
                     improver_family="unknown",
                     improver_receipt_sha256=_sha("receipt-manual-3"))
        _assert_code(self, "invalid_evidence_digest", bind_lesson_candidate,
                     self.root, "lesson-manual", candidate_version="cand-v3",
                     improver_family="family-b", improver_receipt_sha256="bad")
        after = {item["lesson_id"]: item for item in list_lessons(self.root)}
        self.assertEqual(after["lesson-manual"]["candidate_version"], "cand-v1")
        self.assertEqual(
            after["lesson-manual"]["improver_receipt_sha256"],
            _sha("receipt-manual"))

        upsert_lesson(self.root, _lesson(
            lesson_id="lesson-v2", state="draft",
            candidate_version="cand-v2", improver_family="family-c",
            improver_receipt_sha256=_sha("receipt-v2")), now_ts=14)
        mismatch = evaluate_holdout_promotion(_holdout_spec(
            lesson_id="lesson-v2", candidate_lesson_id="lesson-v2",
            candidate_version="cand-v1",
            improver_receipt_sha256=_sha("receipt-v2")))
        self.assertTrue(mismatch["promoted"])
        _assert_code(self, "lesson_candidate_version_mismatch",
                     check_and_record_holdout_eval, self.root,
                     mismatch, now_ts=15)
        _assert_code(self, "lesson_not_found", bind_lesson_candidate,
                     self.root, "lesson-missing", candidate_version="cand-v1",
                     improver_family="family-b",
                     improver_receipt_sha256=_sha("receipt-missing"))

    def test_micro_cost_precision_never_rounds_to_zero(self):
        start_l2_trial(self.root, _trial_spec(
            trial_id="trial-micro", budget_cap=0.000001,
            max_cost_per_sample=0.0000004, max_samples=10), now_ts=100)
        expected_used = (0.0000004, 0.0000008)
        for index, expected in enumerate(expected_used):
            reserved = reserve_l2_trial_slot(
                self.root, "trial-micro", reserved_cost=0.0000004,
                now_ts=101 + index * 2)
            self.assertTrue(reserved["reserved"])
            settled = settle_l2_trial_slot(
                self.root, "trial-micro", reserved["reservation_id"],
                actual_cost=None, now_ts=102 + index * 2)
            self.assertEqual(settled["budget_used"], expected)
        rejected = reserve_l2_trial_slot(
            self.root, "trial-micro", reserved_cost=0.0000004, now_ts=110)
        self.assertFalse(rejected["reserved"])
        self.assertEqual(rejected["reason"],
                         "insufficient_trial_budget_or_samples")
        self.assertEqual(rejected["remaining_budget"], 0.0000002)
        trial = read_bootstrap_ledger(self.root)["trials"]["trial-micro"]
        self.assertEqual(trial["budget_used"], 0.0000008)
        self.assertEqual(trial["reserved_budget"], 0.0)
        self.assertEqual(trial["reserved_samples"], 0)
        self.assertEqual(trial["active_reservations"], {})

    def test_corrupt_ledger_missing_reserved_budget_or_divergent_reservations_fails_closed(self):
        start_l2_trial(self.root, _trial_spec(
            trial_id="trial-corrupt"), now_ts=100)
        reserved = reserve_l2_trial_slot(
            self.root, "trial-corrupt", reserved_cost=0.4, now_ts=101)
        self.assertTrue(reserved["reserved"])
        path = bootstrap_ledger_path(self.root)
        base_raw = json.loads(path.read_text(encoding="utf-8"))
        missing_budget = json.loads(json.dumps(base_raw))
        del missing_budget["trials"]["trial-corrupt"]["reserved_budget"]
        missing_top = json.loads(json.dumps(base_raw))
        del missing_top["trials"]
        extra_reservation = json.loads(json.dumps(base_raw))
        extra_reservation["trials"]["trial-corrupt"]["active_reservations"][
            "res-extra"] = {"reserved_cost": 0.25, "reserved_at": 102}
        divergent_sum = json.loads(json.dumps(base_raw))
        divergent_sum["trials"]["trial-corrupt"]["active_reservations"][
            "res-extra"] = {"reserved_cost": 0.25, "reserved_at": 102}
        divergent_sum["trials"]["trial-corrupt"]["reserved_samples"] = 2
        for raw in (missing_budget, missing_top,
                    extra_reservation, divergent_sum):
            path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaises(BootstrapLedgerCorruptError):
                read_bootstrap_ledger(self.root)
            with self.assertRaises(BootstrapLedgerCorruptError):
                reserve_l2_trial_slot(
                    self.root, "trial-corrupt", reserved_cost=0.1, now_ts=103)
            with self.assertRaises(BootstrapLedgerCorruptError):
                get_bootstrap_summary(self.root, now_ts=104)


if __name__ == "__main__":
    unittest.main()
