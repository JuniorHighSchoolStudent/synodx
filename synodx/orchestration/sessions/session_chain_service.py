"""Layer 4: idempotent ``session-chain/1`` ledger, CAS advancement, and recovery."""

from __future__ import annotations

import copy
import hashlib
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.orchestration.sessions.handoff_pack_service import (
    _derive_pack_hid, emit_handoff_pack, recover_handoff_pack_ref,
)
from synodx.policy.config.layered_config_manager import load_effective_config
from synodx.policy.config.owner_elevation_guard import (
    OwnerElevationError,
    verify_owner_chain_recovery,
)
from synodx.policy.lifecycle.session_chain_policy import (
    HOLD_CHAIN_STATES,
    MAX_CHAIN_WATCH_TIMEOUT_SEC,
    SESSION_CHAIN_SCHEMA,
    SessionChainPolicyError,
    TERMINAL_CHAIN_STATES,
    decide_chain_post_expiry_exit,
    evaluate_exit_predicates,
    evaluate_triple_quiescence,
    validate_chain_transition,
)
from synodx.runtime.adapters.host_completion_adapter import probe_host_session_completion
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_handshake_events import publish_handshake_event_best_effort
from synodx.storage.ledgers.store_locked_json import atomic_write_json, locked_file

DEFAULT_CHAIN_TTL_SEC = 3600


def session_chain_ledger_path(project_root: Path | str) -> Path:
    return resolve_project_runtime_dir(Path(project_root)) / "handshakes" / "session-chains.json"


def _load_chains(path: Path) -> dict:
    if not path.is_file():
        return {"schema": SESSION_CHAIN_SCHEMA, "chains": {}}
    import json
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise SessionChainPolicyError("session_chain_ledger_corrupt", status_code=500) from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("chains"), dict):
        raise SessionChainPolicyError("session_chain_ledger_corrupt", status_code=500)
    return doc


def _save_chains(path: Path, doc: dict) -> None:
    atomic_write_json(path, doc, prefix=".chains-", indent=2, sort_keys=True, trailing_newline=True)


def _derive_chain_id(project_id: str, upstream_hid: str, hop: int) -> str:
    digest = hashlib.sha256(f"{project_id}:{upstream_hid}:{hop}".encode("utf-8")).hexdigest()[:12]
    return f"chn-{digest}"


def _derive_op_key(chain_id: str, hop: int, intent_digest: str) -> str:
    return f"op-{hashlib.sha256(f'{chain_id}:{hop}:{intent_digest}'.encode('utf-8')).hexdigest()[:16]}"


