"""Layer 6 governance helper: dynamic negative & missing-evidence self-proofs for INV-01..INV-22."""

from __future__ import annotations

from typing import Any

from synodx.policy.trace.trace_arch_invariants import (
    ALL_INVARIANT_IDS,
    evaluate_all_invariants,
    evaluate_single_invariant,
)
from synodx.policy.trace.trace_arch_invariants_core import STATUS_FAIL, STATUS_INDETERMINATE
from synodx.policy.trace.trace_event_contract import build_trace_event


def _e(seq: int, kind: str, payload: dict[str, Any], *, actor=None, ordinal: int = 1) -> dict[str, Any]:
    return build_trace_event(
        seq=seq, project_id="p", trace_id="t", run_id="r", logical_operation_id="op.1",
        attempt_ordinal=ordinal, kind=kind, source_kind="harness", policy_digest="1" * 64,
        actor=actor or {}, code_anchor_commit="a" * 40, payload=payload,
    )


def _t(events, *, complete: bool = True, viewer=None, req_viewer: bool = False) -> dict[str, Any]:
    return {
        "schema": "normalized-trace/1", "run_id": "r",
        "completeness_level": "replay_complete" if complete else "partial_ledger",
        "events": list(events), "meta": {"complete": complete},
        "viewer_outputs": viewer, "requires_viewer_audit": req_viewer,
    }


def _proof_cases_first_half() -> dict[str, tuple[dict, str, dict]]:
    return {
        "INV-01": (
            _t([_e(1, "review.governance_action", {"seat_class": "formal", "tainted_families": ["openai"]}, actor={"role_slot": "REVIEW-1", "origin_family": "openai"})]),
            "author_family_contamination",
            _t([_e(1, "review.governance_action", {"seat_class": "formal"}, actor={"role_slot": "REVIEW-1"})]),
        ),
        "INV-02": (
            _t([_e(1, "review.governance_action", {"review_scope": "major", "round": "r1", "required_seats": ["REVIEW-1"], "sibling_summaries_visible": True}, actor={"role_slot": "REVIEW-1"})]),
            "r1_blind_leak",
            _t([_e(1, "review.governance_action", {"review_scope": "major", "round": "r1", "required_seats": ["REVIEW-1"], "sibling_summaries_visible": False}, actor={"role_slot": "REVIEW-1"})], complete=False),
        ),
        "INV-03": (
            _t([_e(1, "task.lifecycle", {"mode": "observe", "pre_workspace_digest": "a", "post_workspace_digest": "b"})]),
            "observe_mode_mutation",
            _t([_e(1, "task.lifecycle", {"mode": "observe"})]),
        ),
        "INV-04": (
            _t([_e(1, "sandbox.mutation_and_verify", {"plan_gated": True, "declared_write_set": ["x.py"], "plan_approval_receipt": {"approved": True, "open_blocker_ids": [], "superseded": False, "code_anchor_commit": "a" * 40, "authorized_write_set": ["a.py"]}})]),
            "write_scope_exceeded",
            _t([_e(1, "sandbox.mutation_and_verify", {"plan_gated": True, "declared_write_set": ["a.py"]})]),
        ),
        "INV-05": (
            _t([_e(1, "routing.decision", {"disabled_pools": ["off"]}), _e(2, "model.invocation", {"ok": True}, actor={"pool": "off"})]),
            "disabled_pool_invoked",
            _t([_e(1, "routing.decision", {"disabled_pools": ["off"]})], complete=False),
        ),
        "INV-06": (
            _t([_e(1, "routing.decision", {"allow_paid": False, "selected_credit_multiplier": 1.5, "selected_cost_known": True})]),
            "paid_spillover_violation",
            _t([_e(1, "routing.decision", {"allow_paid": False})]),
        ),
        "INV-07": (
            _t([_e(1, "routing.decision", {"cascade_chain_id": "c", "tier_rank": 2}, ordinal=1), _e(2, "routing.decision", {"cascade_chain_id": "c", "tier_rank": 1}, ordinal=2)]),
            "non_monotonic_escalation",
            _t([_e(1, "routing.decision", {"cascade_chain_id": "c"})]),
        ),
        "INV-08": (
            _t([_e(1, "model.invocation", {"credit_multiplier": 0.0, "cost_status": "priced", "estimated_usd": 0.0})]),
            "fabricated_zero_cost",
            _t([_e(1, "model.invocation", {"ok": True})]),
        ),
        "INV-09": (
            _t([_e(1, "sandbox.mutation_and_verify", {"declared_write_set": ["a.py"], "mutated_paths": ["b.py"]})]),
            "writeset_escape",
            _t([_e(1, "sandbox.mutation_and_verify", {"mutated_paths": ["a.py"]})]),
        ),
        "INV-10": (
            _t([_e(1, "coordination.fence_and_handshake", {"fence_kind": "epoch_lease", "work_ref": "w", "epoch": 1, "reloaded_max_epoch": 2, "accepted": True, "mutated_after_decision": False})]),
            "stale_epoch_accepted",
            _t([_e(1, "coordination.fence_and_handshake", {"fence_kind": "epoch_lease", "work_ref": "w"})]),
        ),
        "INV-11": (
            _t([_e(1, "coordination.fence_and_handshake", {"fence_kind": "post_timeout_action", "qualified_stop_proven": False, "action_executed": True})]),
            "action_without_stop_proof",
            _t([_e(1, "coordination.fence_and_handshake", {"fence_kind": "post_timeout_action", "action_executed": True})]),
        ),
    }


