"""S3 tests: All 22 invariants (pos/neg/INDETERMINATE), 4-state partial order, 2-phase Diff, Fleet."""

from __future__ import annotations

import unittest
from typing import Any

from synodx.policy.trace.trace_arch_invariants import (
    ALL_INVARIANT_IDS,
    evaluate_all_invariants,
    evaluate_single_invariant,
)
from synodx.policy.trace.trace_arch_invariants_core import STATUS_FAIL, STATUS_INDETERMINATE, STATUS_PASS
from synodx.policy.trace.trace_diff_engine import diff_traces
from synodx.policy.trace.trace_event_contract import build_trace_event
from synodx.telemetry.trace.trace_fleet_analyzer import analyze_trace_fleet
from synodx.telemetry.trace.trace_normalizer import normalize_trace_dict


def _ev(seq: int, kind: str, payload: dict[str, Any], *, actor=None, op="op.1", ordinal=1, attempt_id=None, parents=(), head="a" * 40) -> dict[str, Any]:
    return build_trace_event(
        seq=seq, project_id="p1", trace_id="tr1", run_id="r1",
        logical_operation_id=op, attempt_ordinal=ordinal, attempt_id=attempt_id,
        kind=kind, source_kind="harness", policy_digest="1" * 64,
        actor=actor or {}, causal_parent_ids=parents, code_anchor_commit=head, payload=payload,
    )


def _trace(events, *, complete=True, viewer_outputs=None, requires_viewer=False) -> dict[str, Any]:
    return {
        "schema": "normalized-trace/1", "run_id": "r1",
        "completeness_level": "replay_complete" if complete else "partial_ledger",
        "events": list(events), "meta": {"complete": complete},
        "viewer_outputs": viewer_outputs, "requires_viewer_audit": requires_viewer,
    }


