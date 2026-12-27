"""Layer 5: read-only session lifecycle and project-scoped session projection.

Never marks messages delivered, never expires messages, and never writes to
``session-ledger.json``. Ledger rows are copied under the ledger lock and the
lock is released before target project turns, grants, telemetry and lease data
are read.
"""
from __future__ import annotations

import copy
import json
import time
from pathlib import Path

from .dispatch_analytics import (
    read_dispatch_telemetry_records,
    resolve_telemetry_project_id,
)
from .mobile_task_turn_store import resolve_turn_store_dir, scan_task_turns_strict
from .scheduler_instance_lease import lease_journal_dir, lease_state_path
from .store_semantic_checkpoints import (
    ProjectSemanticStoreError,
    read_latest_semantic_checkpoint,
)
from .store_session_grants import grants_state_path, list_active_session_grants
from .store_session_thread_ledger import load_session_ledger, locked_session_ledger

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
    empty = {"sessions": {}, "messages": [], "links": [], "corrupt": False}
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
    except Exception:
        return {**empty, "corrupt": True}
    return {"sessions": sessions, "messages": messages, "links": links,
            "corrupt": corrupt}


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
                    "handoff_ready", "closed_at", "superseded_by"):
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


def _read_project_telemetry(root: Path, project_id: str) -> dict:
    """Read telemetry for one project, aliasing the canonical linked-worktree id."""
    canonical_pid = resolve_telemetry_project_id(root)
    if (project_id == root.name and canonical_pid
            and canonical_pid != project_id):
        return read_dispatch_telemetry_records(
            root,
            project_id=project_id,
            project_id_aliases=(canonical_pid,),
            include_watched_exec=False,
        )
    return read_dispatch_telemetry_records(
        root, project_id=project_id, include_watched_exec=False)


def _session_telemetry_summary(snapshot: dict, linked_turns: list[dict],
                               *, content_visible: bool) -> dict:
    diagnostics = snapshot.get("diagnostics") or {}
    records = [
        record for record in (snapshot.get("records") or [])
        if record.get("source_kind") != "watched_exec"
    ]
    linked_ids = {
        str(value) for turn in linked_turns
        for value in (turn.get("dispatch_id"), turn.get("turn_id"))
        if isinstance(value, str) and value
    }
    matched = [
        record for record in records
        if str(record.get("dispatch_id") or "") in linked_ids
        or str(record.get("turn_id") or "") in linked_ids
    ]
    chosen = matched if linked_ids else records
    summary = _telemetry_counts(chosen, diagnostics)
    if content_visible:
        by_pool: dict[str, int] = {}
        by_model: dict[str, int] = {}
        for record in chosen:
            pool = str(record.get("pool") or "unknown")
            model = str(record.get("model") or "unknown")
            by_pool[pool] = by_pool.get(pool, 0) + 1
            key = f"{pool}/{model}"
            by_model[key] = by_model.get(key, 0) + 1
        summary["by_pool"] = by_pool
        summary["by_model"] = by_model
    return summary


def _redact_message(message: dict) -> dict:
    row = {key: copy.deepcopy(message.get(key)) for key in _REDACTED_MESSAGE_FIELDS
           if key in message}
    row["body_redacted"] = True
    return row


def _redact_turn(turn: dict) -> dict:
    return {key: copy.deepcopy(turn.get(key)) for key in _REDACTED_TURN_FIELDS
            if key in turn}


def _redact_grant(grant: dict) -> dict:
    row = {key: copy.deepcopy(grant.get(key)) for key in _REDACTED_GRANT_FIELDS
           if key in grant}
    row.setdefault("status", "active")
    return row


