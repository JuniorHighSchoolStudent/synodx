"""Unit tests for the pure Layer 2 Slice C soft policies.

Covers session rotation policy validation/triggers, scheduler priority queue
ordering/aging/fallback, and dispatch roster skip attribution/drift audit.
"""

from __future__ import annotations

import unittest

from synodx.policy.quorum.dispatch_roster_audit import DEFAULT_ROSTER_DRIFT_POLICY, DispatchRosterAuditError, SKIP_REASONS, audit_preferred_roster_skips, normalize_roster_drift_policy
from synodx.policy.routing.scheduler_priority_queue import DEFAULT_PRIORITY_QUEUE_POLICY, PRIORITY_CLASSES, PRIORITY_RANKS, SchedulerPriorityQueueError, normalize_priority_queue_policy, rank_scheduler_queue
from synodx.policy.lifecycle.session_rotation_policy import DEFAULT_SESSION_ROTATION_POLICY, SESSION_ROTATION_POLICY_SCHEMA, SessionRotationPolicyError, evaluate_rotation_trigger, normalize_session_rotation_policy


def _dispatched(dispatch_id, pool="pool-other", model="model-other", **extra):
    record = {
        "dispatch_id": dispatch_id,
        "pool": pool,
        "model": model,
        "status": "dispatched",
    }
    record.update(extra)
    return record


def _three_other_dispatches():
    return [_dispatched("d1"), _dispatched("d2"), _dispatched("d3")]


def _owner_config(prefs, **extra):
    config = {
        "pool_preferred_models": prefs,
        "provenance": {"pool_preferred_models": "owner"},
    }
    config.update(extra)
    return config


