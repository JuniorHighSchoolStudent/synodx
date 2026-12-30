"""Extracted submodule ``session_write_routes`` from ``dashboard_session_routes.py``."""

from __future__ import annotations

from pathlib import Path
from synodx.interfaces.dashboard.dashboard_mobile_routes import publish_cursor
from synodx.orchestration.sessions.cross_session_messenger import (
    CrossSessionError,
    submit_start_session_intent,
)
from synodx.orchestration.mobile.mobile_task_executor_render import _git_text
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError, iter_active_turns
from synodx.telemetry.watchdog.process_tree_stop_proof import issue_bound_stop_proof
from synodx.policy.lifecycle.semantic_checkpoint_policy import _normalize_recent_failed_fingerprints
from synodx.orchestration.sessions.session_rotation_coordinator import (
    SessionRotationError,
    _derive_rotation_id,
    lookup_existing_rotation_intent,
    plan_and_commit_session_rotation,
    recover_aborted_rotation,
)
from synodx.orchestration.sessions.session_thread_handoff import (
    INTENT_ALLOWED_PERMISSIONS,
    SessionHandoffError,
    normalize_permission_set,
)
from synodx.storage.ledgers.store_semantic_checkpoints import (
    ProjectSemanticStoreError,
    list_semantic_checkpoints,
    read_rotation_intent,
)
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.storage.ledgers.store_session_thread_ledger import (
    SessionThreadLedgerCorruptError,
    load_session_ledger,
)

from synodx.interfaces.dashboard.session_route_common import (
    SessionRouteError,
    _dispatch,
    _master_session_ledger,
    _read_body,
    _require_owner,
    _target,
)
from synodx.interfaces.dashboard.session_plan_review_routes import _resume_stalled_plan_review_route, _run_plan_review_route
from synodx.interfaces.dashboard.session_plugins_bootstrap_routes import (
    _bootstrap_ingest,
    _bootstrap_l2_rollback,
    _toggle_plugin,
)
from synodx.interfaces.dashboard.session_scheduler_gc_routes import _gc_apply, _gc_plan


_WRITE_ROUTE_STATUS = {
    "rotation_intent_not_found": 404,
    "old_session_not_found": 404,
    "session_not_found": 404,
    "checkpoint_not_found": 404,
    "rotation_intent_conflict": 409,
    "rotation_not_aborted": 409,
    "old_session_mismatch": 409,
    "old_session_not_active": 409,
    "stop_proof_unproven": 409,
    "head_drift": 409,
    "idempotency_payload_conflict": 409,
    "session_superseded": 409,
    "owner_required": 403,
}


def _write_target(handler, selector):
    try:
        return _target(handler, selector)
    except ValueError as error:
        if str(error) == "unknown_registered_project":
            raise SessionRouteError("unknown_registered_project", 404) from None
        raise


def _body_text(payload, key: str, *, required: bool) -> str | None:
    value = payload.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise SessionRouteError(key + "_required", 400)
    return value.strip()


def _live_head(root) -> str | None:
    text = _git_text(Path(root), ["rev-parse", "HEAD"]).strip().lower()
    return text if len(text) == 40 and set(text) <= set("0123456789abcdef") else None


def _project_session(handler, session_id: str, project_id: str) -> dict:
    try:
        ledger = load_session_ledger(_master_session_ledger(handler))
    except SessionThreadLedgerCorruptError:
        raise SessionRouteError("session_ledger_corrupt", 500) from None
    record = ledger["sessions"].get(session_id)
    if not isinstance(record, dict) or record.get("project_id") != project_id:
        raise SessionRouteError("session_not_found", 404)
    return record


def _raise_cross_error(error: CrossSessionError) -> None:
    status = _WRITE_ROUTE_STATUS.get(error.code, 400)
    raise SessionRouteError(error.code, status) from None


def _raise_rotation_error(error: Exception) -> None:
    code = getattr(error, "code", None) or str(error) or "rotation_error"
    default = 409 if isinstance(error, SessionRotationError) else 400
    raise SessionRouteError(code, _WRITE_ROUTE_STATUS.get(code, default)) from None


def _continue_permission(session: dict, payload: dict) -> str:
    explicit = _body_text(payload, "permission_set", required=False)
    if explicit is not None:
        return explicit
    current = session.get("permission_set")
    return current if current in INTENT_ALLOWED_PERMISSIONS else "readonly"


