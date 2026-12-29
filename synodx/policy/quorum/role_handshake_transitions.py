"""Layer 2: Pure state-transition functions for explicit role handshakes."""

from __future__ import annotations

import copy
from collections.abc import Mapping

from synodx.policy.quorum.role_handshake_policy import (
    MAX_INPUT_ROUNDS,
    READONLY_ONLY_MODES,
    RESPONSE_VERDICTS,
    TERMINAL_HANDSHAKE_STATES,
    WRITABLE_HANDSHAKE_KINDS,
    RoleHandshakePolicyError,
    require_safe_token,
    validate_no_raw_cot_text,
    validate_revision_anchor,
)


def _fail(code: str, message: str | None = None) -> None:
    raise RoleHandshakePolicyError(code, message)


def apply_atomic_expiry_check(record: dict, now_ts: int) -> bool:
    if record.get("state") in TERMINAL_HANDSHAKE_STATES or int(now_ts) < int(record["expires_at"]):
        return False
    record["state"], record["expired_at"] = "expired", int(now_ts)
    record["revision"] = int(record["revision"]) + 1
    if record.get("claim_occupancy") == "held":
        record["claim_occupancy"] = "released" if record.get("rotated_writer_stop_proven") is True else "fenced_stop_unproven"
    return True


def _require_cas(record: Mapping, expected_revision: object) -> None:
    if isinstance(expected_revision, bool) or not isinstance(expected_revision, int):
        _fail("invalid_expected_revision")
    if expected_revision != int(record["revision"]):
        _fail("handshake_cas_conflict")


def _effective_offerer(record: Mapping) -> str:
    return str(record.get("effective_offerer_session_id") or record["from_session_id"])


def _effective_writer(record: Mapping) -> str:
    return str(record.get("effective_writer_session_id") or (record.get("bound_receiver") or {}).get("session_id") or "")


def _tainted_families(record: Mapping, receiver: Mapping) -> set[str]:
    raw = set(record.get("tainted_author_families") or ()) | {record.get("from_family"), receiver.get("origin_family")}
    return {str(f).strip().lower() for f in raw if isinstance(f, str) and f.strip() and f.strip() != "unknown"}


def _record_actor_taint(updated: dict, family: object, *, require_resolved: bool) -> None:
    fam = str(family or "unknown").strip().lower()
    if fam and fam != "unknown":
        updated["tainted_author_families"] = sorted({*(str(f).lower() for f in (updated.get("tainted_author_families") or ())), fam})
    elif require_resolved and updated.get("kind") in WRITABLE_HANDSHAKE_KINDS:
        updated["has_unresolved_author_family"] = True


def apply_ack_transition(record: dict, *, actor: Mapping, actor_role: str, expected_revision: int, now_ts: int) -> dict:
    _require_cas(record, expected_revision)
    if record["state"] != "offered":
        _fail("invalid_handshake_transition")
    role = require_safe_token(actor_role, "invalid_actor_role")
    if role != record["to_role"]:
        _fail("handshake_receiver_role_mismatch")
    req_mode, act_mode = record.get("target_interaction_mode"), actor.get("interaction_mode")
    if (req_mode is not None and act_mode != req_mode) or (
        record["kind"] in WRITABLE_HANDSHAKE_KINDS and act_mode in READONLY_ONLY_MODES
    ):
        _fail("handshake_interaction_mode_mismatch")
    if record["kind"] == "review_request":
        fam = str(actor.get("origin_family") or "unknown").lower()
        if fam == "unknown" or fam in _tainted_families(record, {}) or actor["session_id"] in {record["from_session_id"], _effective_offerer(record)}:
            _fail("handshake_self_review_forbidden")
    updated = copy.deepcopy(record)
    carried_qid = updated.pop("carried_pending_question_id", None)
    updated["state"] = "input_required" if carried_qid else "acknowledged"
    if carried_qid:
        updated["pending_question_id"] = carried_qid
    updated["bound_receiver"] = {
        "session_id": actor["session_id"], "role": role, "pool": actor["pool"],
        "model": actor["model"], "origin_family": actor["origin_family"],
        "permission_set": actor["permission_set"], "interaction_mode": act_mode,
    }
    if updated["kind"] in WRITABLE_HANDSHAKE_KINDS:
        updated["claim_occupancy"] = "held"
        _record_actor_taint(updated, actor.get("origin_family"), require_resolved=True)
    updated["acknowledged_at"], updated["revision"] = int(now_ts), int(record["revision"]) + 1
    return updated