def _semantic_checkpoint_projection(root: Path, *, content_visible: bool) -> dict:
    try:
        checkpoint = read_latest_semantic_checkpoint(root)
    except ProjectSemanticStoreError:
        return {"status": "store_corrupt"}
    if checkpoint is None:
        return {"status": "not_produced_yet"}
    satisfied = list(
        checkpoint.get("satisfied_criteria")
        or checkpoint.get("completed_items")
        or ())
    gaps = list(
        checkpoint.get("open_gaps") or checkpoint.get("open_items") or ())
    findings = list(
        checkpoint.get("open_findings")
        or checkpoint.get("active_blockers")
        or ())
    verified_at = (
        checkpoint.get("verified_at")
        if checkpoint.get("verified_at") is not None
        else checkpoint.get("created_at"))
    if content_visible:
        return {
            "status": "ready",
            "checkpoint_id": checkpoint.get("checkpoint_id"),
            "anchor_id": checkpoint.get("anchor_id"),
            "execution_anchor_digest": checkpoint.get("execution_anchor_digest"),
            "workspace_head": checkpoint.get("workspace_head"),
            "worktree_path": checkpoint.get("worktree_path"),
            "satisfied_criteria": satisfied,
            "open_gaps": gaps,
            "open_findings": findings,
            "completed_items": list(satisfied),
            "open_items": list(gaps),
            "active_blockers": list(findings),
            "summary_text": checkpoint.get("summary_text"),
            "next_recommended_action": checkpoint.get("next_recommended_action"),
            "verified_at": verified_at,
            "created_at": verified_at,
        }
    return {
        "status": "ready",
        "checkpoint_id": checkpoint.get("checkpoint_id"),
        "satisfied_count": len(satisfied),
        "open_gap_count": len(gaps),
        "open_finding_count": len(findings),
        "redacted": True,
    }


def _rotation_lineage(session: dict, *, content_visible: bool) -> dict:
    if content_visible:
        return {
            "supersedes_session_id": session.get("supersedes_session_id"),
            "superseded_by": session.get("superseded_by"),
            "rotation_id": session.get("rotation_id"),
            "rotation_meta": copy.deepcopy(session.get("rotation_meta")),
            "compensation_reason": session.get("compensation_reason"),
        }
    has_rotation = bool(
        session.get("supersedes_session_id")
        or session.get("superseded_by")
        or session.get("rotation_id"))
    return {"has_rotation": has_rotation, "redacted": True}


def _sort_key(row: dict) -> tuple[float, str]:
    value = row.get("registered_at")
    stamp = float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0
    return stamp, str(row.get("session_id") or "")