class SessionRotationPolicyTests(unittest.TestCase):
    def test_defaults_and_partial_normalization(self):
        defaults = normalize_session_rotation_policy()
        self.assertEqual(defaults, DEFAULT_SESSION_ROTATION_POLICY)
        defaults["enabled"] = False
        self.assertTrue(DEFAULT_SESSION_ROTATION_POLICY["enabled"])
        custom = normalize_session_rotation_policy({
            "enabled": True,
            "max_context_ratio": 0.5,
            "max_session_turns": 5,
        })
        self.assertEqual(custom["max_context_ratio"], 0.5)
        self.assertEqual(custom["max_session_turns"], 5)
        self.assertEqual(custom["max_session_wall_sec"], 3600)
        self.assertIs(custom["enabled"], True)
        with_schema = normalize_session_rotation_policy({
            "schema": SESSION_ROTATION_POLICY_SCHEMA,
            "stall_convergence_threshold": 7,
        })
        self.assertEqual(with_schema["stall_convergence_threshold"], 7)
        self.assertEqual(SESSION_ROTATION_POLICY_SCHEMA,
                         "session-rotation-policy/1")

    def test_malformed_policy_fails_closed(self):
        bad_inputs = [
            ["not", "a", "mapping"],
            {"enabled": 1},
            {"enabled": "true"},
            {"rotate_on_stage_boundary": 0},
            {"max_session_wall_sec": 0},
            {"max_session_wall_sec": -1},
            {"max_session_wall_sec": True},
            {"max_session_wall_sec": 1.5},
            {"max_session_turns": 0},
            {"max_session_turns": True},
            {"max_context_ratio": 0.09},
            {"max_context_ratio": 1.0},
            {"max_context_ratio": True},
            {"max_context_ratio": float("nan")},
            {"max_context_ratio": float("inf")},
            {"max_context_ratio": "0.5"},
            {"stall_convergence_threshold": 0},
            {"stall_convergence_threshold": False},
            {"unexpected_field": True},
            {"schema": "session-rotation-policy/999"},
        ]
        for raw in bad_inputs:
            with self.subTest(raw=raw):
                with self.assertRaises(SessionRotationPolicyError) as caught:
                    normalize_session_rotation_policy(raw)
                self.assertIsInstance(caught.exception.code, str)
                self.assertTrue(caught.exception.code)

    def test_disabled_policy_never_rotates(self):
        metrics = {
            "status": "active",
            "stage_boundary_reached": True,
            "wall_sec": 999999,
            "turns": 999,
            "context_ratio": 0.99,
        }
        checkpoint = {"status": "stalled", "consecutive_zero_delta": 99}
        for policy in ({"enabled": False},):
            with self.subTest(policy=policy):
                result = evaluate_rotation_trigger(metrics, checkpoint, policy)
                self.assertEqual(result, {
                    "should_rotate": False,
                    "reasons": [],
                    "policy_enabled": False,
                    "idle_skipped": False,
                })
        default_result = evaluate_rotation_trigger(metrics, checkpoint, None)
        self.assertTrue(default_result["policy_enabled"])
        self.assertTrue(default_result["should_rotate"])

    def test_non_active_sessions_are_idle_skipped(self):
        policy = {"enabled": True}
        checkpoint = {"status": "stalled", "consecutive_zero_delta": 10}
        for status in ("idle", "completed", "paused", "superseded", None):
            metrics = {
                "status": status,
                "stage_boundary_reached": True,
                "wall_sec": 999999,
                "turns": 999,
                "context_ratio": 0.99,
            }
            with self.subTest(status=status):
                result = evaluate_rotation_trigger(metrics, checkpoint, policy)
                self.assertFalse(result["should_rotate"])
                self.assertTrue(result["idle_skipped"])
                self.assertTrue(result["policy_enabled"])
                self.assertEqual(result["reasons"], [])

    def test_stage_boundary_trigger_respects_flag(self):
        metrics = {"status": "active", "stage_boundary_reached": True}
        enabled = evaluate_rotation_trigger(
            metrics, None, {"enabled": True})
        self.assertTrue(enabled["should_rotate"])
        self.assertEqual(enabled["reasons"], ["stage_boundary"])
        self.assertFalse(enabled["idle_skipped"])
        disabled_boundary = evaluate_rotation_trigger(
            metrics, None,
            {"enabled": True, "rotate_on_stage_boundary": False})
        self.assertFalse(disabled_boundary["should_rotate"])
        self.assertEqual(disabled_boundary["reasons"], [])
        not_reached = evaluate_rotation_trigger(
            {"status": "active", "stage_boundary_reached": False},
            None, {"enabled": True})
        self.assertEqual(not_reached["reasons"], [])

    def test_resource_thresholds_trigger_at_or_above_limit(self):
        policy = {"enabled": True}
        below = evaluate_rotation_trigger(
            {"status": "active", "wall_sec": 3599.9, "turns": 23,
             "context_ratio": 0.749},
            None, policy)
        self.assertEqual(below["reasons"], [])
        wall = evaluate_rotation_trigger(
            {"status": "active", "wall_sec": 3600}, None, policy)
        self.assertEqual(wall["reasons"], ["wall_time_limit"])
        turns = evaluate_rotation_trigger(
            {"status": "active", "turns": 24}, None, policy)
        self.assertEqual(turns["reasons"], ["turn_count_limit"])
        ratio = evaluate_rotation_trigger(
            {"status": "active", "context_ratio": 0.75}, None, policy)
        self.assertEqual(ratio["reasons"], ["context_ratio_limit"])
        combined = evaluate_rotation_trigger(
            {"status": "active", "wall_sec": 3600, "turns": 24,
             "context_ratio": 0.99},
            None, policy)
        self.assertEqual(combined["reasons"], [
            "wall_time_limit", "turn_count_limit", "context_ratio_limit"])
        self.assertTrue(combined["should_rotate"])

    def test_convergence_and_drift_triggers(self):
        policy = {"enabled": True}
        active = {"status": "active"}
        stalled = evaluate_rotation_trigger(
            active, {"status": "stalled"}, policy)
        self.assertEqual(stalled["reasons"], ["convergence_stalled"])
        drift = evaluate_rotation_trigger(
            active, {"status": "drift_detected"}, policy)
        self.assertEqual(drift["reasons"], ["semantic_drift_detected"])
        zero_delta = evaluate_rotation_trigger(
            active, {"status": "progressing", "consecutive_zero_delta": 3},
            policy)
        self.assertEqual(zero_delta["reasons"], ["convergence_stalled"])
        below = evaluate_rotation_trigger(
            active, {"status": "progressing", "consecutive_zero_delta": 2},
            policy)
        self.assertEqual(below["reasons"], [])
        custom = evaluate_rotation_trigger(
            active, {"status": "progressing", "consecutive_zero_delta": 2},
            {"enabled": True, "stall_convergence_threshold": 2})
        self.assertEqual(custom["reasons"], ["convergence_stalled"])
        both = evaluate_rotation_trigger(
            active, {"status": "drift_detected",
                     "consecutive_zero_delta": 5},
            policy)
        self.assertEqual(both["reasons"], [
            "convergence_stalled", "semantic_drift_detected"])