def _continue_session(handler, body, selector) -> dict:
    _require_owner(handler)
    payload, chosen = _read_body(handler, body, selector)
    session_id = _body_text(payload, "session_id", required=True)
    key = _body_text(payload, "idempotency_key", required=True)
    expected_head = _body_text(payload, "expected_head", required=True)
    root, _entry, _cfg, project_id = _write_target(handler, chosen)
    session = _project_session(handler, session_id, project_id)
    live = _live_head(root)
    if live is None or live != expected_head:
        raise SessionRouteError("head_drift", 409)
    summary = (_body_text(payload, "prompt_summary", required=False)
               or f"continue session {session_id} at {expected_head}")
    revision = _body_text(payload, "revision", required=False) or expected_head
    target_role = _body_text(payload, "target_role", required=False) or "session_continuation"
    extra = {name: payload[name] for name in ("ttl_seconds", "max_pending_intents")
             if name in payload}
    try:
        result = submit_start_session_intent(
            _master_session_ledger(handler), requester_session_id=session_id,
            project_id=project_id, target_role=target_role,
            permission_set=_continue_permission(session, payload),
            prompt_summary=summary, revision=revision,
            idempotency_key=key, **extra)
    except CrossSessionError as error:
        _raise_cross_error(error)
    deduplicated = bool(result.get("deduplicated"))
    if not deduplicated:
        publish_cursor(handler, "session_continue_intent_submitted", {
            "project_id": project_id, "session_id": session_id,
            "intent_id": result.get("intent_id"), "idempotency_key": key,
        })
    return {
        "ok": True, "project_id": project_id, "session_id": session_id,
        "deduplicated": deduplicated, "intent_id": result.get("intent_id"),
        "status": result.get("status"), "intent": result,
    }


def _checkpoint_for_rotation(root, payload: dict, checkpoint_id: str) -> dict:
    raw = payload.get("checkpoint_data", payload.get("checkpoint"))
    if isinstance(raw, dict):
        if raw.get("checkpoint_id") != checkpoint_id:
            raise SessionRouteError("checkpoint_id_mismatch", 400)
        return raw
    for item in list_semantic_checkpoints(root):
        if isinstance(item, dict) and item.get("checkpoint_id") == checkpoint_id:
            return item
    raise SessionRouteError("checkpoint_not_found", 404)


def _active_session_attempt(root, session_id: str) -> dict:
    try:
        rows = iter_active_turns(root)
    except (TaskTurnError, OSError, ValueError):
        return {}
    matched = [
        row for row in rows
        if isinstance(row, dict) and row.get("session_id") == session_id
        and isinstance(row.get("attempt_id"), str) and row["attempt_id"].strip()
    ]
    matched.sort(key=lambda row: (
        row.get("status") == "running", float(row.get("created_at") or 0)))
    return matched[-1] if matched else {}


def _rotation_attempt_context(root, session_id: str, payload: dict,
                              checkpoint_data: dict) -> tuple:
    turn = _active_session_attempt(root, session_id)
    attempt_id = _body_text(payload, "attempt_id", required=False)
    if attempt_id is None:
        candidate = checkpoint_data.get("attempt_id")
        attempt_id = candidate.strip() if isinstance(candidate, str) and candidate.strip() else None
    if attempt_id is None and isinstance(turn.get("attempt_id"), str):
        attempt_id = turn["attempt_id"].strip() or None
    worktree = (_body_text(payload, "worktree_path", required=False)
                or (turn.get("worktree_path") if isinstance(turn.get("worktree_path"), str) else None)
                or str(Path(root)))
    lease_epoch = payload.get("lease_epoch", turn.get("lease_epoch"))
    if lease_epoch is not None and (isinstance(lease_epoch, bool) or not isinstance(lease_epoch, int)):
        raise SessionRouteError("invalid_lease_epoch", 400)
    return attempt_id, worktree, lease_epoch


