"""Layer 4: Multi-Desktop explicit handshake service with serialized anti-rot admission."""

from __future__ import annotations

import copy, hashlib, json, time, uuid
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.orchestration.dispatch.working_tree_audit import compute_working_tree_anchor
from synodx.orchestration.projects.project_capability_matrix import load_model_metadata_index
from synodx.orchestration.sessions.desktop_session_registration import default_session_ledger_path, register_desktop_session
from synodx.orchestration.sessions.desktop_session_relay import reconcile_pending_desktop_rotations, rotate_desktop_session
from synodx.orchestration.sessions.handshake_evidence_verifier import (
    reverify_trellis_pin, verify_disk_artifacts, verify_handshake_plan_approval_gate, verify_review_receipt_file,
)
from synodx.policy.config.layered_config_manager import compute_effective_governance_policy_digest, load_effective_config
from synodx.policy.quorum.role_handshake_policy import (
    COMPACTED_COLLAB_ARCHIVE_REL, COMPACTED_COLLAB_ARCHIVE_SCHEMA, DEFAULT_HANDSHAKE_TTL_SEC,
    HANDSHAKE_KINDS, MAX_HANDSHAKE_TTL_SEC, ROLE_HANDSHAKE_SCHEMA, TERMINAL_HANDSHAKE_STATES,
    WRITABLE_HANDSHAKE_KINDS, RoleHandshakePolicyError, apply_ack_transition,
    apply_atomic_expiry_check, apply_cancel_transition, apply_deliver_transition,
    apply_release_writer_transition, apply_request_input_transition, apply_respond_transition,
    apply_supply_input_transition, canonical_offer_fingerprint, derive_verified_session_actor,
    enforce_desktop_anti_rot_gate, require_safe_token, validate_artifact_refs,
    validate_no_raw_cot_text, validate_observe_and_permission_gate, validate_revision_anchor,
    validate_target_interaction_mode,
)
from synodx.runtime.io_primitives import canonical_digest
from synodx.runtime.paths import reject_reparse_chain
from synodx.storage.fencing.disjoint_writeset_claims import ClaimConflictError, normalize_writeset
from synodx.storage.ledgers.store_handshake_events import publish_handshake_event_best_effort
from synodx.storage.ledgers.store_role_handshakes import (
    default_handshake_ledger_path, find_conflicting_handshake_write_claim, mutate_handshake_ledger,
    record_committed_handshake_telemetry, sweep_and_find_conflicting_scheduler_lease, update_session_pressure_monotonic,
)
from synodx.storage.ledgers.store_session_thread_ledger import load_session_ledger, locked_session_ledger, save_session_ledger

__all__ = (
    "default_session_ledger_path",
    "list_handshake_inbox",
    "offer_handshake",
    "register_desktop_session",
    "rotate_desktop_session",
    "transition_handshake",
)


def _locked_verified_actor(s_path: Path, h_path: Path, session_id: str, eff: Mapping, model_idx: Mapping) -> dict:
    if not s_path.is_file():
        raise RoleHandshakePolicyError("unregistered_actor_session")
    s_ledger = load_session_ledger(s_path)
    reconcile_pending_desktop_rotations(s_path, s_ledger, h_path)
    if session_id in (s_ledger.get("archived_sessions") or {}):
        raise RoleHandshakePolicyError("actor_session_superseded")
    rec = (s_ledger.get("sessions") or {}).get(session_id)
    profile = model_idx.get((str(rec.get("pool") or "").strip(), str(rec.get("model") or "").strip())) if isinstance(rec, Mapping) else None
    return derive_verified_session_actor(rec, expected_project_id=str(eff["project_id"]), effective_config=eff, model_profile=profile)


