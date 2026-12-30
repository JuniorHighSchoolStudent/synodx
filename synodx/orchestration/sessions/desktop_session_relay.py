"""Layer 4: Crash-atomic Desktop session anti-rot cutover and bounded <=4096B relay packets."""

from __future__ import annotations

import copy, hashlib, hmac, secrets, time
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.orchestration.projects.project_capability_matrix import load_model_metadata_index
from synodx.orchestration.sessions.handoff_pack_service import attach_rotation_pack_specs, verify_rotation_packs_for_records
from synodx.orchestration.sessions.handshake_evidence_verifier import (
    resolve_live_git_head, resolve_relay_manifest_path, reverify_trellis_pin, verify_disk_artifacts,
)
from synodx.policy.config.layered_config_manager import compute_effective_governance_policy_digest, load_effective_config
from synodx.policy.quorum.role_handshake_policy import (
    DEFAULT_HANDSHAKE_TTL_SEC, DEFAULT_RELAY_LAUNCH_CONTRACT, MAX_HANDSHAKE_TEXT_BYTES,
    MAX_ROTATION_SUMMARY_INPUT_BYTES, ROLE_HANDSHAKE_SCHEMA, TERMINAL_HANDSHAKE_STATES,
    WRITABLE_HANDSHAKE_KINDS, RoleHandshakePolicyError, apply_atomic_expiry_check,
    canonical_offer_fingerprint, derive_verified_session_actor,
    evaluate_desktop_session_anti_rot, require_safe_token, validate_artifact_refs,
    validate_no_raw_cot_text,
)
from synodx.runtime.paths import reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.store_handshake_events import publish_handshake_event_best_effort
from synodx.storage.ledgers.store_locked_json import atomic_write_json
from synodx.storage.ledgers.store_role_handshakes import default_handshake_ledger_path, mutate_handshake_ledger, update_session_pressure_monotonic
from synodx.storage.ledgers.store_session_thread_ledger import load_session_ledger, locked_session_ledger, save_session_ledger

RELAY_PACKET_SCHEMA = "desktop-session-relay-packet/1"