def _route_stop_proof(root, attempt_id: str | None, worktree: str,
                      lease_epoch: int | None) -> dict:
    try:
        proof = issue_bound_stop_proof(
            Path(root), attempt_id or "", expected_lease_epoch=lease_epoch,
            expected_worktree=worktree, terminate=False)
    except Exception:
        raise SessionRouteError("stop_proof_unproven", 409) from None
    if not isinstance(proof, dict) or proof.get("qualified_stop_proven") is not True:
        raise SessionRouteError("stop_proof_unproven", 409)
    return proof


def _rotation_target_permission(session: dict, payload: dict) -> str:
    del session
    explicit = _body_text(payload, "new_permission_set", required=False)
    if explicit is None:
        return "readonly"
    try:
        return normalize_permission_set(explicit)
    except SessionHandoffError as error:
        raise SessionRouteError(error.code, 400) from None


def _lookup_route_rotation(root, payload, *, session_id, anchor_id, checkpoint_id,
                           expected_head, rotation_id, target_permission):
    checkpoint_data, context = None, None
    lookup_id = rotation_id
    if lookup_id is None:
        checkpoint_data = _checkpoint_for_rotation(root, payload, checkpoint_id)
        context = _rotation_attempt_context(root, session_id, payload, checkpoint_data)
        _attempt_id, worktree, lease_epoch = context
        fingerprint_digest = canonical_digest(
            _normalize_recent_failed_fingerprints(
                checkpoint_data.get("failed_fingerprints")))
        lookup_id = _derive_rotation_id(
            None, old_session_id=session_id, anchor_id=anchor_id,
            checkpoint_id=checkpoint_id, expected_head=expected_head,
            worktree_path=worktree, lease_epoch=lease_epoch,
            new_permission_set=target_permission,
            recent_fingerprints_digest=fingerprint_digest)
    try:
        existing = lookup_existing_rotation_intent(
            root, rotation_id=lookup_id, old_session_id=session_id,
            anchor_id=anchor_id, checkpoint_id=checkpoint_id,
            expected_head=expected_head, new_permission_set=target_permission)
    except (SessionRotationError, ProjectSemanticStoreError) as error:
        _raise_rotation_error(error)
    return lookup_id, checkpoint_data, context, existing


def _rotate_session(handler, body, selector) -> dict:
    _require_owner(handler)
    payload, chosen = _read_body(handler, body, selector)
    session_id = _body_text(payload, "session_id", required=True)
    anchor_id = _body_text(payload, "anchor_id", required=True)
    checkpoint_id = _body_text(payload, "checkpoint_id", required=True)
    expected_head = _body_text(payload, "expected_head", required=True)
    root, _entry, _cfg, project_id = _write_target(handler, chosen)
    session = _project_session(handler, session_id, project_id)
    rotation_id = _body_text(payload, "rotation_id", required=False)
    target_permission = _rotation_target_permission(session, payload)
    rotation_id, checkpoint_data, context, existing = _lookup_route_rotation(
        root, payload, session_id=session_id, anchor_id=anchor_id,
        checkpoint_id=checkpoint_id, expected_head=expected_head,
        rotation_id=rotation_id, target_permission=target_permission)
    if existing is not None:
        return {
            "ok": True, "project_id": project_id, "session_id": session_id,
            "rotation_id": existing.get("rotation_id"), "deduplicated": True,
            "stage": existing.get("stage"), "intent": existing,
        }
    if checkpoint_data is None:
        checkpoint_data = _checkpoint_for_rotation(root, payload, checkpoint_id)
    if checkpoint_data.get("workspace_head") != expected_head:
        raise SessionRouteError("head_drift", 409)
    if context is None:
        context = _rotation_attempt_context(root, session_id, payload, checkpoint_data)
    attempt_id, worktree, lease_epoch = context
    stop_proof = _route_stop_proof(root, attempt_id, worktree, lease_epoch)
    try:
        result = plan_and_commit_session_rotation(
            root, _master_session_ledger(handler), session_id, anchor_id,
            checkpoint_data, stop_proof, target_permission, expected_head, worktree,
            lease_epoch=lease_epoch, rotation_id=rotation_id,
            expected_attempt_id=attempt_id)
    except (SessionRotationError, ProjectSemanticStoreError, SessionHandoffError,
            CrossSessionError) as error:
        _raise_rotation_error(error)
    if result.get("stage") != "completed":
        metadata = result.get("metadata") if isinstance(result.get("metadata"), dict) else {}
        reason = metadata.get("conflict_reason") or metadata.get("reason") or "rotation_aborted"
        raise SessionRouteError(str(reason), 409)
    publish_cursor(handler, "session_rotated", {
        "project_id": project_id, "rotation_id": result.get("rotation_id"),
        "old_session_id": session_id, "new_session_id": result.get("new_session_id"),
        "new_turn_id": result.get("new_turn_id"), "stage": result.get("stage"),
    })
    return {
        "ok": True, "project_id": project_id, "session_id": session_id,
        "rotation_id": result.get("rotation_id"), "new_session_id": result.get("new_session_id"),
        "new_turn_id": result.get("new_turn_id"), "deduplicated": False,
        "stage": result.get("stage"), "intent": result,
    }