def _load_archived_handshake_record(handshakes_dir: Path, hid: str, expected_sha: str) -> dict:
    arch_file = handshakes_dir.parent / COMPACTED_COLLAB_ARCHIVE_REL
    try:
        reject_reparse_chain(arch_file)
        payload = json.loads(arch_file.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise RoleHandshakePolicyError("compaction_archive_unreadable") from exc
    entry = ((payload.get("handshakes") or {}).get(hid)
             if isinstance(payload, Mapping) and payload.get("schema") == COMPACTED_COLLAB_ARCHIVE_SCHEMA else None)
    rec = entry.get("record") if isinstance(entry, Mapping) else None
    if not isinstance(rec, dict) or canonical_digest(rec) != expected_sha:
        raise RoleHandshakePolicyError("compaction_archive_corrupt")
    return copy.deepcopy(rec)


def _confirm_grant_token_delivered(s_path: Path, session_id: str) -> None:
    s_ledger = load_session_ledger(s_path)
    rec = (s_ledger.get("sessions") or {}).get(session_id)
    if isinstance(rec, dict) and isinstance(rec.get("pending_grant_activation"), dict):
        if rec["pending_grant_activation"].get("token_delivered") is False:
            rec["pending_grant_activation"]["token_delivered"] = True
            save_session_ledger(s_path, s_ledger)


def _lookup_existing_offer(ledger: Mapping, handshakes_dir: Path, idem: str, fp: str) -> dict | None:
    existing_id = ledger["idempotency_index"].get(idem)
    if existing_id is None:
        return None
    existing = ledger["handshakes"].get(existing_id)
    arch_meta = (ledger.get("archived_handshakes") or {}).get(existing_id)
    target_rec = existing if isinstance(existing, Mapping) else arch_meta
    if not isinstance(target_rec, Mapping) or target_rec.get("offer_fingerprint") != fp:
        raise RoleHandshakePolicyError("handshake_idempotency_conflict")
    if isinstance(existing, dict):
        return copy.deepcopy(existing)
    return _load_archived_handshake_record(handshakes_dir, existing_id, str(arch_meta["archive_sha256"]))


def _normalize_kind_paths(
    kind: str, write_set: Sequence[str] | None, target_paths: Sequence[str] | None, trellis_pin: Mapping | None,
) -> tuple[list[str], list[str], str]:
    if kind == "review_request":
        if write_set:
            raise RoleHandshakePolicyError("review_handshake_forbids_writeset")
        t_norm = list(normalize_writeset(target_paths)) if target_paths else []
        return [], t_norm, hashlib.sha256("\n".join(t_norm).encode("utf-8")).hexdigest()
    try:
        ws_tuple = normalize_writeset(write_set)
    except ClaimConflictError as exc:
        raise RoleHandshakePolicyError("invalid_handshake_writeset", exc.code) from exc
    if isinstance(trellis_pin, Mapping) and ws_tuple != normalize_writeset(trellis_pin["package_write_set"]):
        raise RoleHandshakePolicyError("trellis_write_set_mismatch")
    ws_list = list(ws_tuple)
    return ws_list, [], hashlib.sha256("\n".join(ws_list).encode("utf-8")).hexdigest()


def _new_offered_record(
    *, hid: str, project_id: str, kind: str, idem: str, fp: str, actor: Mapping,
    role: str, target_mode: str | None, tainted: list[str], caps: list[str],
    clean_sum: str, base_rev: str, ws_list: list[str], t_list: list[str],
    ws_digest: str, trellis_pin: Mapping | None, policy_digest: str,
    checked_refs: list[dict], sup_id: str | None, ts: int, ttl_seconds: int,
    plan_binding: Mapping | None = None,
) -> dict:
    return {
        "schema": ROLE_HANDSHAKE_SCHEMA, "handshake_id": hid, "revision": 1,
        "project_id": project_id, "kind": kind, "state": "offered",
        "claim_occupancy": "none", "idempotency_key": idem, "offer_fingerprint": fp,
        "from_session_id": actor["session_id"], "effective_offerer_session_id": actor["session_id"],
        "pending_offerer_successor": None, "from_family": actor["origin_family"],
        "from_interaction_mode": actor.get("interaction_mode"),
        "to_role": role, "target_interaction_mode": target_mode,
        "tainted_author_families": tainted,
        "has_unresolved_author_family": bool(kind in WRITABLE_HANDSHAKE_KINDS and actor["origin_family"] == "unknown"),
        "required_capabilities": caps, "summary": clean_sum,
        "input_baseline_revision": base_rev, "write_set": ws_list, "target_paths": t_list,
        "declared_write_set_digest": ws_digest,
        "trellis_pin": copy.deepcopy(dict(trellis_pin)) if isinstance(trellis_pin, Mapping) else None,
        "plan_approval_binding": dict(plan_binding) if isinstance(plan_binding, Mapping) else None,
        "effective_policy_digest": policy_digest, "artifact_refs": checked_refs,
        "bound_receiver": None, "input_rounds": 0, "pending_question_id": None,
        "clarifications": [], "delivery": None, "resolution": None,
        "supersedes_handshake_id": sup_id, "created_at": ts, "expires_at": ts + ttl_seconds,
    }


def offer_handshake(
    project_root: Path | str, *, kind: str, from_session_id: str, to_role: str,
    idempotency_key: str, summary: str, input_baseline_revision: str,
    target_interaction_mode: str | None = None,
    write_set: Sequence[str] | None = None, target_paths: Sequence[str] | None = None,
    trellis_pin: Mapping | None = None, tainted_author_families: Sequence[str] | None = None,
    required_capabilities: Sequence[str] | None = None, artifact_refs: Sequence[Mapping] | None = None,
    ttl_seconds: int = DEFAULT_HANDSHAKE_TTL_SEC, supersedes_handshake_id: str | None = None,
    plan_approval_receipt_path: str | Path | None = None, plan_id: str | None = None,
    observed_context_ratio: float | None = None, observed_request_bytes: int | None = None,
    now_ts: int | None = None, global_config_path: Path | None = None,
    project_config_path: Path | None = None, session_ledger_path: Path | None = None,
    handshake_ledger_path: Path | None = None,
) -> dict:
    root = Path(project_root)
    eff = load_effective_config(root, global_config_path=global_config_path, project_config_path=project_config_path)["effective"]
    if kind not in HANDSHAKE_KINDS:
        raise RoleHandshakePolicyError("invalid_handshake_kind")
    sid = require_safe_token(from_session_id, "invalid_from_session_id")
    target_mode = validate_target_interaction_mode(kind, target_interaction_mode)
    role, idem = require_safe_token(to_role, "invalid_to_role"), require_safe_token(idempotency_key, "invalid_idempotency_key")
    clean_sum, base_rev = validate_no_raw_cot_text(summary, "summary"), validate_revision_anchor(input_baseline_revision)
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not (1 <= ttl_seconds <= MAX_HANDSHAKE_TTL_SEC):
        raise RoleHandshakePolicyError("invalid_handshake_ttl")
    reverify_trellis_pin(root, trellis_pin)
    ws_list, t_list, ws_digest = _normalize_kind_paths(kind, write_set, target_paths, trellis_pin)
    checked_refs = verify_disk_artifacts(root, validate_artifact_refs(artifact_refs))
    caps = sorted({require_safe_token(c, "invalid_required_capability") for c in (required_capabilities or ())})
    sup_id = require_safe_token(supersedes_handshake_id, "invalid_supersedes_id") if supersedes_handshake_id else None
    policy_digest = compute_effective_governance_policy_digest(eff)
    model_idx = load_model_metadata_index(root)
    s_path = Path(session_ledger_path) if session_ledger_path is not None else default_session_ledger_path(root)
    h_path = Path(handshake_ledger_path) if handshake_ledger_path is not None else default_handshake_ledger_path(root)

    with locked_session_ledger(s_path):
        actor = _locked_verified_actor(s_path, h_path, sid, eff, model_idx)
        validate_observe_and_permission_gate(kind, str(eff["mode"]), actor["permission_set"], action="offer")
        tainted = sorted({
            *(str(f).strip().lower() for f in (tainted_author_families or ()) if isinstance(f, str) and f.strip()),
            *([actor["origin_family"].lower()] if actor["origin_family"] != "unknown" else []),
        })
        plan_binding = verify_handshake_plan_approval_gate(
            root, eff, kind=kind, base_rev=base_rev, tainted_families=tainted,
            requested_write_set=ws_list, plan_approval_receipt_path=plan_approval_receipt_path, plan_id=plan_id,
        )
        fp = canonical_offer_fingerprint({
            "kind": kind, "from_session_id": actor["session_id"], "to_role": role,
            "target_interaction_mode": target_mode, "summary": clean_sum,
            "input_baseline_revision": base_rev, "write_set": ws_list, "target_paths": t_list,
            "trellis_pin": dict(trellis_pin) if isinstance(trellis_pin, Mapping) else None,
            "tainted_author_families": tainted, "required_capabilities": caps,
            "artifact_refs": checked_refs, "ttl_seconds": int(ttl_seconds), "supersedes_handshake_id": sup_id,
            **({"plan_approval_binding": dict(plan_binding)} if plan_binding is not None else {}),
        })

        def _mutate(ledger: dict):
            ts = int(time.time()) if now_ts is None else int(now_ts)
            has_pressure = observed_context_ratio is not None or observed_request_bytes is not None
            try:
                tel = update_session_pressure_monotonic(ledger, sid, context_ratio=observed_context_ratio, request_bytes=observed_request_bytes)
            except ValueError as err:
                raise RoleHandshakePolicyError(str(err)) from err
            try:
                if (replayed := _lookup_existing_offer(ledger, h_path.parent, idem, fp)) is not None:
                    return (replayed, True)
                enforce_desktop_anti_rot_gate(actor, tel, eff.get("session_rotation_policy"), action="offer", now_ts=ts)
                if sup_id is not None:
                    prior = ledger["handshakes"].get(sup_id) or (ledger.get("archived_handshakes") or {}).get(sup_id)
                    if not isinstance(prior, Mapping) or prior.get("state") not in TERMINAL_HANDSHAKE_STATES:
                        raise RoleHandshakePolicyError("invalid_supersedes_handshake")
            except RoleHandshakePolicyError as err:
                if has_pressure:
                    return None, err
                raise
            hid = f"hs-{uuid.uuid4().hex[:12]}"
            record = _new_offered_record(
                hid=hid, project_id=str(eff["project_id"]), kind=kind, idem=idem, fp=fp, actor=actor,
                role=role, target_mode=target_mode, tainted=tainted, caps=caps, clean_sum=clean_sum,
                base_rev=base_rev, ws_list=ws_list, t_list=t_list, ws_digest=ws_digest,
                trellis_pin=trellis_pin, policy_digest=policy_digest, checked_refs=checked_refs,
                sup_id=sup_id, ts=ts, ttl_seconds=ttl_seconds, plan_binding=plan_binding,
            )
            ledger["handshakes"][hid] = record
            ledger["idempotency_index"][idem] = hid
            record_committed_handshake_telemetry(ledger, actor_session_id=sid, action="offer", kind=kind)
            return (copy.deepcopy(record), False)

        _, (created, is_replay) = mutate_handshake_ledger(h_path, _mutate)
        _confirm_grant_token_delivered(s_path, sid)
    if not is_replay:
        publish_handshake_event_best_effort(
            root, event_type="handshake_offered", project_id=created["project_id"], actor_session_id=sid,
            handshake_id=created["handshake_id"], state=created["state"], claim_occupancy=created["claim_occupancy"],
            timestamp=created["created_at"], events_path=h_path.parent / "events.jsonl",
        )
    return created


def list_handshake_inbox(
    project_root: Path | str, *, to_role: str | None = None, state: str | None = None,
    kind: str | None = None, target_interaction_mode: str | None = None,
    trellis_task: str | None = None, wp_id: str | None = None,
    exclude_family: str | None = None, include_terminal: bool = False, limit: int = 50,
    now_ts: int | None = None, session_ledger_path: Path | None = None,
    handshake_ledger_path: Path | None = None,
) -> dict:
    root = Path(project_root)
    cap = max(1, min(200, int(limit)))
    s_path = Path(session_ledger_path) if session_ledger_path is not None else default_session_ledger_path(root)
    h_path = Path(handshake_ledger_path) if handshake_ledger_path is not None else default_handshake_ledger_path(root)
    def _settle_and_filter(ledger: dict) -> list[dict]:
        ts = int(time.time()) if now_ts is None else int(now_ts)
        rows: list[dict] = []
        for hid in sorted(ledger["handshakes"]):
            rec = ledger["handshakes"][hid]
            apply_atomic_expiry_check(rec, ts)
            if not include_terminal and rec["state"] in TERMINAL_HANDSHAKE_STATES:
                continue
            pin = rec.get("trellis_pin") or {}
            if ((to_role and rec["to_role"] != to_role)
                    or (state and rec["state"] != state)
                    or (kind and rec["kind"] != kind)
                    or (target_interaction_mode and rec.get("target_interaction_mode") != target_interaction_mode)
                    or (trellis_task and pin.get("trellis_task") != trellis_task)
                    or (wp_id and pin.get("wp_id") != wp_id)):
                continue
            if exclude_family and exclude_family in (set(rec.get("tainted_author_families") or ()) | {rec.get("from_family")}):
                continue
            rows.append(copy.deepcopy(rec))
        rows.sort(key=lambda r: (int(r["created_at"]), r["handshake_id"]))
        return rows[:cap]

    if s_path.is_file():
        with locked_session_ledger(s_path):
            reconcile_pending_desktop_rotations(s_path, load_session_ledger(s_path), h_path)
            _, items = mutate_handshake_ledger(h_path, _settle_and_filter)
    else:
        _, items = mutate_handshake_ledger(h_path, _settle_and_filter)
    return {"schema": "role-handshake-inbox/1", "count": len(items), "items": items}


def transition_handshake(
    project_root: Path | str, *, handshake_id: str, action: str, actor_session_id: str,
    expected_revision: int, actor_role: str | None = None, actor_is_owner: bool = False,
    question: str | None = None, question_id: str | None = None, supplied_input: str | None = None,
    output_snapshot_sha256: str | None = None, artifact_refs: Sequence[Mapping] | None = None,
    verdict: str | None = None, response_notes: str = "", verified_input_revision: str | None = None,
    review_receipt_path: str | None = None, writer_stopped_attested: bool = False,
    observed_context_ratio: float | None = None, observed_request_bytes: int | None = None,
    now_ts: int | None = None, global_config_path: Path | None = None,
    project_config_path: Path | None = None, session_ledger_path: Path | None = None,
    handshake_ledger_path: Path | None = None,
) -> dict:
    root = Path(project_root)
    hid = require_safe_token(handshake_id, "invalid_handshake_id")
    if action not in ("ack", "request_input", "supply_input", "deliver", "respond", "cancel", "release_writer"):
        raise RoleHandshakePolicyError("invalid_handshake_action")
    sid = require_safe_token(actor_session_id, "invalid_actor_session_id")
    eff = load_effective_config(root, global_config_path=global_config_path, project_config_path=project_config_path)["effective"]
    model_idx = load_model_metadata_index(root)
    s_path = Path(session_ledger_path) if session_ledger_path is not None else default_session_ledger_path(root)
    h_path = Path(handshake_ledger_path) if handshake_ledger_path is not None else default_handshake_ledger_path(root)

    with locked_session_ledger(s_path):
        actor = _locked_verified_actor(s_path, h_path, sid, eff, model_idx)

        def _mutate(ledger: dict):
            ts = int(time.time()) if now_ts is None else int(now_ts)
            has_pressure = observed_context_ratio is not None or observed_request_bytes is not None
            try:
                tel = update_session_pressure_monotonic(ledger, sid, context_ratio=observed_context_ratio, request_bytes=observed_request_bytes)
            except ValueError as err:
                raise RoleHandshakePolicyError(str(err)) from err
            rec = ledger["handshakes"].get(hid)
            if not isinstance(rec, dict):
                if has_pressure:
                    return None, RoleHandshakePolicyError("handshake_not_found")
                raise RoleHandshakePolicyError("handshake_not_found")
            if apply_atomic_expiry_check(rec, ts):
                return None, RoleHandshakePolicyError("handshake_expired")
            try:
                enforce_desktop_anti_rot_gate(actor, tel, eff.get("session_rotation_policy"), action=action, now_ts=ts)
                if action not in ("cancel", "release_writer"):
                    validate_observe_and_permission_gate(rec["kind"], str(eff["mode"]), actor["permission_set"], action=action)
                    reverify_trellis_pin(root, rec.get("trellis_pin"))
                checked_refs = verify_disk_artifacts(root, validate_artifact_refs(artifact_refs)) if action == "deliver" else []
                updated = _apply_locked_action(
                    root, h_path.parent, eff, ledger, rec, action=action, actor=actor, actor_role=actor_role,
                    actor_is_owner=actor_is_owner, expected_revision=expected_revision,
                    question=question, question_id=question_id, supplied_input=supplied_input,
                    output_snapshot_sha256=output_snapshot_sha256, checked_refs=checked_refs,
                    verdict=verdict, response_notes=response_notes,
                    verified_input_revision=verified_input_revision,
                    review_receipt_path=review_receipt_path,
                    writer_stopped_attested=writer_stopped_attested, ts=ts,
                )
            except RoleHandshakePolicyError as err:
                if has_pressure:
                    return None, err
                raise
            ledger["handshakes"][hid] = updated
            record_committed_handshake_telemetry(
                ledger, actor_session_id=sid, action=action, kind=updated["kind"],
                verdict=verdict, bound_receiver_session_id=(updated.get("bound_receiver") or {}).get("session_id"))
            return copy.deepcopy(updated)

        _, out = mutate_handshake_ledger(h_path, _mutate)
        _confirm_grant_token_delivered(s_path, sid)
    publish_handshake_event_best_effort(
        root, event_type=f"handshake_{action}", project_id=out["project_id"], actor_session_id=sid,
        handshake_id=out["handshake_id"], state=out["state"], claim_occupancy=out["claim_occupancy"],
        events_path=h_path.parent / "events.jsonl",
    )
    return out


def _apply_locked_action(
    root: Path, handshakes_dir: Path, eff: Mapping, ledger: dict, rec: dict, *,
    action: str, actor: Mapping, actor_role: str | None, actor_is_owner: bool,
    expected_revision: int, question: str | None, question_id: str | None,
    supplied_input: str | None, output_snapshot_sha256: str | None,
    checked_refs: list[dict], verdict: str | None, response_notes: str,
    verified_input_revision: str | None, review_receipt_path: str | None,
    writer_stopped_attested: bool, ts: int,
) -> dict:
    if action == "ack":
        if rec["kind"] in WRITABLE_HANDSHAKE_KINDS and rec["write_set"]:
            if (c1 := find_conflicting_handshake_write_claim(ledger, rec["write_set"], exclude_handshake_id=rec["handshake_id"])) is not None:
                raise RoleHandshakePolicyError(c1["code"])
            if (c2 := sweep_and_find_conflicting_scheduler_lease(handshakes_dir, ledger, rec["write_set"])) is not None:
                raise RoleHandshakePolicyError(c2["code"])
        return apply_ack_transition(rec, actor=actor, actor_role=actor_role or "", expected_revision=expected_revision, now_ts=ts)
    if action == "request_input":
        return apply_request_input_transition(rec, actor=actor, question=question or "", expected_revision=expected_revision, now_ts=ts)
    if action == "supply_input":
        return apply_supply_input_transition(rec, actor=actor, question_id=question_id or "", supplied_input=supplied_input or "", expected_revision=expected_revision, now_ts=ts)
    if action == "deliver":
        live_sha = compute_working_tree_anchor(root, rec["write_set"])["working_tree_sha256"]
        if output_snapshot_sha256 is not None and output_snapshot_sha256 != live_sha:
            raise RoleHandshakePolicyError("handshake_deliverable_drifted")
        return apply_deliver_transition(rec, actor=actor, output_snapshot_sha256=live_sha, artifact_refs=checked_refs, response_notes=response_notes, expected_revision=expected_revision, now_ts=ts)
    if action == "respond":
        v_rec, live_sha = None, None
        if rec["kind"] in WRITABLE_HANDSHAKE_KINDS and isinstance(review_receipt_path, str) and review_receipt_path.strip():
            v_rec = verify_review_receipt_file(root, eff, review_receipt_path.strip(), rec["write_set"])
            live_sha = compute_working_tree_anchor(root, rec["write_set"])["working_tree_sha256"]
            if v_rec.get("output_snapshot_sha256") != live_sha:
                raise RoleHandshakePolicyError("handshake_deliverable_drifted")
        return apply_respond_transition(
            rec, actor=actor, actor_is_owner=actor_is_owner, verdict=verdict or "", response_notes=response_notes,
            expected_revision=expected_revision, now_ts=ts, verified_input_revision=verified_input_revision,
            verified_receipt=v_rec, live_output_snapshot_sha256=live_sha)
    if action == "cancel":
        return apply_cancel_transition(rec, actor=actor, actor_is_owner=actor_is_owner, writer_stopped_attested=writer_stopped_attested, expected_revision=expected_revision, now_ts=ts)
    return apply_release_writer_transition(rec, actor=actor, actor_is_owner=actor_is_owner, expected_revision=expected_revision, now_ts=ts)
