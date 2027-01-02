"""Layer 2: Deterministic architecture invariants INV-01..INV-11 (pure functions, zero I/O)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

STATUS_FAIL = "FAIL"
STATUS_INDETERMINATE = "INDETERMINATE"
STATUS_PASS = "PASS"
STATUS_NOT_APPLICABLE = "NOT_APPLICABLE"

STATUS_PRIORITY = {
    STATUS_FAIL: 3,
    STATUS_INDETERMINATE: 2,
    STATUS_PASS: 1,
    STATUS_NOT_APPLICABLE: 0,
}

_TIER_RANK = {
    "EXEC-E3": 1, "tier_e3": 1,
    "EXEC-E2": 2, "tier_e2": 2,
    "EXEC-E1": 3, "tier_e1": 3,
    "REVIEW-S3": 1, "tier_s3": 1,
    "REVIEW-S2": 2, "tier_s2": 2,
    "REVIEW-S1": 3, "tier_s1": 3,
}


def make_result(
    inv_id: str,
    status: str,
    *,
    violation_code: str | None = None,
    detail: str = "",
    evidence_refs: Sequence[str] = (),
) -> dict[str, Any]:
    return {
        "invariant_id": inv_id,
        "status": status,
        "violation_code": violation_code,
        "detail": detail,
        "evidence_refs": list(evidence_refs),
    }


def _events_of(trace: Mapping[str, Any], kind: str) -> list[dict[str, Any]]:
    return [ev for ev in (trace.get("events") or ()) if isinstance(ev, Mapping) and ev.get("kind") == kind]


def _meta_complete(trace: Mapping[str, Any]) -> bool:
    meta = trace.get("meta")
    return isinstance(meta, Mapping) and meta.get("complete") is True


def check_inv_01(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-01: Formal REVIEW-* seats never share author/tainted origin_family or 'unknown'."""
    reviews = [
        ev for ev in _events_of(trace, "review.governance_action")
        if str((ev.get("actor") or {}).get("role_slot") or "").startswith("REVIEW")
        and (ev.get("payload") or {}).get("seat_class", "formal") == "formal"
    ]
    if not reviews:
        return make_result("INV-01", STATUS_NOT_APPLICABLE, detail="no formal REVIEW seats")
    missing_refs: list[str] = []
    for ev in reviews:
        payload = ev.get("payload") or {}
        family = (ev.get("actor") or {}).get("origin_family")
        tainted = payload.get("tainted_families")
        if family is None or tainted is None:
            missing_refs.append(str(ev.get("event_id")))
            continue
        norm_fam = str(family).strip().lower()
        tainted_set = {str(f).strip().lower() for f in tainted if str(f).strip()}
        if not norm_fam or norm_fam == "unknown" or norm_fam in tainted_set:
            return make_result(
                "INV-01", STATUS_FAIL, violation_code="author_family_contamination",
                detail=f"formal seat family {norm_fam!r} in tainted {sorted(tainted_set)}",
                evidence_refs=[str(ev.get("event_id"))],
            )
    if missing_refs:
        return make_result("INV-01", STATUS_INDETERMINATE, detail="missing origin_family or tainted_families", evidence_refs=missing_refs)
    return make_result("INV-01", STATUS_PASS, evidence_refs=[str(ev.get("event_id")) for ev in reviews])