def _old_session_recovered(ledger_path, old_session_id, new_session_id) -> bool:
    try:
        ledger = load_session_ledger(ledger_path)
    except SessionThreadLedgerCorruptError:
        raise SessionRouteError("session_ledger_corrupt", 500) from None
    old = ledger["sessions"].get(old_session_id)
    if not isinstance(old, dict):
        return False
    new = ledger["sessions"].get(new_session_id)
    if isinstance(new, dict) and new.get("supersedes_session_id") == old_session_id:
        return False
    return (old.get("status") == "resumable"
            and old.get("superseded_by") is None
            and old.get("superseded") is not True)


def _recover_rotation(handler, body, selector) -> dict:
    _require_owner(handler)
    payload, chosen = _read_body(handler, body, selector)
    rotation_id = _body_text(payload, "rotation_id", required=True)
    expected_old = _body_text(payload, "expected_old_session_id", required=False)
    root, _entry, _cfg, project_id = _write_target(handler, chosen)
    try:
        intent = read_rotation_intent(root, rotation_id)
    except ProjectSemanticStoreError as error:
        _raise_rotation_error(error)
    if intent is None:
        raise SessionRouteError("rotation_intent_not_found", 404)
    if expected_old is not None and intent.get("old_session_id") != expected_old:
        raise SessionRouteError("old_session_mismatch", 409)
    if intent.get("stage") != "aborted_conflict":
        raise SessionRouteError("rotation_not_aborted", 409)
    ledger_path = _master_session_ledger(handler)
    old_id = str(intent.get("old_session_id") or "")
    new_id = str(intent.get("new_session_id") or "")
    if _old_session_recovered(ledger_path, old_id, new_id):
        return {
            "ok": True, "project_id": project_id, "rotation_id": rotation_id,
            "old_session_id": old_id, "old_session_status": "resumable",
            "recovered": True, "deduplicated": True, "intent": intent,
        }
    try:
        result = recover_aborted_rotation(
            root, ledger_path, rotation_id, actor_role="owner")
    except (SessionRotationError, ProjectSemanticStoreError) as error:
        _raise_rotation_error(error)
    publish_cursor(handler, "session_rotation_recovered", {
        "project_id": project_id, "rotation_id": rotation_id,
        "old_session_id": old_id, "old_session_status": result.get("old_session_status"),
    })
    return {
        "ok": True, "project_id": project_id, "rotation_id": rotation_id,
        "old_session_id": old_id, "old_session_status": result.get("old_session_status"),
        "recovered": True, "deduplicated": False, "intent": result,
    }


_POST_ROUTES = {
    "/api/v1/gc/plan": _gc_plan,
    "/api/v1/gc/apply": _gc_apply,
    "/api/v1/plugins/toggle": _toggle_plugin,
    "/api/v1/bootstrap/ingest": _bootstrap_ingest,
    "/api/v1/bootstrap/l2-rollback": _bootstrap_l2_rollback,
    "/api/v1/plan-reviews/run": _run_plan_review_route,
    "/api/v1/plan-reviews/resume-stalled": _resume_stalled_plan_review_route,
    "/api/v1/sessions/continue": _continue_session,
    "/api/v1/sessions/rotate": _rotate_session,
    "/api/v1/sessions/recover-rotation": _recover_rotation,
}


def handle_session_and_trace_post(handler, path, body=None, selector=None) -> bool:
    route = _POST_ROUTES.get(path)
    if route is None:
        return False
    _dispatch(handler, lambda: route(handler, body, selector), post=True)
    return True