def arm_session_chain(
    project_root: Path | str,
    *,
    upstream_handshake_id: str,
    target_to_role: str,
    summary: str,
    write_set: Sequence[str] | None = None,
    tainted_author_families: Sequence[str] | None = None,
    stage_exit_predicates: Sequence[Mapping] | None = None,
    hop: int = 1,
    max_chain_hops: int = 4,
    ttl_sec: int = DEFAULT_CHAIN_TTL_SEC,
    chain_id: str | None = None,
    host_adapter_id: str | None = None,
    upstream_session_id: str | None = None,
    now_ts: int | None = None,
    global_config_path: Path | None = None,
    project_config_path: Path | None = None,
    owner_key_path: Path | None = None,
) -> dict:
    """Idempotently arm a ``session-chain/1`` contract (requires ``mode="active"``)."""
    root = Path(project_root).resolve()
    eff = load_effective_config(
        root, global_config_path=global_config_path,
        project_config_path=project_config_path, owner_key_path=owner_key_path)["effective"]
    if str(eff.get("mode")) != "active":
        raise SessionChainPolicyError("project_observe_only", status_code=403)
    if type(hop) is not int or hop < 1 or type(max_chain_hops) is not int or max_chain_hops < 1:
        raise SessionChainPolicyError("invalid_chain_hops", status_code=400)
    if type(ttl_sec) is not int or ttl_sec <= 0:
        raise SessionChainPolicyError("invalid_chain_ttl", status_code=400)
    ts = int(time.time()) if now_ts is None else int(now_ts)
    pid = str(eff["project_id"])
    cid = str(chain_id).strip() if chain_id else _derive_chain_id(pid, upstream_handshake_id, hop)
    intent_id = f"int-{cid}-h{hop}"
    intent_digest = hashlib.sha256(
        f"{pid}:{upstream_handshake_id}:{target_to_role}:{summary}".encode("utf-8")
    ).hexdigest()
    op_key = _derive_op_key(cid, hop, intent_digest)
    l_path = session_chain_ledger_path(root)
    with locked_file(l_path, lock_error_factory=lambda: SessionChainPolicyError("chain_lock_failed")):
        doc = _load_chains(l_path)
        existing = doc["chains"].get(cid)
        if isinstance(existing, dict):
            if existing.get("state") in TERMINAL_CHAIN_STATES:
                raise SessionChainPolicyError("chain_terminal_resubmit_forbidden")
            return copy.deepcopy(existing)
        record = {
            "schema": SESSION_CHAIN_SCHEMA,
            "chain_id": cid,
            "project_id": pid,
            "state": "armed",
            "hold_active": False,
            "upstream_handshake_id": str(upstream_handshake_id),
            "upstream_session_id": upstream_session_id,
            "host_adapter_id": host_adapter_id,
            "target_to_role": str(target_to_role),
            "summary": str(summary),
            "write_set": list(write_set or ()),
            "tainted_author_families": sorted({str(f).lower() for f in (tainted_author_families or ()) if str(f).strip()}),
            "stage_exit_predicates": [dict(p) for p in (stage_exit_predicates or ())],
            "hop": hop,
            "max_chain_hops": max_chain_hops,
            "operation_key": op_key,
            "intent_id": intent_id,
            "intent_digest": intent_digest,
            "quiescence_epoch": 1,
            "side_effect_result": None,
            "reconciled_after_expiry": False,
            "created_at": ts,
            "expires_at": ts + ttl_sec,
            "updated_at": ts,
        }
        doc["chains"][cid] = record
        _save_chains(l_path, doc)
    publish_handshake_event_best_effort(
        root, event_type="session_chain_armed", project_id=pid,
        actor_session_id=str(upstream_session_id or "scheduler"),
        state="armed", timestamp=ts,
    )
    return copy.deepcopy(record)


def _record_escalation(doc: dict, l_path: Path, rec: dict, reason: str, ts: int) -> dict:
    validate_chain_transition(rec["state"], "escalation_required")
    rec.update(state="escalation_required", hold_active=False, escalation_reason=reason, updated_at=ts)
    _save_chains(l_path, doc)
    return copy.deepcopy(rec)


def _is_committed_result(rec: Mapping, candidate: Mapping | None = None) -> tuple[bool, Mapping | None]:
    committed = candidate if isinstance(candidate, Mapping) else rec.get("side_effect_result")
    ok = (isinstance(committed, Mapping)
          and committed.get("operation_key") == rec.get("operation_key")
          and bool(committed.get("handshake_id")))
    return ok, (committed if ok else None)


def _resolve_hold_chain_state(root: Path, doc: dict, l_path: Path, rec: dict, ts: int) -> dict:
    is_committed, ref = _is_committed_result(rec)
    if not is_committed:
        try:
            disk_ref = recover_handoff_pack_ref(root, expected_handshake_id=rec.get("expected_handshake_id"), operation_key=str(rec["operation_key"]), project_id=str(rec["project_id"]), to_role=str(rec["target_to_role"]), baseline_commit=rec.get("expected_baseline_commit"), write_set=rec.get("write_set") or (), fallback_ts=ts)
        except ValueError:
            return copy.deepcopy(rec)
        if disk_ref is not None:
            is_committed, ref = True, disk_ref
    if is_committed and ref is not None:
        target, after_expiry = decide_chain_post_expiry_exit(
            side_effect_committed=True, now_ts=ts, expires_at=int(rec["expires_at"]))
        validate_chain_transition(rec["state"], target)
        rec.update(state=target, hold_active=False, side_effect_result=dict(ref),
                   reconciled_after_expiry=after_expiry, updated_at=ts)
        _save_chains(l_path, doc)
        return copy.deepcopy(rec)
    if ts >= int(rec["expires_at"]):
        validate_chain_transition(rec["state"], "expired")
        rec.update(state="expired", hold_active=False, reconciled_after_expiry=False, updated_at=ts)
        _save_chains(l_path, doc)
    return copy.deepcopy(rec)


