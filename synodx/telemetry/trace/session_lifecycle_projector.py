"""Layer 5: read-only session lifecycle and project-scoped session projection.

Never marks messages delivered, never expires messages, and never writes to
``session-ledger.json``. Ledger rows are copied under the ledger lock and the
lock is released before target project turns, grants, telemetry and lease data
are read.
"""

from __future__ import annotations

import copy
from pathlib import Path
from synodx.storage.analytics.dispatch_analytics import (
    read_dispatch_telemetry_records,
    resolve_telemetry_project_id,
)
from synodx.orchestration.mobile.mobile_task_turn_store import resolve_turn_store_dir
from synodx.storage.ledgers.store_semantic_checkpoints import (
    ProjectSemanticStoreError,
    read_latest_semantic_checkpoint,
)

from synodx.telemetry.trace.session_lifecycle_projector_helpers import (
    SESSION_LIFECYCLE_BUCKETS,
    SESSION_PROJECTION_SCHEMA,
    _REDACTED_GRANT_FIELDS,
    _REDACTED_MESSAGE_FIELDS,
    _REDACTED_TURN_FIELDS,
    _lease_snapshot,
    _ledger_snapshot,
    _lifecycle_bucket,
    _project_grants,
    _project_turns,
    _public_session_row,
    _session_content_authorized,
    _telemetry_counts,
)

from synodx.telemetry.trace import (
    session_lifecycle_projector_helpers as _session_lifecycle_projector_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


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
    raw_res = list(ledger.get("reservations") or ())
    visible_res = (
        [{"next_session_id": r.get("next_session_id"), "redacted": True} for r in raw_res]
        if viewer else raw_res
    )
    return {
        "schema": SESSION_PROJECTION_SCHEMA,
        "project_id": project_id,
        "sessions": page,
        "pending_relay_reservations": visible_res,
        "total": total,
        "offset": start,
        "limit": limit,
        "bucket_counts": bucket_counts,
        "buckets": dict(bucket_counts),
        "diagnostics": {
            "ledger_corrupt": bool(ledger.get("corrupt")),
            "corrupt_turns": corrupt_turns,
            "active_grants": len(grants),
            "pending_relay_reservations": len(raw_res),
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


install_facade_bridge(__name__, (_session_lifecycle_projector_helpers,))