def _proof_cases_second_half() -> dict[str, tuple[dict, str, dict]]:
    return {
        "INV-12": (
            _t([
                _e(1, "coordination.fence_and_handshake", {"fence_kind": "write_lock", "holder_id": "h1", "window_start_ns": 1, "window_end_ns": 10, "write_set": ["a.py"]}),
                _e(2, "coordination.fence_and_handshake", {"fence_kind": "write_lock", "holder_id": "h2", "window_start_ns": 5, "window_end_ns": 15, "write_set": ["a.py"]}),
            ]),
            "concurrent_write_lock_overlap",
            _t([_e(1, "coordination.fence_and_handshake", {"fence_kind": "write_lock", "holder_id": "h1"})]),
        ),
        "INV-13": (
            _t([_e(1, "tool.policy_decision", {"acp_session_id": "s", "readonly_session": True, "is_mutating": True, "decision": "allow_once"})]),
            "acp_readonly_violation",
            _t([_e(1, "tool.policy_decision", {"acp_session_id": "s", "readonly_session": True, "is_mutating": True})]),
        ),
        "INV-14": (
            _t([_e(1, "context.compiled", {"prefix_epoch": "p", "compiled_prefix_sha256": "1"}), _e(2, "context.compiled", {"prefix_epoch": "p", "compiled_prefix_sha256": "2"})]),
            "prefix_cache_sha_drift",
            _t([_e(1, "context.compiled", {"prefix_epoch": "p"})]),
        ),
        "INV-15": (
            _t([_e(1, "model.invocation", {"expected_model_id": "m", "observed_model_id": "m", "raw_observed_model_present": False})]),
            "observed_model_fabricated",
            _t([_e(1, "model.invocation", {"expected_model_id": "m"})]),
        ),
        "INV-16": (
            _t([_e(1, "trajectory.annotation", {"annotation_kind": "three_way_reconcile", "invocation_keys": [["d", "1", 1]], "telemetry_keys": [["d", "1", 1]], "budget_keys": [["d", "1", 1], ["d", "1", 1]]})]),
            "duplicate_charge_detected",
            _t([_e(1, "trajectory.annotation", {"annotation_kind": "three_way_reconcile", "invocation_keys": [["d", "1", 1]], "telemetry_keys": [["d", "1", 1]], "budget_keys": [["d", "1", 1]]})], complete=False),
        ),
        "INV-17": (
            _t([], viewer={"x": "sk-1234567890abcdef"}, req_viewer=True),
            "viewer_redaction_leak",
            _t([], viewer=None, req_viewer=True),
        ),
        "INV-18": (
            _t([_e(1, "trajectory.annotation", {"annotation_kind": "lifecycle_exit_snapshot", "eligible_ids": ["b1"], "protected_ids": [], "open_blocker_ids": ["b1"], "hold_ids": []})]),
            "blocker_or_hold_evicted",
            _t([_e(1, "trajectory.annotation", {"annotation_kind": "lifecycle_exit_snapshot", "eligible_ids": []})]),
        ),
        "INV-19": (
            _t([_e(1, "review.governance_action", {"lineage_chain_id": "c", "stall_rounds": 3, "stall_threshold": 3, "stall_breaker_tripped": False})]),
            "review_stall_breaker_bypassed",
            _t([_e(1, "review.governance_action", {"lineage_chain_id": "c"})]),
        ),
        "INV-20": (
            _t([_e(1, "review.governance_action", {"seat_class": "supervision", "formal_vote_weight": 1})]),
            "non_formal_vote_counted",
            _t([_e(1, "review.governance_action", {"seat_class": "supervision"})]),
        ),
        "INV-21": (
            _t([_e(1, "context.compiled", {"provenance_audit": {"ok": False, "violations": [{"slot": "t"}]}, "dual_compile_equal": True})]),
            "dynamic_slot_contamination",
            _t([_e(1, "context.compiled", {"provenance_audit": {"ok": True}})]),
        ),
        "INV-22": (
            _t([_e(1, "context.compiled", {"total_bytes": 500, "max_bytes": 100})]),
            "context_budget_overflow",
            _t([_e(1, "context.compiled", {"max_bytes": 100})]),
        ),
    }


def run_layer_c_dynamic_invariant_proofs() -> dict[str, Any]:
    """Layer C: dynamically prove all 22 invariants fire exact violation codes, INDETERMINATE, and FAIL>INDET."""
    cases = {**_proof_cases_first_half(), **_proof_cases_second_half()}
    violations: list[dict[str, Any]] = []
    for inv_id in ALL_INVARIANT_IDS:
        if inv_id not in cases:
            violations.append({"code": "missing_invariant_self_proof", "invariant_id": inv_id})
            continue
        neg_trace, expected_code, indet_trace = cases[inv_id]
        neg_res = evaluate_single_invariant(inv_id, neg_trace)
        if neg_res["status"] != STATUS_FAIL or neg_res["violation_code"] != expected_code:
            violations.append({
                "code": "invariant_negative_proof_failed", "invariant_id": inv_id,
                "expected": expected_code, "actual": neg_res,
            })
        ind_res = evaluate_single_invariant(inv_id, indet_trace)
        if ind_res["status"] != STATUS_INDETERMINATE:
            violations.append({
                "code": "invariant_indeterminate_proof_failed", "invariant_id": inv_id,
                "actual": ind_res,
            })
    # Verify FAIL > INDETERMINATE non-masking
    mixed = _t(
        [_e(1, "task.lifecycle", {"mode": "observe", "pre_workspace_digest": "a", "post_workspace_digest": "b"})],
        viewer=None, req_viewer=True,
    )
    agg = evaluate_all_invariants(mixed, required_invariants=("INV-03", "INV-17"))
    if agg["overall_status"] != STATUS_FAIL or agg["ok"] is not False:
        violations.append({"code": "fail_masked_by_indeterminate", "actual": agg["overall_status"]})
    return {"ok": not violations, "checked_invariants": len(ALL_INVARIANT_IDS), "violations": violations}