class SchedulerPriorityQueueTests(unittest.TestCase):
    def test_constants_and_policy_normalization(self):
        self.assertEqual(PRIORITY_CLASSES, (
            "human_unblock", "audit_closeout", "checkpoint_resume",
            "session_rotation", "execution_wave", "background_gc"))
        self.assertEqual(PRIORITY_RANKS["human_unblock"], 0)
        self.assertEqual(PRIORITY_RANKS["audit_closeout"], 0)
        self.assertEqual(PRIORITY_RANKS["checkpoint_resume"], 1)
        self.assertEqual(PRIORITY_RANKS["session_rotation"], 1)
        self.assertEqual(PRIORITY_RANKS["execution_wave"], 2)
        self.assertEqual(PRIORITY_RANKS["background_gc"], 3)
        defaults = normalize_priority_queue_policy()
        self.assertEqual(defaults, DEFAULT_PRIORITY_QUEUE_POLICY)
        defaults["enabled"] = False
        self.assertTrue(DEFAULT_PRIORITY_QUEUE_POLICY["enabled"])
        self.assertEqual(normalize_priority_queue_policy({
            "aging_sec": 0, "max_aging_boost": 0}), {
            "enabled": True, "aging_sec": 0, "max_aging_boost": 0})
        bad_policies = [
            ["bad"],
            {"enabled": 1},
            {"aging_sec": -1},
            {"aging_sec": True},
            {"aging_sec": float("nan")},
            {"aging_sec": "300"},
            {"max_aging_boost": -1},
            {"max_aging_boost": True},
            {"max_aging_boost": 1.5},
            {"unknown": 1},
        ]
        for raw in bad_policies:
            with self.subTest(raw=raw):
                with self.assertRaises(SchedulerPriorityQueueError) as caught:
                    normalize_priority_queue_policy(raw)
                self.assertTrue(caught.exception.code)

    def test_p0_p1_p2_p3_ranking_and_annotations(self):
        items = [
            {"id": "human", "priority_class": "human_unblock",
             "enqueued_at": 1000},
            {"id": "audit", "priority_class": "audit_closeout",
             "enqueued_at": 1000},
            {"id": "resume", "priority_class": "checkpoint_resume",
             "enqueued_at": 1000},
            {"id": "rotate", "priority_class": "session_rotation",
             "enqueued_at": 1000},
            {"id": "wave", "priority_class": "execution_wave",
             "enqueued_at": 1000},
            {"id": "gc", "priority_class": "background_gc",
             "enqueued_at": 1000},
        ]
        ranked = rank_scheduler_queue(items, now_ts=1000)
        self.assertEqual([row["id"] for row in ranked], [
            "human", "audit", "resume", "rotate", "wave", "gc"])
        self.assertEqual(
            [(row["effective_priority_rank"], row["base_priority_rank"])
             for row in ranked],
            [(0, 0), (0, 0), (1, 1), (1, 1), (2, 2), (3, 3)])
        self.assertTrue(all(row["aging_boost"] == 0 for row in ranked))

    def test_unknown_priority_defaults_to_execution_wave(self):
        items = [
            {"id": "unknown", "priority_class": "mystery"},
            {"id": "missing"},
            {"id": "wave", "priority_class": "execution_wave"},
            {"id": "p0", "priority_class": "human_unblock"},
        ]
        ranked = rank_scheduler_queue(items, now_ts=500)
        self.assertEqual([row["id"] for row in ranked], [
            "p0", "unknown", "missing", "wave"])
        by_id = {row["id"]: row for row in ranked}
        for key in ("unknown", "missing", "wave"):
            self.assertEqual(by_id[key]["base_priority_rank"], 2)
            self.assertEqual(by_id[key]["effective_priority_rank"], 2)

    def test_fifo_tie_break_by_input_order_seq_and_enqueued_at(self):
        items = [
            {"id": "a", "priority_class": "execution_wave",
             "enqueued_at": 1000},
            {"id": "b", "priority_class": "execution_wave",
             "enqueued_at": 1000},
            {"id": "c", "priority_class": "execution_wave",
             "enqueued_at": 1000},
        ]
        ranked = rank_scheduler_queue(items, now_ts=1000)
        self.assertEqual([row["id"] for row in ranked], ["a", "b", "c"])
        seq_items = [
            {"id": "a", "priority_class": "execution_wave",
             "enqueued_at": 1000, "seq": 20},
            {"id": "b", "priority_class": "execution_wave",
             "enqueued_at": 1000, "seq": 10},
            {"id": "c", "priority_class": "execution_wave",
             "enqueued_at": 1000, "seq": 30},
        ]
        seq_ranked = rank_scheduler_queue(seq_items, now_ts=1000)
        self.assertEqual([row["id"] for row in seq_ranked], ["b", "a", "c"])
        enq_items = [
            {"id": "new", "priority_class": "execution_wave",
             "enqueued_at": 1000},
            {"id": "old", "priority_class": "execution_wave",
             "enqueued_at": 900},
        ]
        enq_ranked = rank_scheduler_queue(enq_items, now_ts=1000)
        self.assertEqual([row["id"] for row in enq_ranked], ["old", "new"])

    def test_aging_boost_and_p3_never_preempts_p0(self):
        policy = {"aging_sec": 100, "max_aging_boost": 5}
        items = [
            {"id": "gc", "priority_class": "background_gc",
             "enqueued_at": 0},
            {"id": "wave", "priority_class": "execution_wave",
             "enqueued_at": 0},
            {"id": "p1", "priority_class": "checkpoint_resume",
             "enqueued_at": 0},
            {"id": "p0", "priority_class": "human_unblock",
             "enqueued_at": 1000},
        ]
        ranked = rank_scheduler_queue(items, now_ts=1000, policy=policy)
        self.assertEqual(ranked[0]["id"], "p0")
        by_id = {row["id"]: row for row in ranked}
        self.assertEqual(by_id["gc"]["effective_priority_rank"], 1)
        self.assertEqual(by_id["gc"]["aging_boost"], 5)
        self.assertEqual(by_id["wave"]["effective_priority_rank"], 1)
        self.assertEqual(by_id["p1"]["effective_priority_rank"], 1)
        self.assertEqual(by_id["p0"]["effective_priority_rank"], 0)
        self.assertEqual(by_id["p0"]["aging_boost"], 0)
        self.assertGreaterEqual(by_id["gc"]["effective_priority_rank"], 1)
        default_policy_ranked = rank_scheduler_queue([
            {"id": "wave-aged", "priority_class": "execution_wave",
             "enqueued_at": 700},
            {"id": "gc-aged", "priority_class": "background_gc",
             "enqueued_at": 700},
        ], now_ts=1000)
        self.assertEqual(default_policy_ranked[0]["id"], "wave-aged")
        self.assertEqual(
            default_policy_ranked[0]["effective_priority_rank"], 1)
        self.assertEqual(
            default_policy_ranked[1]["effective_priority_rank"], 2)

    def test_disabled_policy_preserves_exact_order(self):
        items = [
            {"id": "gc", "priority_class": "background_gc",
             "enqueued_at": 0, "seq": 9},
            {"id": "p0", "priority_class": "human_unblock",
             "enqueued_at": 1000},
            {"id": "wave", "priority_class": "execution_wave",
             "enqueued_at": 500},
            {"id": "p1", "priority_class": "session_rotation",
             "enqueued_at": 900},
        ]
        snapshot = [dict(item) for item in items]
        ranked = rank_scheduler_queue(
            items, now_ts=100000, policy={"enabled": False})
        self.assertEqual(ranked, items)
        self.assertEqual(items, snapshot)
        for row in ranked:
            self.assertNotIn("effective_priority_rank", row)
            self.assertNotIn("base_priority_rank", row)
            self.assertNotIn("aging_boost", row)

    def test_invalid_ranking_inputs_fail_closed(self):
        with self.assertRaises(SchedulerPriorityQueueError) as caught:
            rank_scheduler_queue([], now_ts=float("nan"))
        self.assertTrue(caught.exception.code)
        with self.assertRaises(SchedulerPriorityQueueError):
            rank_scheduler_queue([{"enqueued_at": "bad"}], now_ts=10)
        with self.assertRaises(SchedulerPriorityQueueError):
            rank_scheduler_queue([
                {"enqueued_at": 10, "seq": "bad"}], now_ts=10)
        with self.assertRaises(SchedulerPriorityQueueError):
            rank_scheduler_queue(["not-a-dict"], now_ts=10)
        with self.assertRaises(SchedulerPriorityQueueError):
            rank_scheduler_queue({"not": "a-list"}, now_ts=10)