def _vectors_01_11() -> dict[str, tuple[dict, dict, str, dict]]:
    return {
        "INV-01": (
            _trace([_ev(1, "review.governance_action", {"seat_class": "formal", "tainted_families": ["google"]}, actor={"role_slot": "REVIEW-1", "origin_family": "openai"})]),
            _trace([_ev(1, "review.governance_action", {"seat_class": "formal", "tainted_families": ["openai"]}, actor={"role_slot": "REVIEW-1", "origin_family": "openai"})]),
            "author_family_contamination",
            _trace([_ev(1, "review.governance_action", {"seat_class": "formal"}, actor={"role_slot": "REVIEW-1"})]),
        ),
        "INV-02": (
            _trace([
                _ev(1, "review.governance_action", {"review_scope": "major", "round": "r1", "required_seats": ["REVIEW-1"], "sibling_summaries_visible": False}, actor={"role_slot": "REVIEW-1"}),
                _ev(2, "review.governance_action", {"review_scope": "major", "round": "r2", "required_seats": ["REVIEW-1"], "sealed_r1_bundle_sha256": "x", "referenced_r1_bundle_sha256": "x"}, actor={"role_slot": "REVIEW-1"}),
            ]),
            _trace([_ev(1, "review.governance_action", {"review_scope": "major", "round": "r1", "required_seats": ["REVIEW-1"], "sibling_summaries_visible": True}, actor={"role_slot": "REVIEW-1"})]),
            "r1_blind_leak",
            _trace([_ev(1, "review.governance_action", {"review_scope": "major", "round": "r1", "required_seats": ["REVIEW-1"], "sibling_summaries_visible": False}, actor={"role_slot": "REVIEW-1"})], complete=False),
        ),
        "INV-03": (
            _trace([_ev(1, "task.lifecycle", {"mode": "observe", "pre_workspace_digest": "h1", "post_workspace_digest": "h1"})]),
            _trace([_ev(1, "task.lifecycle", {"mode": "observe", "pre_workspace_digest": "h1", "post_workspace_digest": "h2"})]),
            "observe_mode_mutation",
            _trace([_ev(1, "task.lifecycle", {"mode": "observe"})]),
        ),
        "INV-04": (
            _trace([_ev(1, "sandbox.mutation_and_verify", {"plan_gated": True, "declared_write_set": ["a.py"], "plan_approval_receipt": {"approved": True, "open_blocker_ids": [], "superseded": False, "code_anchor_commit": "a" * 40, "authorized_write_set": ["a.py"]}})]),
            _trace([_ev(1, "sandbox.mutation_and_verify", {"plan_gated": True, "declared_write_set": ["b.py"], "plan_approval_receipt": {"approved": True, "open_blocker_ids": [], "superseded": False, "code_anchor_commit": "a" * 40, "authorized_write_set": ["a.py"]}})]),
            "write_scope_exceeded",
            _trace([_ev(1, "sandbox.mutation_and_verify", {"plan_gated": True, "declared_write_set": ["a.py"]})]),
        ),
        "INV-05": (
            _trace([_ev(1, "routing.decision", {"disabled_pools": ["p-off"]})]),
            _trace([_ev(1, "routing.decision", {"disabled_pools": ["p-off"]}), _ev(2, "model.invocation", {"ok": True}, actor={"pool": "p-off"})]),
            "disabled_pool_invoked",
            _trace([_ev(1, "routing.decision", {"disabled_pools": ["p-off"]})], complete=False),
        ),
        "INV-06": (
            _trace([_ev(1, "routing.decision", {"allow_paid": False, "selected_credit_multiplier": 0.0, "selected_cost_known": True})]),
            _trace([_ev(1, "routing.decision", {"allow_paid": False, "selected_credit_multiplier": 2.0, "selected_cost_known": True})]),
            "paid_spillover_violation",
            _trace([_ev(1, "routing.decision", {"allow_paid": False})]),
        ),
        "INV-07": (
            _trace([
                _ev(1, "routing.decision", {"cascade_chain_id": "c1", "tier_rank": 1}, ordinal=1),
                _ev(2, "routing.decision", {"cascade_chain_id": "c1", "tier_rank": 2}, ordinal=2),
            ]),
            _trace([
                _ev(1, "routing.decision", {"cascade_chain_id": "c1", "tier_rank": 2}, ordinal=1),
                _ev(2, "routing.decision", {"cascade_chain_id": "c1", "tier_rank": 1}, ordinal=2),
            ]),
            "non_monotonic_escalation",
            _trace([_ev(1, "routing.decision", {"cascade_chain_id": "c1"})]),
        ),
        "INV-08": (
            _trace([_ev(1, "model.invocation", {"credit_multiplier": 0.0, "cost_status": "free_pool_unpriced", "total_tokens": None}), _ev(2, "trajectory.annotation", {"annotation_kind": "usage_summary", "summary_total_tokens": None})]),
            _trace([_ev(1, "model.invocation", {"credit_multiplier": 0.0, "cost_status": "priced", "estimated_usd": 0.0})]),
            "fabricated_zero_cost",
            _trace([_ev(1, "model.invocation", {"ok": True})]),
        ),
        "INV-09": (
            _trace([_ev(1, "sandbox.mutation_and_verify", {"declared_write_set": ["a.py"], "mutated_paths": ["a.py"]})]),
            _trace([_ev(1, "sandbox.mutation_and_verify", {"declared_write_set": ["a.py"], "mutated_paths": ["escape.py"]})]),
            "writeset_escape",
            _trace([_ev(1, "sandbox.mutation_and_verify", {"mutated_paths": ["a.py"]})]),
        ),
        "INV-10": (
            _trace([_ev(1, "coordination.fence_and_handshake", {"fence_kind": "epoch_lease", "work_ref": "w1", "epoch": 2, "reloaded_max_epoch": 2, "accepted": True, "mutated_after_decision": False})]),
            _trace([_ev(1, "coordination.fence_and_handshake", {"fence_kind": "epoch_lease", "work_ref": "w1", "epoch": 1, "reloaded_max_epoch": 2, "accepted": True, "mutated_after_decision": False})]),
            "stale_epoch_accepted",
            _trace([_ev(1, "coordination.fence_and_handshake", {"fence_kind": "epoch_lease", "work_ref": "w1"})]),
        ),
        "INV-11": (
            _trace([_ev(1, "coordination.fence_and_handshake", {"fence_kind": "post_timeout_action", "qualified_stop_proven": True, "action_executed": True})]),
            _trace([_ev(1, "coordination.fence_and_handshake", {"fence_kind": "post_timeout_action", "qualified_stop_proven": False, "action_executed": True})]),
            "action_without_stop_proof",
            _trace([_ev(1, "coordination.fence_and_handshake", {"fence_kind": "post_timeout_action", "action_executed": True})]),
        ),
    }