def _turn_counts(turns: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for turn in turns:
        session_id = turn.get("session_id")
        if isinstance(session_id, str) and session_id:
            counts[session_id] = counts.get(session_id, 0) + 1
    return counts


def list_project_sessions(project_root, *, project_id: str, session_ledger_path,
                          actor_role: str = "operator", actor_id: str | None = None,
                          limit: int = 50, offset: int = 0) -> dict:
    root = Path(project_root)
    ledger = _ledger_snapshot(Path(session_ledger_path), project_id)
    sessions = [
        session for session in ledger["sessions"].values()
        if isinstance(session, dict) and session.get("project_id") == project_id
    ]
    turns, corrupt_turns = _project_turns(root, project_id)
    counts = _turn_counts(turns)
    turns_dir = resolve_turn_store_dir(root)
    grants = _project_grants(turns_dir, project_id)
    grant_counts: dict[str, int] = {}
    for grant in grants:
        session_id = grant.get("session_id")
        if isinstance(session_id, str):
            grant_counts[session_id] = grant_counts.get(session_id, 0) + 1
    telemetry = _read_project_telemetry(root, project_id)
    viewer = actor_role == "viewer"
    rows = []
    for session in sessions:
        session_id = session.get("session_id")
        authorized = _session_content_authorized(session, actor_role, actor_id)
        row = _public_session_row(session, authorized=authorized, viewer=viewer)
        if authorized and not viewer:
            row["turn_count"] = counts.get(session_id, 0)
            row["active_grant_count"] = grant_counts.get(session_id, 0)
        rows.append(row)
    rows.sort(key=_sort_key, reverse=True)
    total = len(rows)
    start = max(0, int(offset)) if isinstance(offset, int) and not isinstance(offset, bool) else 0
    if limit is None:
        page = rows[start:]
    else:
        count = max(0, int(limit)) if isinstance(limit, int) and not isinstance(limit, bool) else 50
        page = rows[start:start + count]
    bucket_counts = {bucket: 0 for bucket in sorted(SESSION_LIFECYCLE_BUCKETS)}
    for row in rows:
        bucket_counts[row["lifecycle_bucket"]] += 1
    return {
        "schema": SESSION_PROJECTION_SCHEMA,
        "project_id": project_id,
        "sessions": page,
        "total": total,
        "offset": start,
        "limit": limit,
        "bucket_counts": bucket_counts,
        "buckets": dict(bucket_counts),
        "diagnostics": {
            "ledger_corrupt": bool(ledger.get("corrupt")),
            "corrupt_turns": corrupt_turns,
            "active_grants": len(grants),
            "telemetry": telemetry.get("diagnostics") or {},
        },
    }


def get_project_session_detail(project_root, *, project_id: str, session_id: str,
                               session_ledger_path, actor_role: str = "operator",
                               actor_id: str | None = None) -> dict | None:
    root = Path(project_root)
    ledger = _ledger_snapshot(Path(session_ledger_path), project_id)
    session = ledger["sessions"].get(session_id)
    if not isinstance(session, dict) or session.get("project_id") != project_id:
        return None
    authorized = _session_content_authorized(session, actor_role, actor_id)
    viewer = actor_role == "viewer"
    content_visible = authorized and not viewer
    turns, corrupt_turns = _project_turns(root, project_id)
    linked_turns = [
        turn for turn in turns if turn.get("session_id") == session_id
    ]
    turns_dir = resolve_turn_store_dir(root)
    grants = [
        grant for grant in _project_grants(turns_dir, project_id)
        if grant.get("session_id") in (None, session_id)
    ]
    telemetry = _read_project_telemetry(root, project_id)
    summary = _session_telemetry_summary(telemetry, linked_turns,
                                         content_visible=content_visible)
    lease = _lease_snapshot(turns_dir, project_id)
    messages = [
        message for message in ledger["messages"]
        if message.get("to_session_id") == session_id
        or message.get("from_session_id") == session_id
    ]
    bucket = _lifecycle_bucket(session)
    if content_visible:
        session_row = copy.deepcopy(session)
        message_rows = [copy.deepcopy(item) for item in messages]
        turn_rows = [copy.deepcopy(item) for item in linked_turns]
        grant_rows = [copy.deepcopy(item) for item in grants]
        lease_row = lease
    else:
        session_row = _public_session_row(session, authorized=False, viewer=True)
        message_rows = [_redact_message(item) for item in messages]
        turn_rows = [_redact_turn(item) for item in linked_turns]
        grant_rows = [_redact_grant(item) for item in grants]
        lease_row = {"enabled": bool(lease.get("enabled")), "state": lease.get("state")}
    return {
        "schema": SESSION_PROJECTION_SCHEMA,
        "project_id": project_id,
        "session_id": session.get("session_id"),
        "lifecycle_bucket": bucket,
        "bucket": bucket,
        "authorized_for_content": bool(authorized),
        "content_redacted": not content_visible,
        "session": session_row,
        "messages": message_rows,
        "message_snapshot": message_rows,
        "linked_turns": turn_rows,
        "turns": turn_rows,
        "active_grants": grant_rows,
        "grants": grant_rows,
        "model_invocation_summary": summary,
        "telemetry_summary": summary,
        "lease": lease_row,
        "semantic_checkpoint": _semantic_checkpoint_projection(
            root, content_visible=content_visible),
        "rotation_lineage": _rotation_lineage(
            session, content_visible=content_visible),
        "diagnostics": {
            "ledger_corrupt": bool(ledger.get("corrupt")),
            "corrupt_turns": corrupt_turns,
            "telemetry": telemetry.get("diagnostics") or {},
        },
    }