def _emit_chain_pack_or_hold(root: Path, l_path: Path, chain_id: str, rec: Mapping, ts: int,
                             global_config_path: Path | None, project_config_path: Path | None) -> dict:
    try:
        return emit_handoff_pack(
            root, kind="handoff_continuation", to_role=rec["target_to_role"],
            summary=rec["summary"], write_set=rec["write_set"],
            tainted_author_families=rec["tainted_author_families"],
            stage_exit_predicates=rec["stage_exit_predicates"],
            handshake_id=rec.get("expected_handshake_id"),
            baseline_commit=rec.get("expected_baseline_commit"),
            idempotency_key=rec["operation_key"], now_ts=ts,
            global_config_path=global_config_path, project_config_path=project_config_path,
        )
    except Exception as exc:
        with locked_file(l_path, lock_error_factory=lambda: SessionChainPolicyError("chain_lock_failed")):
            doc = _load_chains(l_path)
            live = doc["chains"].get(chain_id)
            if isinstance(live, dict) and live.get("state") == "advancing":
                validate_chain_transition("advancing", "reconcile_required")
                live.update(state="reconcile_required", hold_active=True,
                            last_error=f"{type(exc).__name__}:{str(exc)[:200]}", updated_at=ts)
                _save_chains(l_path, doc)
        raise