class DispatchRosterAuditTests(unittest.TestCase):
    def test_drift_policy_constants_and_validation(self):
        self.assertEqual(DEFAULT_ROSTER_DRIFT_POLICY, {
            "enabled": True, "zero_hit_window": 3,
            "max_low_cost_credit": 0.1})
        self.assertEqual(SKIP_REASONS, frozenset({
            "tier_mismatch", "free_trial_circuit_open",
            "unprobed_or_expired", "cooldown_active",
            "pool_disabled", "overridden_by_prior_usage", "family_tainted",
            "quota_low", "role_binding", "pool_role_disallowed", "concurrency_limit",
            "max_credit_multiplier", "quota_exhausted", "unavailable",
            "no_catalog_candidate", "no_executor_profile",
            "probe_budget_deferred", "probe_failed", "evidence_ttl_unknown",
            "quota_evidence_missing", "cost_evidence_missing",
            "tool_access_incompatible", "audit_role_excluded"}))
        defaults = normalize_roster_drift_policy()
        self.assertEqual(defaults, DEFAULT_ROSTER_DRIFT_POLICY)
        defaults["enabled"] = False
        self.assertTrue(DEFAULT_ROSTER_DRIFT_POLICY["enabled"])
        self.assertEqual(normalize_roster_drift_policy({
            "zero_hit_window": 5, "max_low_cost_credit": 0}),
            {"enabled": True, "zero_hit_window": 5,
             "max_low_cost_credit": 0.0})
        bad_policies = [
            ["bad"],
            {"enabled": 1},
            {"zero_hit_window": 0},
            {"zero_hit_window": -1},
            {"zero_hit_window": True},
            {"zero_hit_window": 2.5},
            {"max_low_cost_credit": -0.1},
            {"max_low_cost_credit": True},
            {"max_low_cost_credit": "0.1"},
            {"max_low_cost_credit": float("nan")},
            {"unknown": 1},
        ]
        for raw in bad_policies:
            with self.subTest(raw=raw):
                with self.assertRaises(DispatchRosterAuditError) as caught:
                    normalize_roster_drift_policy(raw)
                self.assertTrue(caught.exception.code)

    def test_skip_reason_attribution_exact(self):
        prefs = {
            "pool-tier": ["model-tier"],
            "pool-probe": ["model-probe"],
            "pool-prior": ["model-prior"],
            "pool-cool": ["model-cool"],
            "pool-disabled": ["model-disabled"],
            "pool-fam": ["model-fam"],
            "pool-low": ["model-low"],
            "pool-selected": ["model-selected"],
        }
        config = {
            "pool_preferred_models": prefs,
            "provenance": {"pool_preferred_models": "project"},
        }
        diagnostics = {
            "filtered_candidates": [
                {"pool": "pool-tier", "model": "model-tier",
                 "reason": "tier_mismatch"},
                {"pool": "pool-probe", "model": "model-probe",
                 "reasons": ["unprobed_or_expired"]},
            ],
            "without_prior_usage_winner": [
                {"pool": "pool-prior", "model": "model-prior"}],
            "cooldowns": [
                {"pool": "pool-cool", "model": "model-cool",
                 "active": True}],
            "pool_gates": {
                "pool-disabled": {"enabled": False}},
            "candidates": [
                {"pool": "pool-fam", "model": "model-fam",
                 "origin_family": "fam-x"}],
            "tainted_families": ["fam-x"],
            "quota_low_pools": ["pool-low"],
        }
        result = audit_preferred_roster_skips(
            diagnostics, config,
            selected_profiles=[
                {"pool": "pool-selected", "model": "model-selected"}],
            drift_policy={"enabled": False})
        self.assertEqual(result["schema"], "dispatch-roster-audit/1")
        by_model = {
            row["model"]: row
            for row in result["skipped_preferred_models"]
        }
        self.assertEqual(set(by_model), {
            "model-tier", "model-probe", "model-prior", "model-cool",
            "model-disabled", "model-fam", "model-low"})
        expected = {
            "model-tier": ["tier_mismatch"],
            "model-probe": ["unprobed_or_expired"],
            "model-prior": ["overridden_by_prior_usage"],
            "model-cool": ["cooldown_active"],
            "model-disabled": ["pool_disabled"],
            "model-fam": ["family_tainted"],
            "model-low": ["quota_low"],
        }
        for model, reasons in expected.items():
            with self.subTest(model=model):
                self.assertEqual(by_model[model]["reasons"], reasons)
                self.assertEqual(by_model[model]["declared_by"], "unknown")
        self.assertEqual(result["roster_drift_alerts"], [])

    def test_remaining_skip_reason_codes_supported(self):
        prefs = {
            "pool-role": ["model-role"],
            "pool-conc": ["model-conc"],
            "pool-credit": ["model-credit"],
            "pool-exhausted": ["model-exhausted"],
        }
        config = {"pool_preferred_models": prefs}
        diagnostics = {
            "filtered_candidates": [
                {"pool": "pool-role", "model": "model-role",
                 "reason": "role_binding"},
                {"pool": "pool-conc", "model": "model-conc",
                 "reason": "concurrency_limit"},
                {"pool": "pool-credit", "model": "model-credit",
                 "reason": "max_credit_multiplier"},
                {"pool": "pool-exhausted", "model": "model-exhausted",
                 "reason": "quota_exhausted"},
            ],
        }
        result = audit_preferred_roster_skips(
            diagnostics, config, selected_profiles=[],
            drift_policy={"enabled": False})
        reasons = {
            row["model"]: row["reasons"]
            for row in result["skipped_preferred_models"]
        }
        self.assertEqual(reasons, {
            "model-role": ["role_binding"],
            "model-conc": ["concurrency_limit"],
            "model-credit": ["max_credit_multiplier"],
            "model-exhausted": ["quota_exhausted"],
        })

    def test_unknown_provenance_is_factual_but_no_owner_alert(self):
        config = {
            "pool_preferred_models": {"pool-a": ["model-a"]},
            "model_credit_multipliers": {"model-a": 0.0},
        }
        diagnostics = {
            "filtered_candidates": [
                {"pool": "pool-a", "model": "model-a",
                 "reason": "tier_mismatch"}],
        }
        result = audit_preferred_roster_skips(
            diagnostics, config, selected_profiles=[],
            recent_telemetry=_three_other_dispatches())
        self.assertEqual(len(result["skipped_preferred_models"]), 1)
        skipped = result["skipped_preferred_models"][0]
        self.assertEqual(skipped["declared_by"], "unknown")
        self.assertEqual(skipped["reasons"], ["tier_mismatch"])
        self.assertEqual(result["roster_drift_alerts"], [])

    def test_non_owner_anchor_intent_does_not_fire_owner_alert(self):
        config = {"model_credit_multipliers": {"model-a": 0.0}}
        diagnostics = {
            "filtered_candidates": [
                {"pool": "pool-a", "model": "model-a",
                 "reason": "tier_mismatch"}],
        }
        for declared_by in ("operator", "system"):
            anchor = {
                "declared_by": declared_by,
                "preferred_models": {"pool-a": ["model-a"]},
            }
            with self.subTest(declared_by=declared_by):
                result = audit_preferred_roster_skips(
                    diagnostics, config, selected_profiles=[],
                    anchor_intent=anchor,
                    recent_telemetry=_three_other_dispatches())
                self.assertEqual(
                    result["skipped_preferred_models"], [])
                self.assertEqual(result["roster_drift_alerts"], [])

    def test_owner_declared_zero_cost_model_fires_drift_alert(self):
        config = _owner_config(
            {"pool-cheap": ["model-cheap"]},
            model_credit_multipliers={"model-cheap": 0.0})
        diagnostics = {
            "filtered_candidates": [
                {"pool": "pool-cheap", "model": "model-cheap",
                 "reason": "cooldown_active"}],
        }
        result = audit_preferred_roster_skips(
            diagnostics, config, selected_profiles=[],
            recent_telemetry=_three_other_dispatches())
        self.assertEqual(len(result["skipped_preferred_models"]), 1)
        skipped = result["skipped_preferred_models"][0]
        self.assertEqual(skipped["declared_by"], "owner")
        self.assertEqual(skipped["reasons"], ["cooldown_active"])
        self.assertEqual(len(result["roster_drift_alerts"]), 1)
        alert = result["roster_drift_alerts"][0]
        self.assertEqual(alert["code"], "preferred_roster_underutilized")
        self.assertEqual(alert["pool"], "pool-cheap")
        self.assertEqual(alert["model"], "model-cheap")
        self.assertEqual(alert["declared_by"], "owner")
        self.assertEqual(alert["window_dispatches"], 3)
        self.assertEqual(alert["reasons"], ["cooldown_active"])
        self.assertIsInstance(alert["recommended_action"], str)
        self.assertTrue(alert["recommended_action"])
        self.assertEqual(
            result["utilization_window"]["window_dispatches"], 3)

    def test_owner_anchor_intent_zero_cost_fires_alert(self):
        anchor = {
            "declared_by": "owner",
            "preferred_models": [
                {"pool": "pool-anchor", "model": "model-anchor",
                 "credit_multiplier": 0.0}],
        }
        diagnostics = {
            "filtered_candidates": [
                {"pool": "pool-anchor", "model": "model-anchor",
                 "reason": "unprobed_or_expired"}],
        }
        result = audit_preferred_roster_skips(
            diagnostics, {}, selected_profiles=[],
            anchor_intent=anchor,
            recent_telemetry=_three_other_dispatches())
        self.assertEqual(len(result["skipped_preferred_models"]), 1)
        self.assertEqual(
            result["skipped_preferred_models"][0]["declared_by"], "owner")
        self.assertEqual(len(result["roster_drift_alerts"]), 1)
        self.assertEqual(
            result["roster_drift_alerts"][0]["model"], "model-anchor")
        self.assertEqual(
            result["roster_drift_alerts"][0]["reasons"],
            ["unprobed_or_expired"])

    def test_owner_preferred_model_with_hits_does_not_alert(self):
        config = _owner_config(
            {"pool-cheap": ["model-cheap"]},
            model_credit_multipliers={"model-cheap": 0.05})
        diagnostics = {
            "filtered_candidates": [
                {"pool": "pool-cheap", "model": "model-cheap",
                 "reason": "tier_mismatch"}],
        }
        telemetry = [
            _dispatched("d1", pool="pool-cheap", model="model-cheap"),
            _dispatched("d2"),
            _dispatched("d3"),
        ]
        result = audit_preferred_roster_skips(
            diagnostics, config, selected_profiles=[],
            recent_telemetry=telemetry)
        self.assertEqual(result["roster_drift_alerts"], [])
        hits = {
            (row["pool"], row["model"]): row["hits"]
            for row in result["utilization_window"]["hits_by_model"]
        }
        self.assertEqual(hits[("pool-cheap", "model-cheap")], 1)

    def test_window_uses_last_unique_dispatches(self):
        config = _owner_config(
            {"pool-cheap": ["model-cheap"]},
            model_credit_multipliers={"model-cheap": 0.0})
        diagnostics = {
            "filtered_candidates": [
                {"pool": "pool-cheap", "model": "model-cheap",
                 "reason": "tier_mismatch"}],
        }
        telemetry = [
            _dispatched("d1", pool="pool-cheap", model="model-cheap"),
            _dispatched("d2"),
            _dispatched("d3"),
            _dispatched("d4"),
        ]
        result = audit_preferred_roster_skips(
            diagnostics, config, selected_profiles=[],
            recent_telemetry=telemetry)
        self.assertEqual(
            result["utilization_window"]["window_dispatches"], 3)
        self.assertEqual(
            result["utilization_window"]["window_dispatch_ids"],
            ["d2", "d3", "d4"])
        self.assertEqual(len(result["roster_drift_alerts"]), 1)

    def test_hold_and_non_dispatched_records_are_excluded(self):
        config = _owner_config(
            {"pool-cheap": ["model-cheap"]},
            model_credit_multipliers={"model-cheap": 0.0})
        diagnostics = {
            "filtered_candidates": [
                {"pool": "pool-cheap", "model": "model-cheap",
                 "reason": "tier_mismatch"}],
        }
        telemetry = _three_other_dispatches() + [
            {"dispatch_id": "h1", "pool": "pool-cheap",
             "model": "model-cheap", "status": "hold"},
            {"dispatch_id": "h2", "pool": "pool-cheap",
             "model": "model-cheap", "hold": {"code": "quorum_hold"}},
            {"dispatch_id": "h3", "pool": "pool-cheap",
             "model": "model-cheap", "dispatched": False},
            {"dispatch_id": "h4", "pool": "pool-cheap",
             "model": "model-cheap", "status": "queued"},
        ]
        result = audit_preferred_roster_skips(
            diagnostics, config, selected_profiles=[],
            recent_telemetry=telemetry)
        utilization = result["utilization_window"]
        self.assertEqual(utilization["records_scanned"], 7)
        self.assertEqual(
            utilization["hold_or_nondispatched_excluded"], 4)
        self.assertEqual(utilization["unique_executed_dispatches"], 3)
        self.assertEqual(utilization["window_dispatches"], 3)
        self.assertEqual(len(result["roster_drift_alerts"]), 1)

    def test_duplicate_dispatch_id_attempts_collapse(self):
        config = _owner_config(
            {"pool-cheap": ["model-cheap"]},
            model_credit_multipliers={"model-cheap": 0.0})
        diagnostics = {
            "filtered_candidates": [
                {"pool": "pool-cheap", "model": "model-cheap",
                 "reason": "tier_mismatch"}],
        }
        telemetry = [
            _dispatched("d1", attempt_index=1),
            _dispatched("d1", attempt_index=2),
            _dispatched("d1", attempt_index=3, pool="pool-cheap",
                        model="model-cheap"),
            _dispatched("d2"),
            _dispatched("d3"),
        ]
        result = audit_preferred_roster_skips(
            diagnostics, config, selected_profiles=[],
            recent_telemetry=telemetry)
        utilization = result["utilization_window"]
        self.assertEqual(utilization["unique_executed_dispatches"], 3)
        self.assertEqual(utilization["window_dispatches"], 3)
        self.assertEqual(utilization["duplicate_attempts_collapsed"], 2)
        self.assertEqual(utilization["window_dispatch_ids"],
                         ["d1", "d2", "d3"])
        self.assertEqual(result["roster_drift_alerts"], [])
        hits = {
            (row["pool"], row["model"]): row["hits"]
            for row in utilization["hits_by_model"]
        }
        self.assertEqual(hits[("pool-cheap", "model-cheap")], 1)

    def test_project_and_anchor_filters_apply_to_telemetry(self):
        config = _owner_config(
            {"pool-cheap": ["model-cheap"]},
            model_credit_multipliers={"model-cheap": 0.0})
        diagnostics = {
            "filtered_candidates": [
                {"pool": "pool-cheap", "model": "model-cheap",
                 "reason": "tier_mismatch"}],
        }
        telemetry = [
            _dispatched("d1", project_id="proj-1", anchor_id="anchor-1"),
            _dispatched("d2", project_id="proj-1", anchor_id="anchor-1"),
            _dispatched("d3", project_id="proj-1", anchor_id="anchor-1"),
            _dispatched("d4", pool="pool-cheap", model="model-cheap",
                        project_id="proj-2", anchor_id="anchor-1"),
            _dispatched("d5", pool="pool-cheap", model="model-cheap",
                        project_id="proj-1", anchor_id="anchor-2"),
        ]
        result = audit_preferred_roster_skips(
            diagnostics, config, selected_profiles=[],
            recent_telemetry=telemetry,
            project_id="proj-1", anchor_id="anchor-1")
        utilization = result["utilization_window"]
        self.assertEqual(utilization["records_scanned"], 5)
        self.assertEqual(utilization["records_filtered_out"], 2)
        self.assertEqual(utilization["window_dispatches"], 3)
        self.assertEqual(len(result["roster_drift_alerts"]), 1)

    def test_disabled_drift_policy_still_reports_factual_skips(self):
        config = _owner_config(
            {"pool-cheap": ["model-cheap"]},
            model_credit_multipliers={"model-cheap": 0.0})
        diagnostics = {
            "filtered_candidates": [
                {"pool": "pool-cheap", "model": "model-cheap",
                 "reason": "tier_mismatch"}],
        }
        result = audit_preferred_roster_skips(
            diagnostics, config, selected_profiles=[],
            recent_telemetry=_three_other_dispatches(),
            drift_policy={"enabled": False})
        self.assertEqual(len(result["skipped_preferred_models"]), 1)
        self.assertEqual(
            result["skipped_preferred_models"][0]["reasons"],
            ["tier_mismatch"])
        self.assertEqual(result["roster_drift_alerts"], [])
        self.assertEqual(
            result["utilization_window"]["window_dispatches"], 3)


if __name__ == "__main__":
    unittest.main()
