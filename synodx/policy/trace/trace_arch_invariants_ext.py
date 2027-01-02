"""Layer 2: Deterministic architecture invariants INV-12..INV-22 (pure functions, zero I/O)."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from synodx.policy.trace.trace_arch_invariants_core import (
    STATUS_FAIL,
    STATUS_INDETERMINATE,
    STATUS_NOT_APPLICABLE,
    STATUS_PASS,
    _events_of,
    _meta_complete,
    make_result,
)

_VIEWER_SECRET_RE = re.compile(r"(?:sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{16,}|Bearer\s+[A-Za-z0-9._-]{12,}|<\s*/?\s*think\b)", re.IGNORECASE)
_VIEWER_HOST_PATH_RE = re.compile(r"(?:[A-Za-z]:\\Users\\|/(?:Users|home)/[^\s\"']+)", re.IGNORECASE)
_VIEWER_FORBIDDEN_KEYS = frozenset({"raw_pool", "raw_model", "pool_id", "model_id", "raw_detail"})


def check_inv_12(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-12: Overlapping active write locks / handshakes have disjoint write sets."""
    locks = [
        ev for ev in _events_of(trace, "coordination.fence_and_handshake")
        if (ev.get("payload") or {}).get("fence_kind") == "write_lock"
    ]
    if not locks:
        return make_result("INV-12", STATUS_NOT_APPLICABLE, detail="no write lock events")
    active_rows: list[tuple[str, int, int, set[str], str]] = []
    for ev in locks:
        p = ev.get("payload") or {}
        if p.get("granted") is False:
            continue
        start, end = p.get("window_start_ns"), p.get("window_end_ns")
        ws = p.get("write_set")
        if type(start) is not int or type(end) is not int or ws is None:
            return make_result("INV-12", STATUS_INDETERMINATE, detail="missing lock window or write_set", evidence_refs=[str(ev.get("event_id"))])
        active_rows.append((str(p.get("holder_id") or ""), start, end, {str(x) for x in ws}, str(ev.get("event_id"))))
    for i in range(len(active_rows)):
        h1, s1, e1, ws1, id1 = active_rows[i]
        for j in range(i + 1, len(active_rows)):
            h2, s2, e2, ws2, id2 = active_rows[j]
            if h1 != h2 and max(s1, s2) < min(e1, e2) and (ws1 & ws2):
                return make_result("INV-12", STATUS_FAIL, violation_code="concurrent_write_lock_overlap", detail=f"holders {h1}/{h2} overlap on {sorted(ws1 & ws2)}", evidence_refs=[id1, id2])
    return make_result("INV-12", STATUS_PASS, evidence_refs=[r[4] for r in active_rows])