def apply_request_input_transition(record: dict, *, actor: Mapping, question: str, expected_revision: int, now_ts: int) -> dict:
    _require_cas(record, expected_revision)
    if record["state"] != "acknowledged":
        _fail("invalid_handshake_transition")
    if actor["session_id"] != (record.get("bound_receiver") or {}).get("session_id"):
        _fail("handshake_unauthorized_actor")
    rounds = int(record.get("input_rounds", 0))
    if rounds >= MAX_INPUT_ROUNDS:
        _fail("handshake_input_rounds_exceeded")
    clean_q = validate_no_raw_cot_text(question, "question")
    updated = copy.deepcopy(record)
    next_round = rounds + 1
    qid = f"q-{next_round}"
    updated.update(state="input_required", input_rounds=next_round, pending_question_id=qid, revision=int(record["revision"]) + 1)
    updated.setdefault("clarifications", []).append({
        "question_id": qid, "question": clean_q, "asked_at": int(now_ts),
        "supplied_input": None, "supplied_at": None,
    })
    return updated


def apply_supply_input_transition(
    record: dict, *, actor: Mapping, question_id: str, supplied_input: str,
    expected_revision: int, now_ts: int,
) -> dict:
    _require_cas(record, expected_revision)
    if record["state"] != "input_required":
        _fail("invalid_handshake_transition")
    if actor["session_id"] != _effective_offerer(record):
        _fail("handshake_unauthorized_actor")
    if not isinstance(question_id, str) or question_id.strip() != record.get("pending_question_id"):
        _fail("handshake_question_id_mismatch")
    clean_in = validate_no_raw_cot_text(supplied_input, "supplied_input")
    updated = copy.deepcopy(record)
    _record_actor_taint(updated, actor.get("origin_family"), require_resolved=True)
    for entry in reversed(updated.get("clarifications") or []):
        if entry.get("question_id") == updated["pending_question_id"]:
            entry.update(supplied_input=clean_in, supplied_at=int(now_ts))
            break
    updated.update(state="acknowledged", pending_question_id=None, revision=int(record["revision"]) + 1)
    return updated


def apply_deliver_transition(
    record: dict, *, actor: Mapping, output_snapshot_sha256: str,
    artifact_refs: list[dict], response_notes: str, expected_revision: int, now_ts: int,
) -> dict:
    _require_cas(record, expected_revision)
    if record["kind"] not in WRITABLE_HANDSHAKE_KINDS or record["state"] != "acknowledged":
        _fail("invalid_handshake_transition")
    if actor["session_id"] != (record.get("bound_receiver") or {}).get("session_id"):
        _fail("handshake_unauthorized_actor")
    snap_sha = validate_revision_anchor(output_snapshot_sha256, "invalid_output_snapshot_sha256")
    if len(snap_sha) != 64:
        _fail("invalid_output_snapshot_sha256")
    notes = validate_no_raw_cot_text(response_notes, "response_notes", allow_empty=True)
    updated = copy.deepcopy(record)
    updated["state"] = "delivered"
    updated["delivery"] = {
        "output_snapshot_sha256": snap_sha, "artifact_refs": artifact_refs,
        "notes": notes, "delivered_by_session_id": actor["session_id"], "delivered_at": int(now_ts),
    }
    updated["revision"] = int(record["revision"]) + 1
    return updated


