"""Extracted submodule ``session_lifecycle_projector_helpers`` from ``session_lifecycle_projector.py``."""

from __future__ import annotations

import copy
import json
import time
from pathlib import Path
from synodx.orchestration.mobile.mobile_task_turn_store import scan_task_turns_strict
from synodx.storage.fencing.scheduler_instance_lease import lease_journal_dir, lease_state_path
from synodx.storage.ledgers.store_session_grants import (
    grants_state_path,
    list_active_session_grants,
)
from synodx.storage.ledgers.store_session_thread_ledger import (
    load_session_ledger,
    locked_session_ledger,
)


SESSION_PROJECTION_SCHEMA = "session-lifecycle-projection/1"


SESSION_LIFECYCLE_BUCKETS = frozenset({"active", "resumable", "gc_candidate", "unknown"})


_CLOSED_STATES = frozenset({
    "closed", "expired", "superseded", "archived", "terminated",
    "cancelled", "canceled", "completed", "ended", "gc-candidate", "deleted",
})


_RESUMABLE_STATES = frozenset({
    "resumable", "paused", "handoff-ready", "suspended", "deferred",
})


_ACTIVE_STATES = frozenset({
    "active", "running", "open", "in-progress", "working", "pending", "queued",
})


_REDACTED_TURN_FIELDS = (
    "turn_id", "project_id", "session_id", "status", "mode", "creator", "actor_id",
    "created_at", "started_at", "finished_at", "updated_at", "cancel_requested",
    "paused_deferred", "approval_required", "exec_tier", "fanout_id", "attempt_id",
    "session_grant_id", "auto_approved_by_grant", "duration_ms", "exit_code",
)


_REDACTED_MESSAGE_FIELDS = (
    "message_id", "from_session_id", "to_session_id", "project_id", "status",
    "created_at", "ttl_seconds", "hops", "expires_at", "parent_message_id",
    "delivered_at", "body_sha256", "policy_digest",
)


_REDACTED_GRANT_FIELDS = (
    "grant_id", "project_id", "session_id", "mode", "created_at", "expires_at",
    "max_uses", "used_count", "remaining_uses", "status",
)


