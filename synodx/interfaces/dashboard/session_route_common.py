"""Extracted submodule ``session_route_common`` from ``dashboard_session_routes.py``."""

from __future__ import annotations

from pathlib import Path
from synodx.interfaces.dashboard.dashboard_mobile_routes import (
    AuthDenied,
    _reject as _reject_body,
    _selector as _selector_of,
    is_direct_loopback_request,
    is_tunnel_active,
    resolve_actor,
)
from synodx.policy.lifecycle.device_pairing_policy import DevicePairingError
from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
from synodx.orchestration.mobile.mobile_task_turn_store import (
    resolve_turn_store_dir,
    scan_task_turns_strict,
)
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.policy.plan_review.plan_cross_review_policy import PlanCrossReviewPolicyError
from synodx.telemetry.gc.runtime_gc_executor import RuntimeGcExecutionError
from synodx.policy.lifecycle.runtime_gc_policy import RuntimeGcPolicyError
from synodx.telemetry.trace.session_lifecycle_projector import (
    get_project_session_detail,
    list_project_sessions,
)
from synodx.policy.trace.trace_timeline_contract import TraceTimelineError


_STATUS = {
    "payload_too_large": 413,
    "config_unavailable": 500,
    "plan_review_ledger_unreadable": 500,
    "plan_review_ledger_invalid_json": 500,
    "plan_review_ledger_corrupt": 500,
    "plan_execution_in_progress": 409,
    "config_cas_conflict": 409,
    "bootstrap_ledger_corrupt": 500,
    "bootstrap_ledger_unreadable": 500,
}


_SESSION_TRAILER = "/api/v1/sessions/"


_PLAN_TRAILER = "/api/v1/plan-reviews/"


class SessionRouteError(ValueError):
    """Route-local validation failure with stable code and HTTP status."""

    def __init__(self, code: str, status_code: int = 400, payload=None) -> None:
        self.code = code
        self.status_code = status_code
        self.payload = payload
        super().__init__(code)


def _state(handler) -> dict:
    server = handler.server
    return getattr(server, "coop_state", None) or server.state


def _target(handler, selector):
    root, entry, cfg, _opts = handler._resolve_target(selector)
    entry = entry or {}
    project_id = str(entry.get("project_id") or Path(root).name)
    return Path(root), entry, cfg or {}, project_id


def _effective_view(root, cfg) -> dict:
    try:
        return load_effective_config(Path(root), **dict(cfg))
    except (LayeredConfigError, OSError, ValueError):
        raise SessionRouteError("config_unavailable", 500) from None


def _effective(root, cfg) -> dict:
    return _effective_view(root, cfg).get("effective") or {}


def _ledger_path(root, filename: str) -> Path:
    base = Path(root)
    primary = resolve_project_runtime_dir(base) / filename
    fallback = base / ".synodx" / filename
    if primary.is_file():
        return primary
    if fallback.is_file():
        return fallback
    return primary


def _master_session_ledger(handler) -> Path:
    return _ledger_path(Path(_state(handler)["root"]), "session-ledger.json")


def _plan_ledger_path(root) -> Path:
    return _ledger_path(root, "plan-cross-review-ledger.json")


def _read_actor(handler) -> dict:
    state = _state(handler)
    try:
        direct = is_direct_loopback_request(handler) and not is_tunnel_active(handler)
    except (AttributeError, KeyError, TypeError):
        direct = False
    if direct and not state.get("enable_device_pairing"):
        return {"actor_id": "local-loopback", "role": "owner", "auth_mode": "loopback_session"}
    return resolve_actor(handler, "viewer")


def _require_owner(handler) -> dict:
    actor = resolve_actor(handler, "owner")
    if actor.get("role") != "owner":
        raise SessionRouteError("owner_required", 403)
    return actor


def _require_operator(handler) -> dict:
    actor = resolve_actor(handler, "operator")
    if actor.get("role") not in ("owner", "operator"):
        raise SessionRouteError("operator_required", 403)
    return actor


def _dispatch(handler, action, *, post: bool) -> None:
    try:
        payload = action()
    except (AuthDenied, DevicePairingError) as error:
        status = getattr(error, "status", None) or getattr(error, "status_code", 400)
        code = getattr(error, "code", str(error))
        if post:
            _reject_body(handler, status, code)
        else:
            handler._send(status, {"error": code})
        return
    except (
        SessionRouteError,
        LayeredConfigError,
        PlanCrossReviewPolicyError,
        RuntimeGcExecutionError,
        RuntimeGcPolicyError,
        TraceTimelineError,
        ValueError,
        OSError,
    ) as error:
        if (isinstance(error, TraceTimelineError)
                and getattr(error, "code", None) == "trace_export_too_large"):
            error = SessionRouteError("trace_scope_too_large", 413)
        code = getattr(error, "code", None) or str(error) or "request_failed"
        status = getattr(error, "status_code", None) or _STATUS.get(code, 400)
        if post:
            _reject_body(handler, status, code)
        else:
            handler._send(status, error_payload if (error_payload := getattr(error, "payload", None)) is not None else {"error": code})
        return
    if payload is not None:
        handler._send(200, payload)