def _truncate_utf8_clean(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    return ("" if max_bytes <= 0 else encoded[:max_bytes].decode("utf-8", errors="ignore")), True


def _deterministic_relay_hid(old_sid: str, idem: str, old_hid: str) -> str:
    digest = hashlib.sha256(f"{old_sid}:{idem}:{old_hid}".encode("utf-8")).hexdigest()[:12]
    return f"hs-rot-{digest}"


def _rec_writer_sid(rec: Mapping) -> str:
    return str(rec.get("effective_writer_session_id") or (rec.get("bound_receiver") or {}).get("session_id") or "")


def _build_bounded_relay_packet(
    project_root: Path, *, rotation_id: str, project_id: str, old_session_id: str,
    next_session_id: str, handoff_grant_token: str, interaction_mode: str | None,
    permission_set: str, head_commit: str, rotation_reasons: list[str],
    relay_handshake_ids: list[str], handoff_summary: str, artifact_refs: list[dict],
) -> dict:
    clean_summary = validate_no_raw_cot_text(handoff_summary, "handoff_summary", max_bytes=MAX_ROTATION_SUMMARY_INPUT_BYTES)
    refs, inline_hids, manifest_ref = list(artifact_refs), relay_handshake_ids[:6], None
    rt_dir = resolve_project_runtime_dir(project_root)
    if len(relay_handshake_ids) > 6 or len(refs) > 4 or len(clean_summary.encode("utf-8")) > 2800:
        m_path = rt_dir / "relay-manifests" / f"{rotation_id}.json"
        try: reject_reparse_chain(m_path)
        except (OSError, ValueError) as exc: raise RoleHandshakePolicyError("unsafe_relay_manifest_path") from exc
        atomic_write_json(m_path, {
            "rotation_id": rotation_id, "old_session_id": old_session_id, "next_session_id": next_session_id,
            "head_commit": head_commit, "relay_handshake_ids": relay_handshake_ids,
            "full_summary": clean_summary, "artifact_refs": refs,
        })
        manifest_ref = {"base": "project_runtime_dir", "path": f"relay-manifests/{rotation_id}.json",
                        "sha256": hashlib.sha256(m_path.read_bytes()).hexdigest()}
    hids_csv = ",".join(inline_hids) if inline_hids else "none"
    mode_txt = interaction_mode or "auto"
    header = (
        f"[SynodX Fresh-Session Relay {rotation_id}]\n"
        f"project_id={project_id} head={head_commit}\n"
        f"replaces={old_session_id} -> session_id={next_session_id} mode={mode_txt} perm={permission_set}\n"
        f"handoff_grant_token={handoff_grant_token}\n"
        f"reasons={','.join(rotation_reasons)} relay_handshakes={hids_csv}\n"
    )
    if manifest_ref is not None:
        header += f"manifest_ref={manifest_ref['path']}@{manifest_ref['sha256'][:16]}\n"
    header += "summary:\n"
    budget = MAX_HANDSHAKE_TEXT_BYTES - len(header.encode("utf-8")) - 4
    if budget < 32:
        raise RoleHandshakePolicyError("relay_packet_metadata_overflow")
    clipped_sum, was_truncated = _truncate_utf8_clean(clean_summary, budget)
    resume_prompt = header + clipped_sum + ("\n..." if was_truncated else "")
    validate_no_raw_cot_text(resume_prompt, "resume_prompt")
    return {
        "schema": RELAY_PACKET_SCHEMA, "rotation_id": rotation_id, "project_id": project_id,
        "superseded_session_id": old_session_id, "next_session_id": next_session_id,
        "handoff_grant_token": handoff_grant_token, "interaction_mode": interaction_mode,
        "max_permission_set": permission_set, "head_commit": head_commit,
        "rotation_reasons": rotation_reasons, "relay_handshake_ids": list(relay_handshake_ids),
        "artifact_refs": refs[:4], "manifest_ref": manifest_ref,
        "summary_truncated": was_truncated, "resume_prompt": resume_prompt,
        "resume_prompt_bytes": len(resume_prompt.encode("utf-8")), "launch_contract": dict(DEFAULT_RELAY_LAUNCH_CONTRACT),
        "manual_handoff_hint": (
            f"Open a fresh Desktop session, call coop_session_register(session_id='{next_session_id}', "
            f"handoff_grant_token='{handoff_grant_token}', interaction_mode='{mode_txt}'), "
            f"then claim {hids_csv} from coop_handshake_inbox."
        ),
    }


def _mint_successor_from_claim(old_rec: Mapping, intent: Mapping, new_hid: str) -> dict:
    receiver = old_rec.get("bound_receiver") or {}
    tainted = sorted({
        *(str(f).lower() for f in (old_rec.get("tainted_author_families") or ()) if isinstance(f, str) and f.strip() and f != "unknown"),
        *([str(old_rec["from_family"]).lower()] if old_rec.get("from_family") not in (None, "unknown") else []),
        *([str(receiver["origin_family"]).lower()] if receiver.get("origin_family") not in (None, "unknown") else []),
    })
    unresolved = bool(
        old_rec.get("has_unresolved_author_family")
        or (old_rec["kind"] in WRITABLE_HANDSHAKE_KINDS and (
            old_rec.get("from_family") in (None, "unknown") or receiver.get("origin_family") in (None, "unknown")
        ))
    )
    new_kind = "review_request" if old_rec["kind"] == "review_request" else "handoff_continuation"
    idem = f"rot:{intent['rotation_id']}:{old_rec['handshake_id']}"
    ts = int(intent["created_at"])
    ttl = max(60, int(old_rec["expires_at"]) - int(old_rec["created_at"]))
    raw_qid = old_rec.get("pending_question_id")
    carried_qid = raw_qid.strip() if isinstance(raw_qid, str) and raw_qid.strip() else None
    eff_off = str(old_rec.get("effective_offerer_session_id") or old_rec["from_session_id"])
    succ = {
        "schema": ROLE_HANDSHAKE_SCHEMA, "handshake_id": new_hid, "revision": 1,
        "project_id": old_rec["project_id"], "kind": new_kind, "state": "offered",
        "claim_occupancy": "none", "idempotency_key": idem, "offer_fingerprint": "",
        "from_session_id": old_rec["from_session_id"], "effective_offerer_session_id": eff_off,
        "pending_offerer_successor": old_rec.get("pending_offerer_successor"),
        "from_family": old_rec["from_family"], "from_interaction_mode": old_rec.get("from_interaction_mode"),
        "to_role": old_rec["to_role"], "target_interaction_mode": old_rec.get("target_interaction_mode"),
        "tainted_author_families": tainted, "has_unresolved_author_family": unresolved,
        "required_capabilities": list(old_rec.get("required_capabilities") or ()),
        "summary": str(intent["summary_excerpt"]), "input_baseline_revision": old_rec["input_baseline_revision"],
        "write_set": list(old_rec.get("write_set") or ()), "target_paths": list(old_rec.get("target_paths") or ()),
        "declared_write_set_digest": old_rec["declared_write_set_digest"],
        "trellis_pin": copy.deepcopy(old_rec.get("trellis_pin")),
        "effective_policy_digest": intent["effective_policy_digest"],
        "artifact_refs": copy.deepcopy(list(intent.get("artifact_refs") or old_rec.get("artifact_refs") or ())),
        "bound_receiver": None, "input_rounds": int(old_rec.get("input_rounds", 0)),
        "pending_question_id": None, "carried_pending_question_id": carried_qid,
        "clarifications": copy.deepcopy(list(old_rec.get("clarifications") or ())),
        "delivery": None, "resolution": None, "supersedes_handshake_id": old_rec["handshake_id"],
        "created_at": ts, "expires_at": ts + min(ttl, DEFAULT_HANDSHAKE_TTL_SEC * 24),
    }
    succ["offer_fingerprint"] = canonical_offer_fingerprint({
        "kind": new_kind, "from_session_id": succ["from_session_id"], "to_role": succ["to_role"],
        "summary": succ["summary"], "input_baseline_revision": succ["input_baseline_revision"],
        "write_set": succ["write_set"], "supersedes_handshake_id": succ["supersedes_handshake_id"],
    })
    return succ


def _release_or_delegate_fence(rec: dict, *, stop_proven: bool, next_sid: str, ts: int) -> None:
    if stop_proven:
        rec.update(claim_occupancy="released", writer_released_at=ts, revision=int(rec["revision"]) + 1)
    else:
        rec["pending_writer_successor"] = next_sid


def _apply_rotation_intent_to_handshakes(h_ledger: dict, intent: Mapping) -> None:
    old_sid, next_sid = str(intent["old_session_id"]), str(intent["next_session_id"])
    stop_proven = bool(intent["writer_stopped_attested"])
    self_cutover = bool(intent.get("self_authenticated_cutover") or stop_proven)
    ts = int(intent["created_at"])
    claim_map: Mapping = intent.get("claim_to_relay_hid") or {}
    for old_hid, new_hid in sorted(claim_map.items()):
        old_rec = h_ledger["handshakes"].get(old_hid)
        if not isinstance(old_rec, dict):
            continue
        if old_rec.get("state") in ("acknowledged", "input_required") and new_hid not in h_ledger["handshakes"]:
            succ = _mint_successor_from_claim(old_rec, intent, str(new_hid))
            h_ledger["handshakes"][str(new_hid)] = succ
            h_ledger["idempotency_index"][succ["idempotency_key"]] = str(new_hid)
        if old_rec.get("state") in ("acknowledged", "input_required"):
            if old_rec.get("claim_occupancy") == "held":
                old_rec["claim_occupancy"] = "released" if stop_proven else "fenced_stop_unproven"
                if not stop_proven:
                    old_rec["pending_writer_successor"] = next_sid
            old_rec.update(state="cancelled", cancelled_reason="session_rotated", cancelled_at=ts, revision=int(old_rec["revision"]) + 1)
        elif old_rec.get("state") in ("expired", "cancelled") and old_rec.get("claim_occupancy") == "fenced_stop_unproven":
            _release_or_delegate_fence(old_rec, stop_proven=stop_proven, next_sid=next_sid, ts=ts)
    for fhid in intent.get("fenced_hids") or ():
        frec = h_ledger["handshakes"].get(fhid)
        if isinstance(frec, dict) and frec.get("claim_occupancy") == "fenced_stop_unproven":
            _release_or_delegate_fence(frec, stop_proven=stop_proven, next_sid=next_sid, ts=ts)
    for rec in h_ledger["handshakes"].values():
        if not isinstance(rec, dict):
            continue
        if rec.get("state") not in TERMINAL_HANDSHAKE_STATES:
            eff_off = str(rec.get("effective_offerer_session_id") or rec.get("from_session_id") or "")
            if eff_off == old_sid or rec.get("pending_offerer_successor") == old_sid:
                rec["pending_offerer_successor"] = next_sid
        if rec.get("claim_occupancy") in ("held", "fenced_stop_unproven"):
            if _rec_writer_sid(rec) == old_sid or rec.get("pending_writer_successor") == old_sid:
                rec["pending_writer_successor"] = next_sid
                if rec.get("state") == "delivered" and self_cutover:
                    rec["rotated_writer_stop_proven"] = True


def reconcile_pending_desktop_rotations(
    s_path: Path, s_ledger: dict, h_path: Path, *, timeout_sec: float | None = None,
) -> bool:
    """Idempotently finish interrupted Desktop session rotations and successor grant activations."""
    sessions = (s_ledger.get("sessions") or {}).values()
    pend_rot = [r for r in sessions if isinstance(r, dict) and isinstance(r.get("pending_rotation_intent"), Mapping) and r.get("rotation_completed") is not True]
    pend_act = [r for r in sessions if isinstance(r, dict) and isinstance(r.get("pending_grant_activation"), Mapping) and r["pending_grant_activation"].get("completed") is not True]
    if not pend_rot and not pend_act:
        return False

    def _fixup(h_ledger: dict) -> None:
        for s_rec in pend_rot:
            _apply_rotation_intent_to_handshakes(h_ledger, s_rec["pending_rotation_intent"])
        for s_rec in pend_act:
            act = s_rec["pending_grant_activation"]
            activate_reserved_successor_on_handshakes(h_ledger, next_session_id=str(s_rec["session_id"]), from_session_id=str(act["from_session_id"]), origin_family=str(act["origin_family"]))

    verify_rotation_packs_for_records(h_path, pend_rot)
    mutate_handshake_ledger(h_path, _fixup, timeout_sec=timeout_sec)
    for s_rec in pend_rot:
        s_rec["rotation_completed"] = True
    for s_rec in pend_act:
        s_rec["pending_grant_activation"]["completed"] = True
    save_session_ledger(s_path, s_ledger)
    return True


def activate_reserved_successor_on_handshakes(
    h_ledger: dict, *, next_session_id: str, from_session_id: str, origin_family: str,
) -> None:
    fam = str(origin_family or "unknown").strip().lower()
    for rec in h_ledger["handshakes"].values():
        if not isinstance(rec, dict):
            continue
        if rec.get("state") not in TERMINAL_HANDSHAKE_STATES and (
            rec.get("pending_offerer_successor") == next_session_id
            or str(rec.get("effective_offerer_session_id") or rec.get("from_session_id")) == from_session_id
        ):
            rec["effective_offerer_session_id"], rec["pending_offerer_successor"] = next_session_id, None
            if fam and fam != "unknown":
                rec["tainted_author_families"] = sorted({*(str(f).lower() for f in (rec.get("tainted_author_families") or ())), fam})
            elif rec.get("kind") in WRITABLE_HANDSHAKE_KINDS:
                rec["has_unresolved_author_family"] = True
        if rec.get("claim_occupancy") in ("held", "fenced_stop_unproven") and (
            rec.get("pending_writer_successor") == next_session_id or _rec_writer_sid(rec) == from_session_id
        ):
            rec["effective_writer_session_id"], rec["pending_writer_successor"] = next_session_id, None


def _verify_rotation_auth(old_rec: Mapping, rotation_auth_token: str | None, actor_is_owner: bool) -> None:
    if actor_is_owner:
        return
    expected_sha = old_rec.get("rotation_auth_sha256")
    if not isinstance(expected_sha, str) or not isinstance(rotation_auth_token, str) or not rotation_auth_token.strip():
        raise RoleHandshakePolicyError("rotation_unauthorized")
    actual_sha = hashlib.sha256(rotation_auth_token.strip().encode("utf-8")).hexdigest()
    if not hmac.compare_digest(actual_sha, expected_sha):
        raise RoleHandshakePolicyError("rotation_unauthorized")


def rotate_desktop_session(
    project_root: Path | str, *, old_session_id: str, idempotency_key: str,
    handoff_summary: str, rotation_auth_token: str | None = None,
    actor_is_owner: bool = False, writer_stopped_attested: bool = False,
    expected_handshake_revisions: Mapping[str, int] | None = None,
    artifact_refs: Sequence[Mapping] | None = None,
    observed_context_ratio: float | None = None, observed_request_bytes: int | None = None,
    now_ts: int | None = None, global_config_path: Path | None = None,
    project_config_path: Path | None = None, session_ledger_path: Path | None = None,
    handshake_ledger_path: Path | None = None,
) -> dict:
    root = Path(project_root)
    eff = load_effective_config(root, global_config_path=global_config_path, project_config_path=project_config_path)["effective"]
    old_sid = require_safe_token(old_session_id, "invalid_actor_session_id")
    idem = require_safe_token(idempotency_key, "invalid_idempotency_key")
    clean_sum = validate_no_raw_cot_text(handoff_summary, "handoff_summary", max_bytes=MAX_ROTATION_SUMMARY_INPUT_BYTES)
    checked_refs = verify_disk_artifacts(root, validate_artifact_refs(artifact_refs))
    head, policy_digest = resolve_live_git_head(root), compute_effective_governance_policy_digest(eff)
    s_path = Path(session_ledger_path) if session_ledger_path is not None else (resolve_project_runtime_dir(root) / "session-ledger.json")
    h_path = Path(handshake_ledger_path) if handshake_ledger_path is not None else default_handshake_ledger_path(root)
    if not s_path.is_file():
        raise RoleHandshakePolicyError("unregistered_actor_session")
    intent_fp = canonical_offer_fingerprint({
        "old_session_id": old_sid, "summary": clean_sum, "refs": checked_refs,
        "writer_stopped_attested": bool(writer_stopped_attested),
    })

    with locked_session_ledger(s_path):
        s_ledger = load_session_ledger(s_path)
        reconcile_pending_desktop_rotations(s_path, s_ledger, h_path)
        if old_sid in (s_ledger.get("archived_sessions") or {}):
            raise RoleHandshakePolicyError("actor_session_superseded")
        old_rec = (s_ledger.get("sessions") or {}).get(old_sid)
        if not isinstance(old_rec, dict):
            raise RoleHandshakePolicyError("unregistered_actor_session")
        if str(old_rec.get("project_id") or "") != str(eff["project_id"]):
            raise RoleHandshakePolicyError("actor_session_project_mismatch")
        _verify_rotation_auth(old_rec, rotation_auth_token, actor_is_owner)
        prior_intent = old_rec.get("pending_rotation_intent")
        if old_rec.get("status") == "superseded" or isinstance(prior_intent, Mapping):
            if isinstance(prior_intent, Mapping) and prior_intent.get("idempotency_key") == idem:
                if prior_intent.get("intent_fingerprint") != intent_fp:
                    raise RoleHandshakePolicyError("rotation_idempotency_conflict")
                return copy.deepcopy(old_rec["relay_packet"])
            raise RoleHandshakePolicyError("actor_session_superseded")
        profile = load_model_metadata_index(root).get((old_rec["pool"], old_rec["model"]))
        actor = derive_verified_session_actor(old_rec, expected_project_id=str(eff["project_id"]), effective_config=eff, model_profile=profile)
        ts = int(time.time()) if now_ts is None else int(now_ts)
        claim_to_relay, fenced_hids, reasons = _inspect_claims_before_cutover(
            root, eff, h_path, old_sid, actor, idem, ts,
            writer_stopped_attested=writer_stopped_attested, actor_is_owner=actor_is_owner,
            expected_revs=expected_handshake_revisions,
            context_ratio=observed_context_ratio, request_bytes=observed_request_bytes,
        )
        rot_id = f"rot-{hashlib.sha256(f'{old_sid}:{idem}'.encode('utf-8')).hexdigest()[:12]}"
        next_sid = f"{old_sid[:32]}-r{len(s_ledger['rotation_reservations']) + 1}-{secrets.token_hex(4)}"
        grant_token = secrets.token_hex(16)
        grant_sha = hashlib.sha256(grant_token.encode("utf-8")).hexdigest()
        relay_hids = [claim_to_relay[k] for k in sorted(claim_to_relay)]
        packet = _build_bounded_relay_packet(
            root, rotation_id=rot_id, project_id=str(eff["project_id"]),
            old_session_id=old_sid, next_session_id=next_sid, handoff_grant_token=grant_token,
            interaction_mode=actor.get("interaction_mode"), permission_set=actor["permission_set"],
            head_commit=head, rotation_reasons=reasons, relay_handshake_ids=relay_hids,
            handoff_summary=clean_sum, artifact_refs=checked_refs,
        )
        sum_excerpt, _ = _truncate_utf8_clean(clean_sum, 1024)
        intent = {
            "rotation_id": rot_id, "idempotency_key": idem, "intent_fingerprint": intent_fp,
            "old_session_id": old_sid, "next_session_id": next_sid, "head_commit": head,
            "writer_stopped_attested": bool(writer_stopped_attested),
            "self_authenticated_cutover": bool(not actor_is_owner or writer_stopped_attested),
            "claim_to_relay_hid": claim_to_relay, "fenced_hids": fenced_hids,
            "summary_excerpt": sum_excerpt, "artifact_refs": checked_refs,
            "effective_policy_digest": policy_digest, "created_at": ts,
        }
        attach_rotation_pack_specs(root, eff, h_path, intent, summary=clean_sum, artifact_refs=checked_refs)
        old_rec.update(status="superseded", superseded_by=next_sid, superseded_at=ts,
                       pending_rotation_intent=intent, rotation_completed=False, relay_packet=packet)
        s_ledger["rotation_reservations"][next_sid] = {
            "next_session_id": next_sid, "from_session_id": old_sid, "project_id": str(eff["project_id"]),
            "handoff_grant_sha256": grant_sha, "max_permission_set": actor["permission_set"], "created_at": ts, "consumed": False,
        }
        save_session_ledger(s_path, s_ledger)
        reconcile_pending_desktop_rotations(s_path, s_ledger, h_path)
    publish_handshake_event_best_effort(
        root, event_type="session_rotated", project_id=str(eff["project_id"]), actor_session_id=old_sid,
        state="superseded", commit_sha=head, next_session_id=next_sid, timestamp=ts, events_path=h_path.parent / "events.jsonl",
    )
    return copy.deepcopy(packet)


def _inspect_claims_before_cutover(
    root: Path, eff: Mapping, h_path: Path, old_sid: str, actor: Mapping, idem: str, ts: int, *,
    writer_stopped_attested: bool, actor_is_owner: bool,
    expected_revs: Mapping[str, int] | None, context_ratio: float | None, request_bytes: int | None,
) -> tuple[dict[str, str], list[str], list[str]]:
    has_pressure = context_ratio is not None or request_bytes is not None

    def _scan(h_ledger: dict):
        try:
            tel = update_session_pressure_monotonic(h_ledger, old_sid, context_ratio=context_ratio, request_bytes=request_bytes)
        except ValueError as err:
            raise RoleHandshakePolicyError(str(err)) from err
        try:
            verdict = evaluate_desktop_session_anti_rot(actor, tel, eff.get("session_rotation_policy"), now_ts=ts)
            reasons = list(verdict["reasons"]) or ["proactive_manual_rotation"]
            mapping: dict[str, str] = {}
            fenced_hids: list[str] = []
            for hid in sorted(h_ledger["handshakes"]):
                rec = h_ledger["handshakes"][hid]
                apply_atomic_expiry_check(rec, ts)
                if _rec_writer_sid(rec) != old_sid:
                    continue
                if rec.get("state") in ("expired", "cancelled") and rec.get("claim_occupancy") == "fenced_stop_unproven":
                    if not writer_stopped_attested and not actor_is_owner:
                        raise RoleHandshakePolicyError("rotation_requires_writer_stop_attestation")
                    fenced_hids.append(hid)
                    continue
                if rec.get("state") not in ("acknowledged", "input_required"):
                    continue
                if isinstance(expected_revs, Mapping) and hid in expected_revs:
                    if expected_revs[hid] != int(rec["revision"]):
                        raise RoleHandshakePolicyError("handshake_cas_conflict")
                elif rec["kind"] in WRITABLE_HANDSHAKE_KINDS and not actor_is_owner:
                    raise RoleHandshakePolicyError("rotation_expected_revisions_required")
                if rec["kind"] in WRITABLE_HANDSHAKE_KINDS:
                    if str(eff.get("mode")) == "observe":
                        raise RoleHandshakePolicyError("project_observe_only")
                    if not writer_stopped_attested and not actor_is_owner:
                        raise RoleHandshakePolicyError("rotation_requires_writer_stop_attestation")
                reverify_trellis_pin(root, rec.get("trellis_pin"))
                mapping[hid] = _deterministic_relay_hid(old_sid, idem, hid)
            return mapping, fenced_hids, reasons
        except RoleHandshakePolicyError as err:
            if has_pressure:
                return None, err
            raise

    _, result = mutate_handshake_ledger(h_path, _scan)
    return result