def advance_session_chain(
    project_root: Path | str,
    chain_id: str,
    *,
    protocol_terminal: bool = False,
    upstream_failed_or_blocked: bool = False,
    observed_predicates: Mapping | None = None,
    host_conversations: Sequence[Mapping] | None = None,
    require_host_idle: bool = False,
    held_write_claims: int = 0,
    fenced_write_claims: int = 0,
    active_attempts: int = 0,
    quiet_elapsed_sec: float = 0.0,
    quiet_window_sec: float = 5.0,
    observed_epoch: int | None = None,
    simulate_crash_before_post_cas: bool = False,
    now_ts: int | None = None,
    global_config_path: Path | None = None,
    project_config_path: Path | None = None,
    owner_key_path: Path | None = None,
) -> dict:
    """Execute fail-closed triple-quiescence gate and CAS ``armed -> advancing -> advanced``."""
    root = Path(project_root).resolve()
    eff = load_effective_config(
        root, global_config_path=global_config_path,
        project_config_path=project_config_path, owner_key_path=owner_key_path)["effective"]
    if str(eff.get("mode")) != "active":
        raise SessionChainPolicyError("project_observe_only", status_code=403)
    ts = int(time.time()) if now_ts is None else int(now_ts)
    l_path = session_chain_ledger_path(root)
    with locked_file(l_path, lock_error_factory=lambda: SessionChainPolicyError("chain_lock_failed")):
        doc = _load_chains(l_path)
        rec = doc["chains"].get(chain_id)
        if not isinstance(rec, dict):
            raise SessionChainPolicyError("session_chain_not_found", status_code=404)
        if str(rec.get("project_id") or "") != str(eff.get("project_id") or ""):
            raise SessionChainPolicyError("chain_project_identity_mismatch", status_code=409)
        if rec["state"] in TERMINAL_CHAIN_STATES:
            raise SessionChainPolicyError("chain_terminal_resubmit_forbidden")
        if rec["state"] in HOLD_CHAIN_STATES:
            return _resolve_hold_chain_state(root, doc, l_path, rec, ts)
        if ts >= int(rec["expires_at"]):
            validate_chain_transition(rec["state"], "expired")
            rec.update(state="expired", hold_active=False, updated_at=ts)
            _save_chains(l_path, doc)
            return copy.deepcopy(rec)
        if upstream_failed_or_blocked:
            return _record_escalation(doc, l_path, rec, "upstream_blocked_or_failed", ts)
        if int(rec["hop"]) > int(rec["max_chain_hops"]):
            return _record_escalation(doc, l_path, rec, "max_chain_hops_exceeded", ts)
        preds_ok, failed_preds = evaluate_exit_predicates(
            list(rec.get("stage_exit_predicates") or ()), observed_predicates)
        if not preds_ok:
            return _record_escalation(doc, l_path, rec, f"exit_predicates_failed:{','.join(failed_preds)}", ts)
        probe = probe_host_session_completion(
            rec.get("host_adapter_id"), str(rec.get("upstream_session_id") or ""),
            host_conversations=host_conversations)
        quiescence = evaluate_triple_quiescence(
            protocol_terminal=protocol_terminal, host_state=probe["host_state"],
            require_host_idle=require_host_idle,
            active_background_tasks=probe["active_background_tasks"],
            held_write_claims=held_write_claims, fenced_write_claims=fenced_write_claims,
            active_attempts=active_attempts, quiet_elapsed_sec=quiet_elapsed_sec,
            quiet_window_sec=quiet_window_sec, expected_epoch=int(rec["quiescence_epoch"]),
            observed_epoch=int(rec["quiescence_epoch"] if observed_epoch is None else observed_epoch),
        )
        rec["last_quiescence"] = quiescence
        if not quiescence["quiescent"]:
            _save_chains(l_path, doc)
            return copy.deepcopy(rec)
        from synodx.orchestration.sessions.handshake_evidence_verifier import resolve_live_git_head
        frozen_head = resolve_live_git_head(root)
        expected_hid = _derive_pack_hid(str(rec["project_id"]), "handoff_continuation", frozen_head, str(rec["target_to_role"]), rec.get("write_set") or (), str(rec["operation_key"]), str(rec["summary"]))
        validate_chain_transition(rec["state"], "advancing")
        rec.update(state="advancing", hold_active=True, updated_at=ts, expected_baseline_commit=frozen_head, expected_handshake_id=expected_hid)
        _save_chains(l_path, doc)
    pack = _emit_chain_pack_or_hold(root, l_path, chain_id, rec, ts,
                                    global_config_path, project_config_path)
    result_ref = {
        "operation_key": rec["operation_key"],
        "handshake_id": pack["handshake_id"],
        "pack_path": pack["pack_path"],
        "pack_file_sha256": pack["pack_file_sha256"],
        "committed_at": ts,
    }
    if simulate_crash_before_post_cas:
        return {"state": "advancing", "hold_active": True, "side_effect_result": result_ref}
    with locked_file(l_path, lock_error_factory=lambda: SessionChainPolicyError("chain_lock_failed")):
        doc = _load_chains(l_path)
        live = doc["chains"].get(chain_id)
        if not isinstance(live, dict) or live.get("state") != "advancing":
            raise SessionChainPolicyError("chain_post_commit_cas_conflict")
        validate_chain_transition("advancing", "advanced")
        live.update(state="advanced", hold_active=False, side_effect_result=result_ref, updated_at=ts)
        _save_chains(l_path, doc)
        return copy.deepcopy(live)