def apply_respond_transition(
    record: dict, *, actor: Mapping, actor_is_owner: bool, verdict: str,
    response_notes: str, expected_revision: int, now_ts: int,
    verified_input_revision: str | None = None, verified_receipt: Mapping | None = None,
    live_output_snapshot_sha256: str | None = None,
) -> dict:
    _require_cas(record, expected_revision)
    if verdict not in RESPONSE_VERDICTS:
        _fail("invalid_handshake_verdict")
    notes = validate_no_raw_cot_text(response_notes, "response_notes", allow_empty=True)
    receiver = record.get("bound_receiver") or {}
    updated = copy.deepcopy(record)
    if record["kind"] == "review_request":
        if record["state"] != "acknowledged":
            _fail("invalid_handshake_transition")
        if actor["session_id"] != receiver.get("session_id"):
            _fail("handshake_unauthorized_actor")
        fam = str(actor.get("origin_family") or "unknown").lower()
        if fam == "unknown" or fam in _tainted_families(record, {}):
            _fail("handshake_self_review_forbidden")
        if verified_input_revision != record["input_baseline_revision"]:
            _fail("handshake_stale_input_revision")
    else:
        if record["state"] != "delivered":
            _fail("invalid_handshake_transition")
        if actor["session_id"] == receiver.get("session_id"):
            _fail("handshake_implementer_self_accept_forbidden")
        seat_tuples = {tuple(t) for t in ((verified_receipt or {}).get("formal_seat_tuples") or ())}
        reject_tuples = {tuple(t) for t in ((verified_receipt or {}).get("rejecting_seat_tuples") or ())}
        actor_tuple = (actor["pool"], actor["model"], str(actor.get("origin_family") or "").lower())
        is_offerer = actor["session_id"] == _effective_offerer(record)
        is_direct = actor_is_owner or is_offerer
        is_formal_seat = actor.get("origin_family") != "unknown" and actor_tuple in seat_tuples
        if not (is_direct or is_formal_seat):
            _fail("handshake_unauthorized_actor")
        if is_offerer and not actor_is_owner:
            _record_actor_taint(updated, actor.get("origin_family"), require_resolved=True)
        delivered_sha = (record.get("delivery") or {}).get("output_snapshot_sha256")
        if isinstance(verified_receipt, Mapping) and verified_receipt.get("output_snapshot_sha256") != delivered_sha:
            _fail("handshake_deliverable_drifted")
        if is_formal_seat and not is_direct:
            if actor_tuple[2] in _tainted_families(updated, receiver):
                _fail("handshake_review_family_tainted")
            if verdict != "accepted" and actor_tuple not in reject_tuples:
                _fail("handshake_review_verdict_mismatch")
        if verdict == "accepted":
            _verify_writable_acceptance_proof(updated, receiver, verified_receipt, live_output_snapshot_sha256)
    updated["state"] = verdict
    updated["claim_occupancy"] = "released" if updated["kind"] in WRITABLE_HANDSHAKE_KINDS else "none"
    updated["resolution"] = {
        "verdict": verdict, "responded_by_session_id": actor["session_id"],
        "responded_at": int(now_ts), "notes": notes,
        "review_receipt_digest": (verified_receipt or {}).get("receipt_sha256"),
    }
    updated["revision"] = int(record["revision"]) + 1
    return updated


def _verify_writable_acceptance_proof(
    record: Mapping, receiver: Mapping, verified_receipt: Mapping | None,
    live_output_snapshot_sha256: str | None,
) -> None:
    if (record.get("has_unresolved_author_family") is True
            or str(record.get("from_family") or "unknown").lower() == "unknown"
            or str(receiver.get("origin_family") or "unknown").lower() == "unknown"):
        _fail("handshake_author_family_unresolved")
    if not isinstance(verified_receipt, Mapping) or verified_receipt.get("all_passed") is not True:
        _fail("handshake_independent_review_required")
    delivered_sha = (record.get("delivery") or {}).get("output_snapshot_sha256")
    receipt_sha = verified_receipt.get("output_snapshot_sha256")
    if (not delivered_sha or not live_output_snapshot_sha256 or not receipt_sha
            or not (live_output_snapshot_sha256 == delivered_sha == receipt_sha)):
        _fail("handshake_deliverable_drifted")
    formal_fams = {
        str(f).strip().lower() for f in (verified_receipt.get("distinct_formal_families") or ())
        if isinstance(f, str) and f.strip() and f.strip() != "unknown"
    }
    if not formal_fams or (formal_fams & _tainted_families(record, receiver)):
        _fail("handshake_review_family_tainted")


def apply_cancel_transition(
    record: dict, *, actor: Mapping, actor_is_owner: bool,
    writer_stopped_attested: bool, expected_revision: int, now_ts: int,
) -> dict:
    _require_cas(record, expected_revision)
    if record["state"] in TERMINAL_HANDSHAKE_STATES:
        _fail("invalid_handshake_transition")
    if not (actor_is_owner or actor["session_id"] == _effective_offerer(record)):
        _fail("handshake_unauthorized_actor")
    updated = copy.deepcopy(record)
    if updated.get("claim_occupancy") == "held":
        proven = bool((writer_stopped_attested and actor_is_owner) or updated.get("rotated_writer_stop_proven") is True)
        updated["claim_occupancy"] = "released" if proven else "fenced_stop_unproven"
    updated.update(state="cancelled", cancelled_at=int(now_ts), revision=int(record["revision"]) + 1)
    return updated


def apply_release_writer_transition(record: dict, *, actor: Mapping, actor_is_owner: bool, expected_revision: int, now_ts: int) -> dict:
    _require_cas(record, expected_revision)
    if record["state"] not in ("expired", "cancelled") or record.get("claim_occupancy") != "fenced_stop_unproven":
        _fail("handshake_writer_not_fenced")
    if not (actor_is_owner or actor["session_id"] == _effective_writer(record)):
        _fail("handshake_unauthorized_actor")
    updated = copy.deepcopy(record)
    updated.update(claim_occupancy="released", writer_released_at=int(now_ts), revision=int(record["revision"]) + 1)
    return updated