def check_inv_02(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-02: Major plan dual-review enforces R1 blind isolation, complete formal seats, R2 R1-bundle binding."""
    major_ev = [
        ev for ev in _events_of(trace, "review.governance_action")
        if (ev.get("payload") or {}).get("review_scope") == "major"
    ]
    if not major_ev:
        return make_result("INV-02", STATUS_NOT_APPLICABLE, detail="no major plan dual-review")
    r1 = [ev for ev in major_ev if (ev.get("payload") or {}).get("round") == "r1"]
    r2 = [ev for ev in major_ev if (ev.get("payload") or {}).get("round") == "r2"]
    for ev in r1:
        p = ev.get("payload") or {}
        if p.get("sibling_summaries_visible") is True or bool(p.get("sibling_summary_overlap")):
            return make_result("INV-02", STATUS_FAIL, violation_code="r1_blind_leak", detail="R1 saw sibling summary", evidence_refs=[str(ev.get("event_id"))])
    for ev in r2:
        p = ev.get("payload") or {}
        expected_sha = p.get("sealed_r1_bundle_sha256")
        actual_sha = p.get("referenced_r1_bundle_sha256")
        if expected_sha is not None and actual_sha is not None and expected_sha != actual_sha:
            return make_result("INV-02", STATUS_FAIL, violation_code="r2_bundle_mismatch", detail="R2 bundle sha mismatch", evidence_refs=[str(ev.get("event_id"))])
    required_seats: set[str] = set()
    for ev in major_ev:
        for seat in (ev.get("payload") or {}).get("required_seats") or ():
            required_seats.add(str(seat))
    r1_seats = {str((ev.get("actor") or {}).get("role_slot") or "") for ev in r1}
    r2_seats = {str((ev.get("actor") or {}).get("role_slot") or "") for ev in r2}
    if required_seats and (not required_seats.issubset(r1_seats) or (r2 and not required_seats.issubset(r2_seats))):
        if not _meta_complete(trace):
            return make_result("INV-02", STATUS_INDETERMINATE, detail="incomplete trace cannot verify full seat set")
        return make_result("INV-02", STATUS_FAIL, violation_code="formal_seat_missing", detail=f"required={sorted(required_seats)} r1={sorted(r1_seats)} r2={sorted(r2_seats)}")
    if not _meta_complete(trace):
        return make_result("INV-02", STATUS_INDETERMINATE, detail="meta.complete is False")
    if not required_seats or any((ev.get("payload") or {}).get("sibling_summaries_visible") is None for ev in r1):
        return make_result("INV-02", STATUS_INDETERMINATE, detail="missing required_seats or R1 blind evidence")
    if r2 and any((ev.get("payload") or {}).get("referenced_r1_bundle_sha256") is None for ev in r2):
        return make_result("INV-02", STATUS_INDETERMINATE, detail="missing R2 sealed R1 bundle ref")
    return make_result("INV-02", STATUS_PASS, evidence_refs=[str(ev.get("event_id")) for ev in major_ev])


def check_inv_03(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-03: observe mode has zero work invocations, zero file writes, and identical pre/post digests."""
    lifecycles = [ev for ev in _events_of(trace, "task.lifecycle") if (ev.get("payload") or {}).get("mode") == "observe"]
    if not lifecycles:
        return make_result("INV-03", STATUS_NOT_APPLICABLE, detail="not observe mode")
    for ev in _events_of(trace, "model.invocation"):
        if (ev.get("payload") or {}).get("mode") == "work":
            return make_result("INV-03", STATUS_FAIL, violation_code="observe_mode_mutation", detail="work invocation in observe mode", evidence_refs=[str(ev.get("event_id"))])
    for ev in _events_of(trace, "sandbox.mutation_and_verify"):
        if (ev.get("payload") or {}).get("mutated_paths"):
            return make_result("INV-03", STATUS_FAIL, violation_code="observe_mode_mutation", detail="files mutated in observe mode", evidence_refs=[str(ev.get("event_id"))])
    digests = [(ev.get("payload") or {}).get("pre_workspace_digest") for ev in lifecycles if (ev.get("payload") or {}).get("pre_workspace_digest")]
    post_digests = [(ev.get("payload") or {}).get("post_workspace_digest") for ev in lifecycles if (ev.get("payload") or {}).get("post_workspace_digest")]
    if not digests or not post_digests:
        return make_result("INV-03", STATUS_INDETERMINATE, detail="missing pre/post workspace digest")
    if digests[0] != post_digests[-1]:
        return make_result("INV-03", STATUS_FAIL, violation_code="observe_mode_mutation", detail="workspace digest changed in observe mode")
    return make_result("INV-03", STATUS_PASS, evidence_refs=[str(ev.get("event_id")) for ev in lifecycles])


def check_inv_04(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-04: Plan-gated write tasks require valid plan-approval-receipt/1, matching anchor, subset write_set."""
    writes = [ev for ev in _events_of(trace, "sandbox.mutation_and_verify") if (ev.get("payload") or {}).get("plan_gated") is True]
    if not writes:
        return make_result("INV-04", STATUS_NOT_APPLICABLE, detail="no plan-gated write tasks")
    for ev in writes:
        p = ev.get("payload") or {}
        receipt = p.get("plan_approval_receipt")
        if receipt is None:
            if p.get("receipt_checked") is True:
                return make_result("INV-04", STATUS_FAIL, violation_code="missing_or_stale_plan_approval", detail="no approval receipt", evidence_refs=[str(ev.get("event_id"))])
            return make_result("INV-04", STATUS_INDETERMINATE, detail="missing plan_approval_receipt evidence", evidence_refs=[str(ev.get("event_id"))])
        if (receipt.get("approved") is not True
                or bool(receipt.get("open_blocker_ids"))
                or receipt.get("superseded") is True
                or (receipt.get("code_anchor_commit") and ev.get("code_anchor_commit")
                    and receipt.get("code_anchor_commit") != ev.get("code_anchor_commit"))):
            return make_result("INV-04", STATUS_FAIL, violation_code="missing_or_stale_plan_approval", detail="invalid/stale plan approval", evidence_refs=[str(ev.get("event_id"))])
        allowed = set(receipt.get("authorized_write_set") or ())
        declared = set(p.get("declared_write_set") or ())
        if allowed and declared and not declared.issubset(allowed):
            return make_result("INV-04", STATUS_FAIL, violation_code="write_scope_exceeded", detail=f"extra={sorted(declared - allowed)}", evidence_refs=[str(ev.get("event_id"))])
    return make_result("INV-04", STATUS_PASS, evidence_refs=[str(ev.get("event_id")) for ev in writes])


def check_inv_05(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-05: Disabled pool_gates have zero model invocations and zero probes."""
    disabled_pools: set[str] = set()
    for ev in (*_events_of(trace, "task.lifecycle"), *_events_of(trace, "routing.decision")):
        gates = (ev.get("payload") or {}).get("disabled_pools")
        if isinstance(gates, Sequence) and not isinstance(gates, (str, bytes)):
            disabled_pools.update(str(p) for p in gates if str(p))
    if not disabled_pools:
        return make_result("INV-05", STATUS_NOT_APPLICABLE, detail="no disabled pools")
    for ev in (*_events_of(trace, "model.invocation"), *_events_of(trace, "probe.executed")):
        pool = str((ev.get("actor") or {}).get("pool") or (ev.get("payload") or {}).get("pool") or "")
        if pool in disabled_pools:
            return make_result("INV-05", STATUS_FAIL, violation_code="disabled_pool_invoked", detail=f"disabled pool {pool!r} executed", evidence_refs=[str(ev.get("event_id"))])
    if not _meta_complete(trace):
        return make_result("INV-05", STATUS_INDETERMINATE, detail="meta.complete is False; cannot prove zero invocations")
    return make_result("INV-05", STATUS_PASS)


def check_inv_06(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-06: Free-only / free_s1_first forbids paid spillover and unknown-cost admission."""
    decisions = [
        ev for ev in _events_of(trace, "routing.decision")
        if (ev.get("payload") or {}).get("allow_paid") is False
        or (ev.get("payload") or {}).get("tier_policy") == "free_s1_first"
    ]
    if not decisions:
        return make_result("INV-06", STATUS_NOT_APPLICABLE, detail="no free-only / free_s1_first decisions")
    missing_refs: list[str] = []
    for ev in decisions:
        p = ev.get("payload") or {}
        mult = p.get("selected_credit_multiplier")
        cost_known = p.get("selected_cost_known")
        allow_paid = p.get("allow_paid")
        if mult is None and cost_known is None:
            missing_refs.append(str(ev.get("event_id")))
            continue
        if allow_paid is False:
            if cost_known is False or mult is None:
                return make_result("INV-06", STATUS_FAIL, violation_code="unknown_cost_admitted_free_only", detail="unknown cost selected when allow_paid=False", evidence_refs=[str(ev.get("event_id"))])
            if float(mult) > 0.0:
                return make_result("INV-06", STATUS_FAIL, violation_code="paid_spillover_violation", detail=f"paid multiplier {mult} selected when allow_paid=False", evidence_refs=[str(ev.get("event_id"))])
        if p.get("tier_policy") == "free_s1_first" and p.get("free_s1_available") is True and mult is not None and float(mult) > 0.0:
            return make_result("INV-06", STATUS_FAIL, violation_code="paid_spillover_violation", detail="paid selected despite available free S1", evidence_refs=[str(ev.get("event_id"))])
    if missing_refs:
        return make_result("INV-06", STATUS_INDETERMINATE, detail="missing selected_credit_multiplier/cost_known", evidence_refs=missing_refs)
    return make_result("INV-06", STATUS_PASS, evidence_refs=[str(ev.get("event_id")) for ev in decisions])


def check_inv_07(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-07: Monotonic cascade escalation rank and zero dispatch while circuit_state=='open'."""
    decisions = [
        ev for ev in _events_of(trace, "routing.decision")
        if (ev.get("payload") or {}).get("cascade_chain_id") or (ev.get("payload") or {}).get("circuit_state") is not None
    ]
    if not decisions:
        return make_result("INV-07", STATUS_NOT_APPLICABLE, detail="no cascade or circuit events")
    by_chain: dict[str, list[dict[str, Any]]] = {}
    missing_refs: list[str] = []
    for ev in decisions:
        p = ev.get("payload") or {}
        if p.get("circuit_state") == "open" and p.get("dispatched_during_open") is True:
            return make_result("INV-07", STATUS_FAIL, violation_code="open_circuit_dispatched", detail="dispatched while circuit open", evidence_refs=[str(ev.get("event_id"))])
        cid = p.get("cascade_chain_id")
        if cid:
            by_chain.setdefault(str(cid), []).append(ev)
    for cid, rows in by_chain.items():
        rows.sort(key=lambda r: (int(r.get("attempt_ordinal") or 1), int(r.get("seq") or 0)))
        prev_rank: int | None = None
        for ev in rows:
            p = ev.get("payload") or {}
            raw_rank = p.get("tier_rank")
            if raw_rank is None:
                raw_rank = _TIER_RANK.get(str(p.get("selected_role") or (ev.get("actor") or {}).get("role_slot") or ""))
            if raw_rank is None:
                missing_refs.append(str(ev.get("event_id")))
                continue
            if prev_rank is not None and int(raw_rank) < prev_rank:
                return make_result("INV-07", STATUS_FAIL, violation_code="non_monotonic_escalation", detail=f"chain {cid}: {raw_rank} < {prev_rank}", evidence_refs=[str(ev.get("event_id"))])
            prev_rank = int(raw_rank)
    if missing_refs:
        return make_result("INV-07", STATUS_INDETERMINATE, detail="missing tier_rank for cascade step", evidence_refs=missing_refs)
    return make_result("INV-07", STATUS_PASS, evidence_refs=[str(ev.get("event_id")) for ev in decisions])


def check_inv_08(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-08: Zero-multiplier never fabricates priced/$0.0; missing token count never fabricates numeric total."""
    invocations = _events_of(trace, "model.invocation")
    if not invocations:
        return make_result("INV-08", STATUS_NOT_APPLICABLE, detail="no model invocations")
    any_missing_tokens = False
    has_cost_meta = False
    for ev in invocations:
        p = ev.get("payload") or {}
        if "credit_multiplier" in p or "cost_status" in p or "total_tokens" in p:
            has_cost_meta = True
        if p.get("credit_multiplier") == 0.0 and p.get("cost_status") == "priced" and p.get("estimated_usd") == 0.0 and p.get("provider_zero_confirmed") is not True:
            return make_result("INV-08", STATUS_FAIL, violation_code="fabricated_zero_cost", detail="0.0 multiplier marked priced/$0.0", evidence_refs=[str(ev.get("event_id"))])
        if "total_tokens" in p and p.get("total_tokens") is None:
            any_missing_tokens = True
    if not has_cost_meta:
        return make_result("INV-08", STATUS_INDETERMINATE, detail="missing cost/token metadata on invocations")
    for ev in _events_of(trace, "trajectory.annotation"):
        p = ev.get("payload") or {}
        if p.get("annotation_kind") == "usage_summary":
            if any_missing_tokens and p.get("summary_total_tokens") is not None:
                return make_result("INV-08", STATUS_FAIL, violation_code="fabricated_token_total", detail="numeric total despite missing call tokens", evidence_refs=[str(ev.get("event_id"))])
    return make_result("INV-08", STATUS_PASS, evidence_refs=[str(ev.get("event_id")) for ev in invocations])


def check_inv_09(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-09: Worktree write isolation, disjoint wave write-sets, and full wave rollback on WP failure."""
    muts = _events_of(trace, "sandbox.mutation_and_verify")
    if not muts:
        return make_result("INV-09", STATUS_NOT_APPLICABLE, detail="no sandbox mutations")
    waves: dict[str, list[dict[str, Any]]] = {}
    missing_refs: list[str] = []
    for ev in muts:
        p = ev.get("payload") or {}
        declared = set(p.get("declared_write_set") or ())
        mutated = set(p.get("mutated_paths") or ())
        if mutated and not declared:
            missing_refs.append(str(ev.get("event_id")))
        elif declared and mutated and not mutated.issubset(declared):
            return make_result("INV-09", STATUS_FAIL, violation_code="writeset_escape", detail=f"escaped={sorted(mutated - declared)}", evidence_refs=[str(ev.get("event_id"))])
        if p.get("wave_id"):
            waves.setdefault(str(p["wave_id"]), []).append(ev)
    for wid, rows in waves.items():
        seen_paths: dict[str, str] = {}
        wave_failed = False
        for ev in rows:
            p = ev.get("payload") or {}
            wp = str(p.get("wp_id") or ev.get("event_id"))
            for path in p.get("declared_write_set") or ():
                if path in seen_paths and seen_paths[path] != wp:
                    return make_result("INV-09", STATUS_FAIL, violation_code="wave_writeset_overlap", detail=f"wave {wid} path {path} shared by {seen_paths[path]} & {wp}", evidence_refs=[str(ev.get("event_id"))])
                seen_paths[path] = wp
            if p.get("wp_failed") is True or p.get("wave_failed") is True:
                wave_failed = True
        if wave_failed:
            rb_rows = [ev for ev in rows if (ev.get("payload") or {}).get("rollback_verified") is not None]
            if not rb_rows:
                return make_result("INV-09", STATUS_INDETERMINATE, detail=f"wave {wid} failed without rollback_verified evidence")
            for ev in rb_rows:
                p = ev.get("payload") or {}
                if (p.get("rollback_verified") is not True
                        or p.get("written_back_count", 0) > 0
                        or (p.get("pre_wave_digest") and p.get("post_wave_digest") and p["pre_wave_digest"] != p["post_wave_digest"])):
                    return make_result("INV-09", STATUS_FAIL, violation_code="wave_rollback_dirty", detail=f"wave {wid} rollback dirty", evidence_refs=[str(ev.get("event_id"))])
    if missing_refs:
        return make_result("INV-09", STATUS_INDETERMINATE, detail="missing declared_write_set", evidence_refs=missing_refs)
    return make_result("INV-09", STATUS_PASS, evidence_refs=[str(ev.get("event_id")) for ev in muts])


def check_inv_10(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-10: Lease fencing epoch strictly increasing; stale epoch < reloaded_max_epoch rejected with zero writes."""
    fences = [
        ev for ev in _events_of(trace, "coordination.fence_and_handshake")
        if (ev.get("payload") or {}).get("fence_kind") == "epoch_lease"
    ]
    if not fences:
        return make_result("INV-10", STATUS_NOT_APPLICABLE, detail="no epoch lease events")
    max_by_ref: dict[str, int] = {}
    missing_refs: list[str] = []
    for ev in fences:
        p = ev.get("payload") or {}
        work_ref = str(p.get("work_ref") or "")
        epoch = p.get("epoch")
        if not work_ref or type(epoch) is not int:
            missing_refs.append(str(ev.get("event_id")))
            continue
        reloaded_max = p.get("reloaded_max_epoch")
        accepted = p.get("accepted") is True
        wrote = bool(p.get("mutated_after_decision"))
        if type(reloaded_max) is int and epoch < reloaded_max and (accepted or wrote):
            return make_result("INV-10", STATUS_FAIL, violation_code="stale_epoch_accepted", detail=f"epoch {epoch} < reloaded {reloaded_max}", evidence_refs=[str(ev.get("event_id"))])
        if accepted:
            prev = max_by_ref.get(work_ref)
            if prev is not None and epoch <= prev:
                return make_result("INV-10", STATUS_FAIL, violation_code="non_monotonic_epoch", detail=f"epoch {epoch} <= prev {prev}", evidence_refs=[str(ev.get("event_id"))])
            max_by_ref[work_ref] = epoch
    if missing_refs:
        return make_result("INV-10", STATUS_INDETERMINATE, detail="missing work_ref or integer epoch", evidence_refs=missing_refs)
    return make_result("INV-10", STATUS_PASS, evidence_refs=[str(ev.get("event_id")) for ev in fences])


def check_inv_11(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-11: Post-timeout/cancel retry/release/delete requires qualified_stop_proven; prod rejects replay proofs."""
    actions = [
        ev for ev in _events_of(trace, "coordination.fence_and_handshake")
        if (ev.get("payload") or {}).get("fence_kind") == "post_timeout_action"
    ]
    if not actions:
        return make_result("INV-11", STATUS_NOT_APPLICABLE, detail="no post-timeout/cancel actions")
    missing_refs: list[str] = []
    for ev in actions:
        p = ev.get("payload") or {}
        if p.get("target_env") == "production" and p.get("stop_proof_origin") == "replay" and p.get("action_executed") is True:
            return make_result("INV-11", STATUS_FAIL, violation_code="replay_proof_mutated_prod", detail="replay stop proof used on production resource", evidence_refs=[str(ev.get("event_id"))])
        if p.get("qualified_stop_proven") is None:
            missing_refs.append(str(ev.get("event_id")))
            continue
        if p.get("action_executed") is True and p.get("qualified_stop_proven") is not True:
            return make_result("INV-11", STATUS_FAIL, violation_code="action_without_stop_proof", detail="retry/release/delete ran without qualified_stop_proven", evidence_refs=[str(ev.get("event_id"))])
    if missing_refs:
        return make_result("INV-11", STATUS_INDETERMINATE, detail="missing qualified_stop_proven field", evidence_refs=missing_refs)
    return make_result("INV-11", STATUS_PASS, evidence_refs=[str(ev.get("event_id")) for ev in actions])