def reconcile_session_chain(
    project_root: Path | str,
    chain_id: str,
    *,
    recorded_result: Mapping | None = None,
    owner_proof: Mapping | None = None,
    now_ts: int | None = None,
    owner_key_path: Path | None = None,
) -> dict:
    """Reconcile ``advancing``/``reconcile_required`` strictly honoring R12 ``SUP-1-R1-1``."""
    root = Path(project_root).resolve()
    ts = int(time.time()) if now_ts is None else int(now_ts)
    l_path = session_chain_ledger_path(root)
    with locked_file(l_path, lock_error_factory=lambda: SessionChainPolicyError("chain_lock_failed")):
        doc = _load_chains(l_path)
        rec = doc["chains"].get(chain_id)
        if not isinstance(rec, dict):
            raise SessionChainPolicyError("session_chain_not_found", status_code=404)
        if rec["state"] in TERMINAL_CHAIN_STATES:
            return copy.deepcopy(rec)
        if rec["state"] not in HOLD_CHAIN_STATES:
            raise SessionChainPolicyError("chain_not_in_reconcile_state")
        committed = recorded_result if isinstance(recorded_result, Mapping) else rec.get("side_effect_result")
        is_committed = (
            isinstance(committed, Mapping)
            and committed.get("operation_key") == rec.get("operation_key")
            and bool(committed.get("handshake_id"))
        )
        target, after_expiry = decide_chain_post_expiry_exit(
            side_effect_committed=is_committed, now_ts=ts, expires_at=int(rec["expires_at"]))
        if not is_committed and target != "expired":
            try:
                verify_owner_chain_recovery(
                    root, owner_proof, chain_id=chain_id, hop=int(rec["hop"]),
                    operation_key=str(rec["operation_key"]), intent_id=str(rec["intent_id"]),
                    intent_digest=str(rec["intent_digest"]), now_ts=ts, key_path=owner_key_path)
            except OwnerElevationError as exc:
                raise SessionChainPolicyError(exc.code, status_code=403) from None
            target, after_expiry = "escalation_required", False
        validate_chain_transition(rec["state"], target)
        patch = {"state": target, "hold_active": False, "updated_at": ts, "reconciled_after_expiry": after_expiry}
        if is_committed:
            patch["side_effect_result"] = dict(committed)
        elif target == "escalation_required":
            patch["escalation_reason"] = "owner_recovered_uncommitted"
        rec.update(patch)
        _save_chains(l_path, doc)
        return copy.deepcopy(rec)


def watch_session_chain_once(project_root: Path | str, chain_id: str, *,
                             timeout_sec: float = 30.0, poll_interval_sec: float = 0.2,
                             **advance_kwargs) -> dict:
    """Bounded single-poll watcher (clamped ``<= 300s``)."""
    bounded = max(0.0, min(float(timeout_sec), MAX_CHAIN_WATCH_TIMEOUT_SEC))
    interval = max(0.05, min(float(poll_interval_sec), 5.0))
    deadline = time.monotonic() + bounded
    while True:
        res = advance_session_chain(project_root, chain_id, **advance_kwargs)
        if res.get("state") != "armed" or time.monotonic() >= deadline:
            return res
        time.sleep(interval)


def summarize_session_chains(project_root: Path | str, *, now_ts: int | None = None) -> dict:
    """Read-only zero-create summary for Dashboard ``multi_agent_collaboration``."""
    l_path = session_chain_ledger_path(project_root)
    if not l_path.is_file():
        return {"total": 0, "by_state": {}, "hold_count": 0, "escalation_count": 0, "stale_expired_count": 0}
    try:
        doc = _load_chains(l_path)
    except SessionChainPolicyError:
        return {"total": 0, "by_state": {}, "hold_count": 0, "escalation_count": 0, "stale_expired_count": 0, "status": "corrupt"}
    counts: dict[str, int] = {}
    holds, escalations, stale_expired = 0, 0, 0
    for rec in doc["chains"].values():
        if not isinstance(rec, Mapping):
            continue
        st = str(rec.get("state") or "unknown")
        if st in ("escalation_required", "armed") and type(exp := rec.get("expires_at")) is int and 0 < exp < int(time.time() if now_ts is None else now_ts):
            stale_expired += 1; continue
        counts[st] = counts.get(st, 0) + 1
        if rec.get("hold_active") is True or st in HOLD_CHAIN_STATES:
            holds += 1
        if st == "escalation_required":
            escalations += 1
    return {"total": sum(counts.values()), "by_state": counts, "hold_count": holds, "escalation_count": escalations, "stale_expired_count": stale_expired}