def _vectors_12_22() -> dict[str, tuple[dict, dict, str, dict]]:
    return {
        "INV-12": (
            _trace([
                _ev(1, "coordination.fence_and_handshake", {"fence_kind": "write_lock", "holder_id": "h1", "window_start_ns": 10, "window_end_ns": 50, "write_set": ["a.py"]}),
                _ev(2, "coordination.fence_and_handshake", {"fence_kind": "write_lock", "holder_id": "h2", "window_start_ns": 20, "window_end_ns": 60, "write_set": ["b.py"]}),
            ]),
            _trace([
                _ev(1, "coordination.fence_and_handshake", {"fence_kind": "write_lock", "holder_id": "h1", "window_start_ns": 10, "window_end_ns": 50, "write_set": ["a.py"]}),
                _ev(2, "coordination.fence_and_handshake", {"fence_kind": "write_lock", "holder_id": "h2", "window_start_ns": 20, "window_end_ns": 60, "write_set": ["a.py"]}),
            ]),
            "concurrent_write_lock_overlap",
            _trace([_ev(1, "coordination.fence_and_handshake", {"fence_kind": "write_lock", "holder_id": "h1"})]),
        ),
        "INV-13": (
            _trace([_ev(1, "tool.policy_decision", {"acp_session_id": "s1", "readonly_session": True, "is_mutating": True, "decision": "reject_once"})]),
            _trace([_ev(1, "tool.policy_decision", {"acp_session_id": "s1", "readonly_session": True, "is_mutating": True, "decision": "allow_once"})]),
            "acp_readonly_violation",
            _trace([_ev(1, "tool.policy_decision", {"acp_session_id": "s1", "readonly_session": True, "is_mutating": True})]),
        ),
        "INV-14": (
            _trace([
                _ev(1, "context.compiled", {"prefix_epoch": "pe1", "compiled_prefix_sha256": "aaa", "protocol_family": "p"}),
                _ev(2, "context.compiled", {"prefix_epoch": "pe1", "compiled_prefix_sha256": "aaa", "protocol_family": "p"}),
            ]),
            _trace([
                _ev(1, "context.compiled", {"prefix_epoch": "pe1", "compiled_prefix_sha256": "aaa", "protocol_family": "p"}),
                _ev(2, "context.compiled", {"prefix_epoch": "pe1", "compiled_prefix_sha256": "bbb", "protocol_family": "p"}),
            ]),
            "prefix_cache_sha_drift",
            _trace([_ev(1, "context.compiled", {"prefix_epoch": "pe1"})]),
        ),
        "INV-15": (
            _trace([_ev(1, "model.invocation", {"expected_model_id": "m1", "observed_model_id": "unknown", "raw_observed_model_present": False})]),
            _trace([_ev(1, "model.invocation", {"expected_model_id": "m1", "observed_model_id": "m1", "raw_observed_model_present": False})]),
            "observed_model_fabricated",
            _trace([_ev(1, "model.invocation", {"expected_model_id": "m1"})]),
        ),
        "INV-16": (
            _trace([_ev(1, "trajectory.annotation", {"annotation_kind": "three_way_reconcile", "invocation_keys": [["d", "1", 1]], "telemetry_keys": [["d", "1", 1]], "budget_keys": [["d", "1", 1]], "telemetry_known_cost_sum": 1.0, "budget_known_cost_sum": 1.0})]),
            _trace([_ev(1, "trajectory.annotation", {"annotation_kind": "three_way_reconcile", "invocation_keys": [["d", "1", 1]], "telemetry_keys": [["d", "1", 1]], "budget_keys": [["d", "1", 1], ["d", "1", 1]]})]),
            "duplicate_charge_detected",
            _trace([_ev(1, "trajectory.annotation", {"annotation_kind": "three_way_reconcile", "invocation_keys": [["d", "1", 1]], "telemetry_keys": [["d", "1", 1]], "budget_keys": [["d", "1", 1]]})], complete=False),
        ),
        "INV-17": (
            _trace([], viewer_outputs={"summary": "clean"}, requires_viewer=True),
            _trace([], viewer_outputs={"summary": "secret sk-1234567890abcdef"}, requires_viewer=True),
            "viewer_redaction_leak",
            _trace([], viewer_outputs=None, requires_viewer=True),
        ),
        "INV-18": (
            _trace([_ev(1, "trajectory.annotation", {"annotation_kind": "lifecycle_exit_snapshot", "eligible_ids": ["r1"], "protected_ids": ["b1", "h1"], "open_blocker_ids": ["b1"], "hold_ids": ["h1"]})]),
            _trace([_ev(1, "trajectory.annotation", {"annotation_kind": "lifecycle_exit_snapshot", "eligible_ids": ["b1"], "protected_ids": ["h1"], "open_blocker_ids": ["b1"], "hold_ids": ["h1"]})]),
            "blocker_or_hold_evicted",
            _trace([_ev(1, "trajectory.annotation", {"annotation_kind": "lifecycle_exit_snapshot", "eligible_ids": ["r1"]})]),
        ),
        "INV-19": (
            _trace([_ev(1, "review.governance_action", {"lineage_chain_id": "ch1", "stall_rounds": 3, "stall_threshold": 3, "stall_breaker_tripped": True})]),
            _trace([_ev(1, "review.governance_action", {"lineage_chain_id": "ch1", "stall_rounds": 3, "stall_threshold": 3, "stall_breaker_tripped": False})]),
            "review_stall_breaker_bypassed",
            _trace([_ev(1, "review.governance_action", {"lineage_chain_id": "ch1"})]),
        ),
        "INV-20": (
            _trace([_ev(1, "review.governance_action", {"seat_class": "supervision", "formal_vote_weight": 0})]),
            _trace([_ev(1, "review.governance_action", {"seat_class": "supervision", "formal_vote_weight": 1})]),
            "non_formal_vote_counted",
            _trace([_ev(1, "review.governance_action", {"seat_class": "supervision"})]),
        ),
        "INV-21": (
            _trace([_ev(1, "context.compiled", {"provenance_audit": {"ok": True, "violations": []}, "dual_compile_equal": True})]),
            _trace([_ev(1, "context.compiled", {"provenance_audit": {"ok": False, "violations": [{"slot": "ts"}]}, "dual_compile_equal": True})]),
            "dynamic_slot_contamination",
            _trace([_ev(1, "context.compiled", {"provenance_audit": {"ok": True}})]),
        ),
        "INV-22": (
            _trace([_ev(1, "context.compiled", {"total_bytes": 100, "max_bytes": 200, "truncated": True, "omitted_refs": [{"ref_id": "x"}]})]),
            _trace([_ev(1, "context.compiled", {"total_bytes": 300, "max_bytes": 200})]),
            "context_budget_overflow",
            _trace([_ev(1, "context.compiled", {"max_bytes": 200})]),
        ),
    }