def _lenient_ledger(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    sessions = raw.get("sessions")
    messages = raw.get("messages")
    links = raw.get("links")
    return {
        "sessions": sessions if isinstance(sessions, dict) else {},
        "messages": messages if isinstance(messages, list) else [],
        "links": links if isinstance(links, list) else [],
    }


def _ledger_snapshot(ledger_path: Path, project_id: str) -> dict:
    path = Path(ledger_path)
    empty = {"sessions": {}, "messages": [], "links": [], "reservations": [], "corrupt": False}
    if not path.is_file():
        return empty
    corrupt = False
    try:
        with locked_session_ledger(path):
            try:
                ledger = load_session_ledger(path)
            except Exception:
                corrupt = True
                ledger = _lenient_ledger(path)
            sessions = {
                sid: copy.deepcopy(record)
                for sid, record in ledger.get("sessions", {}).items()
                if isinstance(record, dict) and record.get("project_id") == project_id
            }
            project_sids = set(sessions)
            messages = [
                copy.deepcopy(item)
                for item in ledger.get("messages", [])
                if isinstance(item, dict) and (
                    item.get("project_id") == project_id
                    or item.get("to_session_id") in project_sids
                    or item.get("from_session_id") in project_sids)
            ]
            links = [
                copy.deepcopy(item)
                for item in ledger.get("links", [])
                if isinstance(item, dict) and any(
                    sid in project_sids for sid in (item.get("sessions") or []))
            ]
            reservations = [
                {
                    "next_session_id": rid,
                    "from_session_id": item.get("from_session_id"),
                    "project_id": item.get("project_id"),
                    "max_permission_set": item.get("max_permission_set"),
                    "created_at": item.get("created_at"),
                }
                for rid, item in sorted((ledger.get("rotation_reservations") or {}).items())
                if isinstance(item, dict) and item.get("project_id") == project_id and item.get("consumed") is not True
            ]
    except Exception:
        return {**empty, "corrupt": True}
    return {"sessions": sessions, "messages": messages, "links": links,
            "reservations": reservations, "corrupt": corrupt}


def _lifecycle_bucket(session: dict) -> str:
    explicit = session.get("lifecycle_bucket")
    if explicit in SESSION_LIFECYCLE_BUCKETS:
        return explicit
    if session.get("superseded_by") or session.get("superseded") is True:
        return "gc_candidate"
    raw = None
    for key in ("lifecycle_state", "lifecycle", "status", "state"):
        value = session.get(key)
        if isinstance(value, str) and value.strip():
            raw = value.strip().lower()
            break
    if raw is None:
        if session.get("closed_at") is not None:
            return "gc_candidate"
        if session.get("paused") is True or session.get("handoff_ready") is True:
            return "resumable"
        if session.get("active") is True:
            return "active"
        expires = session.get("expires_at")
        if (isinstance(expires, (int, float)) and not isinstance(expires, bool)
                and time.time() > expires):
            return "gc_candidate"
        if isinstance(session.get("rotation_auth_sha256"), str) and session.get("pending_rotation_intent") is None:
            return "active"
        return "unknown"
    normalized = raw.replace("_", "-")
    if normalized in _CLOSED_STATES:
        return "gc_candidate"
    if normalized in _RESUMABLE_STATES:
        return "resumable"
    if normalized in _ACTIVE_STATES:
        return "active"
    if session.get("closed_at") is not None:
        return "gc_candidate"
    if session.get("paused") is True or session.get("handoff_ready") is True:
        return "resumable"
    if session.get("active") is True:
        return "active"
    return "unknown"


def _authorized_actors(session: dict) -> tuple[str | None, set[str]]:
    owner = session.get("owner_actor_id")
    if not isinstance(owner, str) or not owner.strip():
        alt = session.get("owner_id")
        owner = alt if isinstance(alt, str) and alt.strip() else None
    raw = session.get("authorized_actors")
    if raw is None:
        raw = session.get("authorized_actor_ids")
    if isinstance(raw, str):
        raw = [raw]
    actors = {
        item.strip() for item in (raw or ())
        if isinstance(item, str) and item.strip()
    }
    return (owner.strip() if owner else None), actors


def _session_content_authorized(session: dict, actor_role: str | None,
                                actor_id: str | None) -> bool:
    if actor_role == "viewer":
        return False
    owner, actors = _authorized_actors(session)
    clean_actor = actor_id.strip() if isinstance(actor_id, str) and actor_id.strip() else None
    if owner is None and not actors:
        return actor_role in ("owner", "operator", None, "")
    if actor_role == "owner":
        return True
    if clean_actor is not None and (clean_actor == owner or clean_actor in actors):
        return True
    return False


def _public_session_row(session: dict, *, authorized: bool, viewer: bool) -> dict:
    bucket = _lifecycle_bucket(session)
    row = {
        "session_id": session.get("session_id"),
        "project_id": session.get("project_id"),
        "lifecycle_bucket": bucket,
        "bucket": bucket,
        "registered_at": session.get("registered_at"),
        "authorized_for_content": bool(authorized),
        "content_redacted": not (authorized and not viewer),
    }
    if authorized and not viewer:
        owner, actors = _authorized_actors(session)
        row.update({
            "pool": session.get("pool"),
            "model": session.get("model"),
            "permission_set": session.get("permission_set"),
            "revision": session.get("revision"),
            "native_session_id": session.get("native_session_id"),
            "owner_actor_id": owner,
            "authorized_actors": sorted(actors),
        })
        for key in ("status", "state", "lifecycle_state", "paused",
                    "handoff_ready", "closed_at", "superseded_by",
                    "interaction_mode", "declared_family"):
            if key in session:
                row[key] = session.get(key)
    return row


def _project_turns(project_root: Path, project_id: str) -> tuple[list[dict], int]:
    turns, corrupt = scan_task_turns_strict(project_root)
    filtered = []
    for turn in turns:
        raw_pid = turn.get("project_id")
        if isinstance(raw_pid, str) and raw_pid.strip() and raw_pid.strip() != project_id:
            continue
        filtered.append(turn)
    return filtered, corrupt


def _project_grants(turns_dir: Path, project_id: str) -> list[dict]:
    if not grants_state_path(turns_dir).is_file():
        return []
    try:
        return list_active_session_grants(turns_dir, project_id=project_id)
    except Exception:
        return []


def _lease_snapshot(turns_dir: Path, project_id: str) -> dict:
    path = lease_state_path(turns_dir)
    if not path.is_file():
        return {"enabled": False, "state": "disabled"}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {"enabled": True, "state": "unknown"}
    if not isinstance(data, dict):
        return {"enabled": True, "state": "unknown"}
    state = "released" if data.get("released") else "active"
    epochs_path = lease_journal_dir(turns_dir) / "epochs.json"
    if epochs_path.is_file():
        try:
            epochs = json.loads(epochs_path.read_text(encoding="utf-8"))
            entry = (epochs.get(f"scheduler-hub:{project_id}")
                     if isinstance(epochs, dict) else None)
            max_epoch = int(entry.get("max_epoch") or 0) if isinstance(entry, dict) else 0
            if max_epoch > int(data.get("epoch") or 0):
                state = "epoch_diverged_stale"
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
            state = "unknown"
    return {
        "enabled": True, "state": state, "epoch": data.get("epoch"),
        "owner_pid": data.get("owner_pid"), "claim_id": data.get("claim_id"),
        "lease_expires_at": data.get("lease_expires_at"),
    }


def _telemetry_counts(records: list[dict], diagnostics: dict) -> dict:
    attempts = len(records)
    successes = sum(1 for record in records if record.get("ok") is True)
    timeouts = sum(1 for record in records if record.get("timed_out") is True)
    escalations = sum(1 for record in records if record.get("escalated") is True)
    by_role: dict[str, int] = {}
    for record in records:
        role = str(record.get("role") or "unknown")
        by_role[role] = by_role.get(role, 0) + 1
    return {
        "attempts": attempts, "total": attempts, "successes": successes,
        "failures": attempts - successes, "timeouts": timeouts,
        "escalations": escalations, "by_role": by_role,
        "corrupt": int(diagnostics.get("corrupt") or 0),
        "unreadable": int(diagnostics.get("unreadable") or 0),
        "unlinked": int(diagnostics.get("unlinked") or 0),
        "total_lines": int(diagnostics.get("total_lines") or 0),
    }