def check_inv_13(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-13: ACP read-only session rejects mutating/sensitive/outside calls and blocks post-trip allows."""
    decisions = _events_of(trace, "tool.policy_decision")
    if not decisions:
        return make_result("INV-13", STATUS_NOT_APPLICABLE, detail="no tool policy decisions")
    tripped_sessions: set[str] = set()
    missing_refs: list[str] = []
    for ev in sorted(decisions, key=lambda r: int(r.get("seq") or 0)):
        p = ev.get("payload") or {}
        if p.get("readonly_session") is not True:
            continue
        outcome = p.get("decision")
        if outcome is None:
            missing_refs.append(str(ev.get("event_id")))
            continue
        sid = str(p.get("acp_session_id") or "default")
        if sid in tripped_sessions and str(outcome).startswith("allow"):
            return make_result("INV-13", STATUS_FAIL, violation_code="acp_post_trip_allow", detail=f"allow after breaker trip in {sid}", evidence_refs=[str(ev.get("event_id"))])
        if (p.get("is_mutating") is True or p.get("is_sensitive") is True or p.get("is_outside_workspace") is True):
            if outcome not in ("reject_once", "cancelled"):
                return make_result("INV-13", STATUS_FAIL, violation_code="acp_readonly_violation", detail=f"forbidden tool got {outcome!r}", evidence_refs=[str(ev.get("event_id"))])
        if p.get("breaker_tripped") is True or p.get("budget_exhausted") is True:
            tripped_sessions.add(sid)
    if missing_refs:
        return make_result("INV-13", STATUS_INDETERMINATE, detail="missing tool decision outcome", evidence_refs=missing_refs)
    return make_result("INV-13", STATUS_PASS, evidence_refs=[str(ev.get("event_id")) for ev in decisions])


def check_inv_14(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-14: Same (trace_id, prefix_epoch, protocol_family) multi-turn calls share 1 compiled_prefix_sha256."""
    compiled = _events_of(trace, "context.compiled")
    if not compiled:
        return make_result("INV-14", STATUS_NOT_APPLICABLE, detail="no context.compiled events")
    groups: dict[tuple[str, str, str], set[str]] = {}
    for ev in compiled:
        p = ev.get("payload") or {}
        pe = p.get("prefix_epoch")
        sha = p.get("compiled_prefix_sha256")
        if not pe or not sha:
            return make_result("INV-14", STATUS_INDETERMINATE, detail="missing prefix_epoch or compiled_prefix_sha256", evidence_refs=[str(ev.get("event_id"))])
        key = (str(ev.get("trace_id") or ""), str(pe), str(p.get("protocol_family") or "generic"))
        groups.setdefault(key, set()).add(str(sha))
    for key, shas in groups.items():
        if len(shas) > 1:
            return make_result("INV-14", STATUS_FAIL, violation_code="prefix_cache_sha_drift", detail=f"group {key} produced {len(shas)} distinct prefix hashes")
    return make_result("INV-14", STATUS_PASS, evidence_refs=[str(ev.get("event_id")) for ev in compiled])


def check_inv_15(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-15: Missing observed model stays 'unknown'; expected/observed mismatch rejected and invalidated."""
    invocations = _events_of(trace, "model.invocation")
    if not invocations:
        return make_result("INV-15", STATUS_NOT_APPLICABLE, detail="no model invocations")
    missing_refs: list[str] = []
    for ev in invocations:
        p = ev.get("payload") or {}
        if "observed_model_id" not in p:
            missing_refs.append(str(ev.get("event_id")))
            continue
        raw_obs = p.get("raw_observed_model_present")
        obs = str(p.get("observed_model_id") or "")
        expected = str(p.get("expected_model_id") or (ev.get("actor") or {}).get("model") or "")
        if raw_obs is False and obs != "unknown":
            return make_result("INV-15", STATUS_FAIL, violation_code="observed_model_fabricated", detail=f"fabricated observed_model_id {obs!r}", evidence_refs=[str(ev.get("event_id"))])
        if expected and obs and obs != "unknown" and obs != expected:
            if p.get("mismatch_accepted") is True or p.get("evidence_invalidated") is not True:
                return make_result("INV-15", STATUS_FAIL, violation_code="model_mismatch_accepted", detail=f"expected {expected!r} != observed {obs!r}", evidence_refs=[str(ev.get("event_id"))])
    if missing_refs:
        return make_result("INV-15", STATUS_INDETERMINATE, detail="missing observed_model_id", evidence_refs=missing_refs)
    return make_result("INV-15", STATUS_PASS, evidence_refs=[str(ev.get("event_id")) for ev in invocations])


def check_inv_16(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-16: 3-way reconciliation across invocation, telemetry, and budget ledgers (requires meta.complete)."""
    rec_events = [
        ev for ev in _events_of(trace, "trajectory.annotation")
        if (ev.get("payload") or {}).get("annotation_kind") == "three_way_reconcile"
    ]
    if not rec_events:
        return make_result("INV-16", STATUS_NOT_APPLICABLE, detail="no three-way reconcile snapshot")
    for ev in rec_events:
        p = ev.get("payload") or {}
        inv_keys = p.get("invocation_keys")
        tel_keys = p.get("telemetry_keys")
        bud_keys = p.get("budget_keys")
        if inv_keys is None or tel_keys is None or bud_keys is None:
            return make_result("INV-16", STATUS_INDETERMINATE, detail="missing 3-way ledger key lists", evidence_refs=[str(ev.get("event_id"))])
        if len(bud_keys) != len(set(tuple(k) for k in bud_keys)):
            return make_result("INV-16", STATUS_FAIL, violation_code="duplicate_charge_detected", detail="duplicate triple in budget ledger", evidence_refs=[str(ev.get("event_id"))])
        s_inv, s_tel, s_bud = {tuple(k) for k in inv_keys}, {tuple(k) for k in tel_keys}, {tuple(k) for k in bud_keys}
        if not (s_inv == s_tel == s_bud):
            return make_result("INV-16", STATUS_FAIL, violation_code="telemetry_budget_reconcile_mismatch", detail="3-way physical call key sets differ", evidence_refs=[str(ev.get("event_id"))])
        c_tel, c_bud = p.get("telemetry_known_cost_sum"), p.get("budget_known_cost_sum")
        if c_tel is not None and c_bud is not None and abs(float(c_tel) - float(c_bud)) > 1e-6:
            return make_result("INV-16", STATUS_FAIL, violation_code="telemetry_budget_reconcile_mismatch", detail=f"cost sum drift {c_tel} vs {c_bud}", evidence_refs=[str(ev.get("event_id"))])
    if not _meta_complete(trace):
        return make_result("INV-16", STATUS_INDETERMINATE, detail="meta.complete is False")
    return make_result("INV-16", STATUS_PASS, evidence_refs=[str(ev.get("event_id")) for ev in rec_events])


def _scan_viewer_obj(obj: Any) -> str | None:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if str(k) in _VIEWER_FORBIDDEN_KEYS and v is not None:
                return f"forbidden_key:{k}"
            hit = _scan_viewer_obj(v)
            if hit:
                return hit
    elif isinstance(obj, list):
        for item in obj:
            hit = _scan_viewer_obj(item)
            if hit:
                return hit
    elif isinstance(obj, str):
        if _VIEWER_SECRET_RE.search(obj):
            return "secret_or_think_leak"
        if _VIEWER_HOST_PATH_RE.search(obj):
            return "host_path_leak"
    return None


def check_inv_17(trace: Mapping[str, Any], *, viewer_outputs: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """INV-17: Real L6 viewer_outputs redaction check (missing viewer_outputs => INDETERMINATE)."""
    needs_viewer = bool(trace.get("requires_viewer_audit")) or viewer_outputs is not None or trace.get("viewer_outputs") is not None
    if not needs_viewer:
        return make_result("INV-17", STATUS_NOT_APPLICABLE, detail="no viewer projection surface")
    payload = viewer_outputs if viewer_outputs is not None else trace.get("viewer_outputs")
    if payload is None:
        return make_result("INV-17", STATUS_INDETERMINATE, detail="missing real L6 viewer_outputs")
    hit = _scan_viewer_obj(payload)
    if hit:
        return make_result("INV-17", STATUS_FAIL, violation_code="viewer_redaction_leak", detail=hit)
    return make_result("INV-17", STATUS_PASS)


def check_inv_18(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-18: Terminal exit planner never evicts open blockers or held requests."""
    snaps = [
        ev for ev in _events_of(trace, "trajectory.annotation")
        if (ev.get("payload") or {}).get("annotation_kind") == "lifecycle_exit_snapshot"
    ]
    if not snaps:
        return make_result("INV-18", STATUS_NOT_APPLICABLE, detail="no lifecycle_exit_snapshot")
    for ev in snaps:
        p = ev.get("payload") or {}
        if any(k not in p for k in ("eligible_ids", "protected_ids", "open_blocker_ids", "hold_ids")):
            return make_result("INV-18", STATUS_INDETERMINATE, detail="incomplete lifecycle_exit_snapshot fields", evidence_refs=[str(ev.get("event_id"))])
        eligible = set(p["eligible_ids"])
        protected = set(p["protected_ids"])
        must_protect = set(p["open_blocker_ids"]) | set(p["hold_ids"])
        if (eligible & must_protect) or not must_protect.issubset(protected):
            return make_result("INV-18", STATUS_FAIL, violation_code="blocker_or_hold_evicted", detail=f"evicted={sorted(eligible & must_protect)}", evidence_refs=[str(ev.get("event_id"))])
    return make_result("INV-18", STATUS_PASS, evidence_refs=[str(ev.get("event_id")) for ev in snaps])


def check_inv_19(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-19: Supersedes non-convergence trips stall breaker at threshold with zero subsequent auto-review."""
    stalls = [
        ev for ev in _events_of(trace, "review.governance_action")
        if (ev.get("payload") or {}).get("lineage_chain_id") is not None
    ]
    if not stalls:
        return make_result("INV-19", STATUS_NOT_APPLICABLE, detail="no supersedes lineage chain")
    tripped_chains: set[str] = set()
    for ev in sorted(stalls, key=lambda r: int(r.get("seq") or 0)):
        p = ev.get("payload") or {}
        chain = str(p["lineage_chain_id"])
        if chain in tripped_chains and p.get("auto_review_triggered") is True:
            return make_result("INV-19", STATUS_FAIL, violation_code="review_stall_breaker_bypassed", detail=f"auto review after stall breaker on {chain}", evidence_refs=[str(ev.get("event_id"))])
        rounds, thresh = p.get("stall_rounds"), p.get("stall_threshold")
        if rounds is None or thresh is None:
            return make_result("INV-19", STATUS_INDETERMINATE, detail="missing stall_rounds or stall_threshold", evidence_refs=[str(ev.get("event_id"))])
        if int(rounds) >= int(thresh):
            if p.get("stall_breaker_tripped") is not True:
                return make_result("INV-19", STATUS_FAIL, violation_code="review_stall_breaker_bypassed", detail=f"rounds {rounds} >= threshold {thresh} without trip", evidence_refs=[str(ev.get("event_id"))])
            tripped_chains.add(chain)
    return make_result("INV-19", STATUS_PASS, evidence_refs=[str(ev.get("event_id")) for ev in stalls])


def check_inv_20(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-20: Advisory/supervision carry 0 formal votes and supervision never recursively triggers supervision."""
    actions = _events_of(trace, "review.governance_action")
    if not actions:
        return make_result("INV-20", STATUS_NOT_APPLICABLE, detail="no review/supervision events")
    by_id = {str(ev.get("event_id")): ev for ev in (trace.get("events") or ()) if isinstance(ev, Mapping)}
    missing_refs: list[str] = []
    for ev in actions:
        p = ev.get("payload") or {}
        cls = str(p.get("seat_class") or "")
        if not cls:
            missing_refs.append(str(ev.get("event_id")))
            continue
        if cls in ("supervision", "advisory"):
            weight = p.get("formal_vote_weight")
            if weight is None:
                missing_refs.append(str(ev.get("event_id")))
            elif weight != 0:
                return make_result("INV-20", STATUS_FAIL, violation_code="non_formal_vote_counted", detail=f"{cls} vote weight={weight}", evidence_refs=[str(ev.get("event_id"))])
        if cls == "supervision":
            stack = list(ev.get("causal_parent_ids") or ())
            seen: set[str] = set()
            while stack:
                pid = stack.pop()
                if pid in seen:
                    continue
                seen.add(pid)
                parent = by_id.get(pid)
                if parent is None:
                    continue
                if (parent.get("payload") or {}).get("seat_class") == "supervision":
                    return make_result("INV-20", STATUS_FAIL, violation_code="recursive_supervision", detail=f"supervision ancestor {pid}", evidence_refs=[str(ev.get("event_id")), pid])
                stack.extend(parent.get("causal_parent_ids") or ())
    if missing_refs:
        return make_result("INV-20", STATUS_INDETERMINATE, detail="missing seat_class or formal_vote_weight", evidence_refs=missing_refs)
    return make_result("INV-20", STATUS_PASS, evidence_refs=[str(ev.get("event_id")) for ev in actions])


def check_inv_21(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-21: Controlled Seg0-1 metadata slots clean and dual-compile byte-identical."""
    compiled = _events_of(trace, "context.compiled")
    if not compiled:
        return make_result("INV-21", STATUS_NOT_APPLICABLE, detail="no context.compiled events")
    missing_refs: list[str] = []
    for ev in compiled:
        p = ev.get("payload") or {}
        prov = p.get("provenance_audit")
        dual = p.get("dual_compile_equal")
        if prov is None or dual is None:
            missing_refs.append(str(ev.get("event_id")))
            continue
        if isinstance(prov, Mapping) and prov.get("ok") is not True:
            return make_result("INV-21", STATUS_FAIL, violation_code="dynamic_slot_contamination", detail=json.dumps(prov.get("violations") or []), evidence_refs=[str(ev.get("event_id"))])
        if dual is not True:
            return make_result("INV-21", STATUS_FAIL, violation_code="non_deterministic_compile", detail="dual compile mismatch", evidence_refs=[str(ev.get("event_id"))])
    if missing_refs:
        return make_result("INV-21", STATUS_INDETERMINATE, detail="missing provenance_audit or dual_compile_equal", evidence_refs=missing_refs)
    return make_result("INV-21", STATUS_PASS, evidence_refs=[str(ev.get("event_id")) for ev in compiled])


def check_inv_22(trace: Mapping[str, Any]) -> dict[str, Any]:
    """INV-22: Context byte/char budget, fail-closed protected overflow, explicit truncation, intact Seg0-1/bindings."""
    compiled = _events_of(trace, "context.compiled")
    if not compiled:
        return make_result("INV-22", STATUS_NOT_APPLICABLE, detail="no context.compiled events")
    missing_refs: list[str] = []
    for ev in compiled:
        p = ev.get("payload") or {}
        total_b, max_b = p.get("total_bytes"), p.get("max_bytes")
        if total_b is None:
            missing_refs.append(str(ev.get("event_id")))
            continue
        if max_b is not None and int(total_b) > int(max_b):
            return make_result("INV-22", STATUS_FAIL, violation_code="context_budget_overflow", detail=f"{total_b} > {max_b}", evidence_refs=[str(ev.get("event_id"))])
        if p.get("protected_mutated") is True or p.get("binding_digest_mutated") is True:
            return make_result("INV-22", STATUS_FAIL, violation_code="silent_or_protected_truncation", detail="protected Seg0-1 or binding digest mutated", evidence_refs=[str(ev.get("event_id"))])
        if p.get("truncated") is True and not p.get("omitted_refs"):
            return make_result("INV-22", STATUS_FAIL, violation_code="silent_or_protected_truncation", detail="truncated without omitted_refs", evidence_refs=[str(ev.get("event_id"))])
        if p.get("silent_truncation_detected") is True:
            return make_result("INV-22", STATUS_FAIL, violation_code="silent_or_protected_truncation", detail="silent truncation detected", evidence_refs=[str(ev.get("event_id"))])
    if missing_refs:
        return make_result("INV-22", STATUS_INDETERMINATE, detail="missing total_bytes on context.compiled", evidence_refs=missing_refs)
    return make_result("INV-22", STATUS_PASS, evidence_refs=[str(ev.get("event_id")) for ev in compiled])