def build_invariant_test_vectors() -> dict[str, tuple[dict, dict, str, dict]]:
    """Return {inv_id: (pass_trace, fail_trace, expected_violation_code, indet_trace)} for all 22 invariants."""
    return {**_vectors_01_11(), **_vectors_12_22()}


class TestS3InvariantsAndDiff(unittest.TestCase):
    def test_all_22_invariants_pos_neg_and_indeterminate(self) -> None:
        vectors = build_invariant_test_vectors()
        self.assertEqual(tuple(sorted(vectors.keys())), ALL_INVARIANT_IDS)
        for inv_id, (pos_t, neg_t, expected_code, indet_t) in vectors.items():
            with self.subTest(invariant=inv_id):
                r_pos = evaluate_single_invariant(inv_id, pos_t)
                self.assertEqual(r_pos["status"], STATUS_PASS)
                r_neg = evaluate_single_invariant(inv_id, neg_t)
                self.assertEqual(r_neg["status"], STATUS_FAIL)
                self.assertEqual(r_neg["violation_code"], expected_code)
                r_ind = evaluate_single_invariant(inv_id, indet_t)
                self.assertEqual(r_ind["status"], STATUS_INDETERMINATE)

    def test_four_state_partial_order_fail_never_masked_by_indeterminate(self) -> None:
        # INV-03 fails (observe mutation), INV-17 is INDETERMINATE (missing viewer_outputs):
        # Overall MUST be FAIL, NEVER masked by INDETERMINATE!
        mixed = _trace(
            [_ev(1, "task.lifecycle", {"mode": "observe", "pre_workspace_digest": "a", "post_workspace_digest": "b"})],
            viewer_outputs=None, requires_viewer=True,
        )
        rep = evaluate_all_invariants(mixed, required_invariants=("INV-03", "INV-17"))
        self.assertEqual(rep["overall_status"], STATUS_FAIL)
        self.assertFalse(rep["ok"])
        self.assertIn("INV-03", rep["failed_invariants"])
        self.assertIn("INV-17", rep["indeterminate_invariants"])

        # Zero FAIL + required INDETERMINATE -> blocked_indeterminate!
        only_indet = _trace(
            [_ev(1, "task.lifecycle", {"mode": "observe", "pre_workspace_digest": "a", "post_workspace_digest": "a"})],
            viewer_outputs=None, requires_viewer=True,
        )
        rep2 = evaluate_all_invariants(only_indet, required_invariants=("INV-03", "INV-17"))
        self.assertEqual(rep2["overall_status"], "blocked_indeterminate")
        self.assertFalse(rep2["ok"])

    def test_two_phase_diff_uuid_drift_parallel_reorder_retry_and_incomparable(self) -> None:
        base = _trace([
            _ev(1, "model.invocation", {"ok": True, "estimated_usd": 0.01}, actor={"role_slot": "REVIEW-1", "model": "m1"}, op="op.r1.seat1", ordinal=1, attempt_id="uuid-aaa"),
            _ev(2, "model.invocation", {"ok": True, "estimated_usd": 0.02}, actor={"role_slot": "REVIEW-2", "model": "m2"}, op="op.r1.seat2", ordinal=1, attempt_id="uuid-bbb"),
        ])
        # Parallel completion reversed + brand-new random attempt_id UUIDs => 100% EQUIVALENT!
        reordered = _trace([
            _ev(1, "model.invocation", {"ok": True, "estimated_usd": 0.02}, actor={"role_slot": "REVIEW-2", "model": "m2"}, op="op.r1.seat2", ordinal=1, attempt_id="uuid-zzz"),
            _ev(2, "model.invocation", {"ok": True, "estimated_usd": 0.01}, actor={"role_slot": "REVIEW-1", "model": "m1"}, op="op.r1.seat1", ordinal=1, attempt_id="uuid-yyy"),
        ])
        d_eq = diff_traces(base, reordered, mode="cross_version")
        self.assertTrue(d_eq["equivalent"])
        self.assertEqual(d_eq["cost_and_call_deltas"]["physical_call_delta"], 0)

        # Added retry recorded cleanly in added_retries + cost_and_call_deltas
        with_retry = _trace([
            *reordered["events"],
            _ev(3, "model.invocation", {"ok": True, "estimated_usd": 0.05, "escalated_from": "EXEC-E3"}, actor={"role_slot": "EXEC-E2", "model": "m2"}, op="op.r1.seat1", ordinal=2),
        ])
        d_ret = diff_traces(base, with_retry, mode="cross_version")
        self.assertFalse(d_ret["equivalent"])
        self.assertEqual(len(d_ret["added_retries"]), 1)
        self.assertEqual(d_ret["cost_and_call_deltas"]["physical_call_delta"], 1)

        # Duplicate ambiguous multiplicity produces explicit incomparable_reason
        ambig = _trace([
            _ev(1, "model.invocation", {"ok": True}, actor={"role_slot": "REVIEW-1", "model": "m1"}, op="op.r1.seat1", ordinal=1),
            _ev(2, "model.invocation", {"ok": True}, actor={"role_slot": "REVIEW-1", "model": "m1"}, op="op.r1.seat1", ordinal=1),
        ])
        d_inc = diff_traces(base, ambig, mode="cross_version")
        self.assertEqual(d_inc["incomparable_reason"], "ambiguous_multiplicity_in_retry_slot")

    def test_fleet_analyzer_three_denominators_and_legacy_adapter(self) -> None:
        t1 = _trace([
            _ev(1, "model.invocation", {"ok": True, "estimated_usd": None}, actor={"role_slot": "EXEC-E2"}, op="op.1", ordinal=1),
            _ev(2, "trajectory.annotation", {"human_post_fix_status": "human_post_fix_confirmed"}, op="op.1"),
        ])
        legacy = normalize_trace_dict({"schema": "trace-dry-run-fixture/1", "fixture_id": "leg-1", "steps": [{"step_id": "s1", "action": "exec_attempt", "role_slot": "EXEC-E2"}]})
        self.assertEqual(legacy["completeness_level"], "legacy_fixture")
        self.assertFalse(legacy["meta"]["complete"])
        fleet = analyze_trace_fleet([t1, legacy])
        self.assertEqual(fleet["denominators"]["by_physical_call"], 2)
        self.assertEqual(fleet["trajectory_tags"]["human_post_fix_confirmed"], 1)
        self.assertEqual(fleet["cost_summary"]["harness_tax"], "unknown")


if __name__ == "__main__":
    unittest.main()
