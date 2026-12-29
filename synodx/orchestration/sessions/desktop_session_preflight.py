"""Layer 4: Brand-neutral 4D conflict preflight for fresh unarchived idle Desktop sessions."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.orchestration.sessions.desktop_session_registration import default_session_ledger_path
from synodx.orchestration.sessions.desktop_session_relay import reconcile_pending_desktop_rotations
from synodx.policy.config.layered_config_manager import load_effective_config
from synodx.policy.config.skill_binding_policy import PERMISSION_RANK
from synodx.policy.quorum.role_handshake_policy import (
    ACTIVE_CLAIM_OCCUPANCIES,
    DEFAULT_RELAY_LAUNCH_CONTRACT,
    HOST_ACTIVE_RUN_STATES,
    RoleHandshakePolicyError,
    apply_atomic_expiry_check,
)
from synodx.runtime.io_primitives import is_attempt_record_in_flight
from synodx.runtime.paths import reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.fencing.disjoint_writeset_claims import (
    ClaimConflictError,
    normalize_writeset,
    writesets_overlap,
)
from synodx.storage.ledgers.store_role_handshakes import (
    default_handshake_ledger_path,
    settle_handshake_ledger_if_dirty,
)
from synodx.storage.ledgers.store_session_thread_ledger import (
    load_session_ledger,
    locked_session_ledger,
)

DESKTOP_PREFLIGHT_SCHEMA = "desktop-session-preflight/1"


def _scan_session_dimension(
    s_ledger: Mapping, project_id: str, caller_sid: str | None, caller_native: str | None,
) -> dict:
    active_rows, other_writers, native_map, dup_natives = [], [], {}, []
    for sid, rec in sorted((s_ledger.get("sessions") or {}).items()):
        if not isinstance(rec, Mapping) or rec.get("project_id") != project_id:
            continue
        if rec.get("status") == "superseded" or rec.get("pending_rotation_intent") is not None:
            continue
        perm = str(rec.get("permission_set") or "readonly")
        nat = rec.get("native_session_id")
        clean_nat = nat.strip() if isinstance(nat, str) and nat.strip() else None
        row = {
            "session_id": sid, "interaction_mode": rec.get("interaction_mode"),
            "permission_set": perm, "native_session_id": clean_nat,
            "pool": rec.get("pool"), "model": rec.get("model"),
        }
        active_rows.append(row)
        if clean_nat is not None:
            if clean_nat in native_map:
                dup_natives.append({"native_session_id": clean_nat, "sessions": [native_map[clean_nat], sid]})
            else:
                native_map[clean_nat] = sid
        is_caller = (caller_sid and sid == caller_sid) or (caller_native and clean_nat == caller_native)
        if not is_caller and PERMISSION_RANK.get(perm, 0) >= PERMISSION_RANK["workspace_write"]:
            other_writers.append(row)
    pending_res = [
        {
            "next_session_id": rid, "from_session_id": r.get("from_session_id"),
            "max_permission_set": r.get("max_permission_set"), "created_at": r.get("created_at"),
        }
        for rid, r in sorted((s_ledger.get("rotation_reservations") or {}).items())
        if isinstance(r, Mapping) and r.get("project_id") == project_id and r.get("consumed") is not True
    ]
    return {
        "active_sessions": active_rows,
        "other_active_writable_sessions": other_writers,
        "duplicate_native_bindings": dup_natives,
        "pending_relay_reservations": pending_res,
    }


def _scan_handshake_dimension(
    h_ledger: Mapping, norm_ws: tuple[str, ...], ts: int,
) -> dict:
    held, fenced, ws_conflicts, live_leases = [], [], [], []
    for hid, rec in sorted((h_ledger.get("handshakes") or {}).items()):
        if not isinstance(rec, Mapping):
            continue
        view = dict(rec)
        apply_atomic_expiry_check(view, ts)
        occ = view.get("claim_occupancy")
        if occ not in ACTIVE_CLAIM_OCCUPANCIES:
            continue
        rec_ws = list(view.get("write_set") or ())
        item = {
            "handshake_id": hid, "state": view.get("state"),
            "claim_occupancy": occ, "write_set": rec_ws,
            "writer_session_id": view.get("effective_writer_session_id")
            or (view.get("bound_receiver") or {}).get("session_id"),
        }
        (fenced if occ == "fenced_stop_unproven" else held).append(item)
        if norm_ws and rec_ws and writesets_overlap(norm_ws, rec_ws):
            ws_conflicts.append(item)
    for lid, lrec in sorted((h_ledger.get("scheduler_leases") or {}).items()):
        if not isinstance(lrec, Mapping):
            continue
        live_leases.append({
            "lease_id": lid, "owner_pid": lrec.get("owner_pid"),
            "write_set": list(lrec.get("write_set") or ()),
        })
    return {
        "held_claims": held, "fenced_stop_unproven_claims": fenced,
        "live_scheduler_leases": live_leases, "target_writeset_conflicts": ws_conflicts,
    }


def _scan_active_attempts(runtime_dir: Path, *, pid_probe_fn=None) -> dict:
    att_dir = runtime_dir / "active-attempts"
    if not att_dir.is_dir():
        return {"in_flight_attempts": [], "stale_attempt_file_count": 0}
    reject_reparse_chain(att_dir)
    in_flight: list[dict] = []
    stale_count = 0
    for entry in sorted(att_dir.iterdir(), key=lambda p: p.name):
        if entry.name.endswith(".lock"):
            continue
        try:
            reject_reparse_chain(entry)
            if not entry.is_file():
                continue
            if entry.name.endswith(".tmp"):
                stale_count += 1
                continue
            rec = json.loads(entry.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
            in_flight.append({"file": entry.name, "reason": "unreadable_attempt_record"})
            continue
        if not isinstance(rec, Mapping) or rec.get("schema") != "registered-attempt-launch/1":
            in_flight.append({"file": entry.name, "reason": "unknown_attempt_schema"})
            continue
        active, reason = is_attempt_record_in_flight(rec, probe_fn=pid_probe_fn)
        if active:
            in_flight.append({
                "attempt_id": rec.get("attempt_id"), "owner_pid": rec.get("owner_pid"),
                "worktree_path": rec.get("worktree_path"), "reason": reason,
            })
        else:
            stale_count += 1
    return {"in_flight_attempts": in_flight, "stale_attempt_file_count": stale_count}


def _scan_host_conversations(
    host_conversations: Sequence[Mapping] | None, caller_native: str | None,
) -> dict:
    if host_conversations is None:
        return {
            "inspected": False, "caller_host_active": False,
            "external_active_conversations": [], "archived_relay_targets": [],
        }
    if not isinstance(host_conversations, Sequence) or isinstance(host_conversations, (str, bytes)):
        raise RoleHandshakePolicyError("invalid_host_conversations")
    ext_active, archived_targets = [], []
    caller_host_active = False
    for raw in host_conversations:
        if not isinstance(raw, Mapping):
            raise RoleHandshakePolicyError("invalid_host_conversation_entry")
        nid = str(raw.get("native_session_id") or raw.get("id") or "").strip()
        rstate = str(raw.get("run_state") or raw.get("runState") or "").strip()
        archived = bool(raw.get("archived", False))
        item = {"native_session_id": nid, "run_state": rstate, "archived": archived, "title": raw.get("title")}
        if raw.get("is_relay_target") is True and archived:
            archived_targets.append(item)
        if nid and nid == caller_native:
            if rstate.lower() in HOST_ACTIVE_RUN_STATES:
                caller_host_active = True
            continue
        if rstate.lower() in HOST_ACTIVE_RUN_STATES:
            ext_active.append(item)
    return {
        "inspected": True,
        "caller_host_active": caller_host_active,
        "external_active_conversations": ext_active,
        "archived_relay_targets": archived_targets,
    }


def inspect_desktop_session_preflight(
    project_root: Path | str, *, caller_session_id: str | None = None,
    caller_native_session_id: str | None = None,
    target_write_set: Sequence[str] | None = None,
    host_conversations: Sequence[Mapping] | None = None,
    caller_is_running: bool = True, now_ts: int | None = None,
    pid_probe_fn=None, global_config_path: Path | None = None,
    project_config_path: Path | None = None,
    session_ledger_path: Path | None = None,
    handshake_ledger_path: Path | None = None,
) -> dict:
    """Inspect 4D concurrency & write-lock state before launching/resuming a Desktop session."""
    root = Path(project_root)
    eff = load_effective_config(
        root, global_config_path=global_config_path, project_config_path=project_config_path
    )["effective"]
    project_id = str(eff["project_id"])
    ts = int(time.time()) if now_ts is None else int(now_ts)
    try:
        norm_ws = normalize_writeset(target_write_set) if target_write_set else ()
    except ClaimConflictError as exc:
        raise RoleHandshakePolicyError("invalid_handshake_writeset", exc.code) from exc
    caller_sid = caller_session_id.strip() if isinstance(caller_session_id, str) and caller_session_id.strip() else None
    caller_nat = caller_native_session_id.strip() if isinstance(caller_native_session_id, str) and caller_native_session_id.strip() else None
    rt_dir = resolve_project_runtime_dir(root)
    s_path = Path(session_ledger_path) if session_ledger_path is not None else default_session_ledger_path(root)
    h_path = Path(handshake_ledger_path) if handshake_ledger_path is not None else default_handshake_ledger_path(root)

    if s_path.is_file():
        with locked_session_ledger(s_path):
            s_ledger = load_session_ledger(s_path)
            if h_path.is_file():
                reconcile_pending_desktop_rotations(s_path, s_ledger, h_path)
            s_dim = _scan_session_dimension(s_ledger, project_id, caller_sid, caller_nat)
            h_ledger = (
                settle_handshake_ledger_if_dirty(h_path, apply_atomic_expiry_check, ts)
                if h_path.is_file() else {}
            )
            h_dim = _scan_handshake_dimension(h_ledger, norm_ws, ts)
    else:
        s_dim = _scan_session_dimension({}, project_id, caller_sid, caller_nat)
        h_ledger = (
            settle_handshake_ledger_if_dirty(h_path, apply_atomic_expiry_check, ts)
            if h_path.is_file() else {}
        )
        h_dim = _scan_handshake_dimension(h_ledger, norm_ws, ts)

    att_dim = _scan_active_attempts(rt_dir, pid_probe_fn=pid_probe_fn)
    host_dim = _scan_host_conversations(host_conversations, caller_nat)
    reasons: list[str] = []
    if host_dim["external_active_conversations"]:
        reasons.append("external_host_conversation_active")
    if host_dim["archived_relay_targets"]:
        reasons.append("relay_target_conversation_archived")
    if h_dim["fenced_stop_unproven_claims"]:
        reasons.append("handshake_writer_stop_unproven")
    if h_dim["target_writeset_conflicts"]:
        reasons.append("handshake_writeset_conflict")
    if h_dim["live_scheduler_leases"]:
        reasons.append("scheduler_active_lease")
    if att_dim["in_flight_attempts"]:
        reasons.append("active_attempt_in_flight")
    if s_dim["duplicate_native_bindings"]:
        reasons.append("duplicate_native_session_binding")
    if norm_ws and str(eff.get("mode")) == "observe":
        reasons.append("project_observe_only")

    safe_idle = not reasons
    effective_caller_running = bool(caller_is_running or host_dim.get("caller_host_active"))
    safe_auto_prompt = bool(
        safe_idle and not effective_caller_running
        and not h_dim["held_claims"]
        and not s_dim["other_active_writable_sessions"]
    )
    return {
        "schema": DESKTOP_PREFLIGHT_SCHEMA,
        "project_id": project_id,
        "project_mode": str(eff.get("mode")),
        "checked_at": ts,
        "safe_to_launch_idle_relay": safe_idle,
        "safe_to_auto_execute_prompt": safe_auto_prompt,
        "blocking_reasons": reasons,
        "launch_contract": dict(DEFAULT_RELAY_LAUNCH_CONTRACT),
        "desktop_sessions": s_dim,
        "handshake_locks": h_dim,
        "active_attempts": att_dim,
        "host_conversations": host_dim,
    }