def _query_first(query, key: str):
    if not isinstance(query, dict):
        return None
    raw = query.get(key)
    if isinstance(raw, (list, tuple)):
        return raw[0] if raw else None
    return raw


def _parse_int(query, key: str, default: int, *, minimum: int = 0) -> int:
    raw = _query_first(query, key)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise SessionRouteError("invalid_" + key, 400) from None
    if value < minimum:
        raise SessionRouteError("invalid_" + key, 400)
    return value


def _parse_trace_params(query):
    limit = min(_parse_int(query, "limit", 50, minimum=1), 500)
    cursor_raw = _query_first(query, "cursor")
    cursor = cursor_raw if isinstance(cursor_raw, str) and cursor_raw else None
    raw = query.get("sources") if isinstance(query, dict) else None
    values = raw if isinstance(raw, (list, tuple)) else ([raw] if raw is not None else [])
    provided = bool(values)
    parts = []
    for item in values:
        if isinstance(item, str):
            parts.extend(part.strip() for part in item.split(",") if part.strip())
    return limit, cursor, (parts if provided else None)


def _parse_trace_order(query) -> str:
    raw = _query_first(query, "order")
    if raw is None or raw == "":
        return "asc"
    text = raw.strip() if isinstance(raw, str) else str(raw).strip()
    if text in ("asc", "latest"):
        return text
    raise SessionRouteError("invalid_trace_order", 400)


def _session_limit(query, default: int = 50, maximum: int = 500) -> int:
    raw = _query_first(query, "limit")
    if raw is None or raw == "" or isinstance(raw, bool):
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    if value <= 0:
        return default
    return min(value, maximum)


def _count_turn_states(root) -> tuple[int, int]:
    root_path = Path(root)
    try:
        if not resolve_turn_store_dir(root_path).is_dir():
            return 0, 0
        rows, _corrupt_count = scan_task_turns_strict(root_path)
    except (OSError, ValueError):
        return 0, 0
    queued = sum(1 for row in rows if isinstance(row, dict) and row.get("status") == "queued")
    in_flight = sum(1 for row in rows
                    if isinstance(row, dict) and row.get("status") in ("queued", "running"))
    return queued, in_flight


def _list_sessions(handler, query, selector) -> dict:
    actor = _read_actor(handler)
    root, _entry, _cfg, project_id = _target(handler, selector)
    limit = _session_limit(query)
    offset = _parse_int(query, "offset", 0, minimum=0)
    return list_project_sessions(
        root,
        project_id=project_id,
        session_ledger_path=_master_session_ledger(handler),
        actor_role=actor.get("role") or "viewer",
        actor_id=actor.get("actor_id"),
        limit=limit,
        offset=offset,
    )


def _rotation_decision_view(detail: dict) -> dict:
    """Read-only rotation decision projection; unknown stays explicit."""
    lineage = detail.get("rotation_lineage") if isinstance(detail.get("rotation_lineage"), dict) else {}
    checkpoint = (detail.get("semantic_checkpoint")
                  if isinstance(detail.get("semantic_checkpoint"), dict) else {})
    lifecycle = str(detail.get("lifecycle_bucket") or "unknown")
    if detail.get("content_redacted") is True or lineage.get("redacted") is True:
        return {
            "status": lifecycle if lifecycle in ("active", "resumable", "gc_candidate") else "unknown",
            "rotation_present": bool(lineage.get("has_rotation")),
            "reasons": [],
            "checkpoint_status": str(checkpoint.get("status") or "unknown"),
            "redacted": True,
        }
    if lineage.get("superseded_by"):
        status = "superseded"
    elif lineage.get("compensation_reason"):
        status = "aborted_conflict"
    elif lifecycle == "resumable":
        status = "resumable"
    elif lifecycle in ("active", "gc_candidate"):
        status = lifecycle
    else:
        status = "unknown"
    reasons = []
    if lineage.get("compensation_reason"):
        reasons.append(str(lineage["compensation_reason"]))
    return {
        "status": status,
        "rotation_present": bool(
            lineage.get("supersedes_session_id") or lineage.get("superseded_by")
            or lineage.get("rotation_id")),
        "reasons": reasons,
        "checkpoint_status": str(checkpoint.get("status") or "unknown"),
        "redacted": False,
    }


def _session_detail(handler, selector, session_id: str) -> dict:
    actor = _read_actor(handler)
    root, _entry, _cfg, project_id = _target(handler, selector)
    detail = get_project_session_detail(
        root,
        project_id=project_id,
        session_id=session_id,
        session_ledger_path=_master_session_ledger(handler),
        actor_role=actor.get("role") or "viewer",
        actor_id=actor.get("actor_id"),
    )
    if detail is None:
        raise SessionRouteError("session_not_found", 404)
    detail["caller_role"] = actor.get("role") or "viewer"
    detail["is_owner"] = actor.get("role") == "owner"
    detail["rotation_decision"] = _rotation_decision_view(detail)
    return detail


def _read_body(handler, body, selector):
    if isinstance(body, dict):
        payload = body
    else:
        payload = handler._body()
    chosen = selector if selector is not None else _selector_of(handler, payload)
    return payload, chosen
