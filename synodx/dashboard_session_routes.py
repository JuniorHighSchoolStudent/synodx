"""Layer 6: session, trace, plan-review, plugin, scheduler-app and GC HTTP routes."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import unquote

from .dashboard_mobile_routes import (
    AuthDenied,
    _reject as _reject_body,
    _selector as _selector_of,
    is_direct_loopback_request,
    is_tunnel_active,
    publish_cursor,
    resolve_actor,
)
from .bootstrap_eval_policy import BootstrapPolicyError
from .bootstrap_optimization_engine import (
    build_hub_bootstrap_job_descriptor,
    ingest_runtime_observations,
)
from .dashboard_snapshot_service import (
    build_cost_quota_observability,
    build_gc_health_projection,
)
from .dashboard_viewer_redaction import (
    redact_bootstrap_eval_for_viewer,
    redact_cost_summary_for_viewer,
    redact_gc_health_for_viewer,
    redact_pool_quotas_for_viewer,
    redact_public_prior_for_viewer,
    redact_token_summary_for_viewer,
    redact_trellis_context_for_viewer,
)
from .device_pairing_policy import DevicePairingError
from .journal_fencing_primitives import FencingError
from .layered_config_manager import (
    LayeredConfigError,
    apply_config_patch,
    load_effective_config,
    read_project_layer_config,
)
from .cross_session_messenger import CrossSessionError, submit_start_session_intent
from .mobile_task_executor_render import _git_text
from .mobile_task_turn_store import (
    TaskTurnError,
    iter_active_turns,
    resolve_turn_store_dir,
    scan_task_turns_strict,
)
from .paths import resolve_project_runtime_dir
from .plan_cross_review_policy import PlanCrossReviewPolicyError, round_visibility
from .process_tree_stop_proof import issue_bound_stop_proof
from .project_capability_matrix import fallback_runtime_paths
from .runtime_gc_executor import (
    RuntimeGcExecutionError,
    apply_runtime_gc,
    compute_plan_digest,
    plan_runtime_gc,
)
from .runtime_gc_policy import RuntimeGcPolicyError, normalize_runtime_gc_policy
from .runtime_lifecycle_scanner import (
    scan_runtime_lifecycle,
    summarize_runtime_lifecycle,
)
from .scheduler_executor_inspector import build_scheduler_app_status
from .scheduler_instance_lease import (
    LeaseCorruptError,
    LeaseFencingError,
    peek_lease_state,
)
from .session_lifecycle_projector import get_project_session_detail, list_project_sessions
from .semantic_checkpoint_policy import _normalize_recent_failed_fingerprints
from .session_rotation_coordinator import (
    SessionRotationError,
    _derive_rotation_id,
    lookup_existing_rotation_intent,
    plan_and_commit_session_rotation,
    recover_aborted_rotation,
)
from .session_thread_handoff import (
    INTENT_ALLOWED_PERMISSIONS,
    SessionHandoffError,
    normalize_permission_set,
)
from .store_semantic_checkpoints import (
    ProjectSemanticStoreError,
    list_semantic_checkpoints,
    read_rotation_intent,
)
from .store_locked_json import canonical_digest
from .store_session_thread_ledger import (
    SessionThreadLedgerCorruptError,
    load_session_ledger,
)
from .store_bootstrap_lessons import (
    BootstrapLedgerCorruptError,
    get_bootstrap_summary,
    list_lessons,
    stop_or_rollback_l2_trial,
)
from .telemetry.trace_plan_closure import (
    _normalize_plan_review_counts,
    _project_plan,
)
from .trace_lane_registry import (
    build_trace_timeline,
    load_merged_plan_review_ledger,
    plan_activity_ms,
    plan_sha256 as _trace_plan_sha,
)
from .trellis_dispatch_context import build_trellis_dispatch_context
from .trace_timeline_contract import (
    MAX_EXPORT_BYTES,
    MAX_EXPORT_FLOWS,
    MAX_EXPORT_SPANS,
    TraceTimelineError,
    export_chrome_trace_json,
)
from .trellis_spec_plugin import (
    TRELLIS_PLUGIN_ID,
    index_trellis_workspace,
    resolve_trellis_plugin_state,
)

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


def _scrub_viewer_trace_labels(timeline: dict, role: str) -> dict:
    if role != "viewer" or not isinstance(timeline, dict):
        return timeline
    spans = timeline.get("spans")
    if isinstance(spans, list):
        for span in spans:
            if not isinstance(span, dict) or span.get("source_kind") != "cli_dispatch":
                continue
            label = span.get("label")
            if isinstance(label, str) and " " in label:
                span["label"] = label.split(" ", 1)[0]
    return timeline


def _build_timeline(handler, query, selector, actor: dict) -> dict:
    root, _entry, cfg, project_id = _target(handler, selector)
    effective = _effective(root, cfg)
    limit, cursor, sources = _parse_trace_params(query)
    order = _parse_trace_order(query)
    _queued, in_flight = _count_turn_states(root)
    role = actor.get("role") or "viewer"
    timeline = build_trace_timeline(
        root,
        project_id=project_id,
        actor_role=role,
        effective_config=effective,
        session_ledger_path=_master_session_ledger(handler),
        plan_ledger_path=_plan_ledger_path(root),
        source_filter=sources,
        limit=limit,
        cursor=cursor,
        in_flight_attempts=in_flight,
        order=order,
        global_config_path=cfg.get("global_config_path"),
    )
    return _scrub_viewer_trace_labels(timeline, role)


_TASK_TRACE_KEYS = frozenset({
    "scope",
    "task_key",
    "run_version",
    "projection_revision",
    "status",
    "q",
    "check_task_key",
    "check_run_version",
    "from_ms",
    "to_ms",
})
_TRACE_COMMON_KEYS = frozenset({"project", "project_id"})
_TRACE_MODE_KEYS = {
    "tasks": _TRACE_COMMON_KEYS | frozenset({
        "status", "q", "from_ms", "to_ms", "limit", "cursor", "check_task_key", "check_run_version",
    }),
    "timeline": _TRACE_COMMON_KEYS | frozenset({
        "scope", "task_key", "run_version", "order", "sources", "limit", "cursor",
    }),
    "export": _TRACE_COMMON_KEYS | frozenset({
        "scope", "task_key", "run_version", "order", "sources", "projection_revision",
    }),
}


def _raw_query_map(handler, query) -> dict[str, list[str]]:
    raw_path = getattr(handler, "path", None)
    if isinstance(raw_path, str) and "?" in raw_path:
        from urllib.parse import parse_qs, urlsplit

        parsed = parse_qs(urlsplit(raw_path).query, keep_blank_values=True)
        return {str(k): [str(v) for v in vals] for k, vals in parsed.items()}
    if isinstance(query, dict):
        out: dict[str, list[str]] = {}
        for k, vals in query.items():
            if isinstance(vals, (list, tuple)):
                out[str(k)] = ["" if v is None else str(v) for v in vals]
            elif vals is not None:
                out[str(k)] = [str(vals)]
        return out
    return {}


def _has_task_trace_selector(qmap: dict[str, list[str]]) -> bool:
    return any(key in qmap for key in _TASK_TRACE_KEYS)


def _validate_trace_mode_keys(mode: str, qmap: dict[str, list[str]]) -> None:
    allowed = _TRACE_MODE_KEYS.get(mode)
    if allowed is None:
        raise SessionRouteError("invalid_trace_query", 400)
    unknown = set(qmap.keys()) - allowed
    if unknown:
        raise SessionRouteError("invalid_trace_query", 400)
    for key in ("project", "project_id"):
        vals = qmap.get(key)
        if vals is not None and (len(vals) != 1 or not vals[0].strip()):
            raise SessionRouteError("invalid_trace_query", 400)
    proj_vals = qmap.get("project")
    pid_vals = qmap.get("project_id")
    if proj_vals is not None and pid_vals is not None:
        if proj_vals[0].strip() != pid_vals[0].strip():
            raise SessionRouteError("invalid_trace_query", 400)
    if proj_vals is None:
        raise SessionRouteError("invalid_trace_query", 400)


def _single_nonblank_value(
    qmap: dict[str, list[str]], key: str, *, required: bool = False, code: str = "invalid_trace_task_selector"
) -> str | None:
    vals = qmap.get(key)
    if vals is None:
        if required:
            raise SessionRouteError(code, 400)
        return None
    if len(vals) != 1:
        raise SessionRouteError(code, 400)
    text = vals[0].strip()
    if not text:
        raise SessionRouteError(code, 400)
    return text


def _parse_optional_int_param(qmap: dict[str, list[str]], key: str, *, minimum: int | None = None) -> int | None:
    vals = qmap.get(key)
    if vals is None:
        return None
    if len(vals) != 1:
        raise SessionRouteError("invalid_trace_query", 400)
    raw = vals[0].strip()
    if not raw:
        raise SessionRouteError("invalid_trace_query", 400)
    try:
        value = int(raw)
    except ValueError:
        raise SessionRouteError("invalid_trace_query", 400) from None
    if minimum is not None and value < minimum:
        raise SessionRouteError("invalid_trace_query", 400)
    return value


def _parse_task_sources(qmap: dict[str, list[str]]) -> list[str] | None:
    vals = qmap.get("sources")
    if vals is None:
        return None
    from .trace_timeline_contract import TRACE_SOURCE_KINDS

    allowed_sources = set(TRACE_SOURCE_KINDS)
    items: list[str] = []
    for entry in vals:
        if not entry.strip():
            raise SessionRouteError("invalid_trace_query", 400)
        for part in entry.split(","):
            token = part.strip()
            if not token or token not in allowed_sources:
                raise SessionRouteError("invalid_trace_query", 400)
            items.append(token)
    return items or None


def _validate_task_trace_query(mode: str, qmap: dict[str, list[str]]) -> dict[str, object]:
    _validate_trace_mode_keys(mode, qmap)
    scope = _single_nonblank_value(qmap, "scope", required=(mode in ("timeline", "export")))
    if scope is not None and scope != "task":
        raise SessionRouteError("invalid_trace_task_selector", 400)
    task_key = _single_nonblank_value(qmap, "task_key", required=(mode in ("timeline", "export")))
    run_version = _single_nonblank_value(qmap, "run_version", required=(mode in ("timeline", "export")))
    projection_revision = _single_nonblank_value(qmap, "projection_revision", required=(mode == "export"))
    has_check_task = "check_task_key" in qmap
    has_check_run = "check_run_version" in qmap
    if has_check_task != has_check_run:
        raise SessionRouteError("invalid_trace_task_selector", 400)
    check_task_key = _single_nonblank_value(qmap, "check_task_key")
    check_run_version = _single_nonblank_value(qmap, "check_run_version")
    if check_task_key is not None and "cursor" in qmap:
        raise SessionRouteError("invalid_trace_query", 400)
    if mode == "export" and ("limit" in qmap or "cursor" in qmap):
        raise SessionRouteError("invalid_trace_query", 400)
    status_vals = qmap.get("status")
    status: str | None = None
    if status_vals is not None:
        if len(status_vals) != 1 or not status_vals[0].strip():
            raise SessionRouteError("invalid_trace_query", 400)
        status = status_vals[0].strip()
    q_vals = qmap.get("q")
    q_text: str | None = None
    if q_vals is not None:
        if len(q_vals) != 1 or not q_vals[0].strip():
            raise SessionRouteError("invalid_trace_query", 400)
        stripped_q = q_vals[0].strip()
        if stripped_q:
            q_text = stripped_q
    order_vals = qmap.get("order")
    order: str | None = None
    if order_vals is not None:
        if len(order_vals) != 1 or order_vals[0].strip() not in ("asc", "latest"):
            raise SessionRouteError("invalid_trace_query", 400)
        order = order_vals[0].strip()
    cursor: str | None = None
    if "cursor" in qmap:
        cursor = _single_nonblank_value(qmap, "cursor", code="invalid_trace_cursor")
    limit = _parse_optional_int_param(qmap, "limit", minimum=1)
    max_limit = 100 if mode == "tasks" else 500
    if limit is not None and limit > max_limit:
        raise SessionRouteError("invalid_trace_query", 400)
    from_ms = _parse_optional_int_param(qmap, "from_ms", minimum=0)
    to_ms = _parse_optional_int_param(qmap, "to_ms", minimum=0)
    if from_ms is not None and to_ms is not None and from_ms >= to_ms:
        raise SessionRouteError("invalid_trace_query", 400)
    sources = _parse_task_sources(qmap)
    params: dict[str, object] = {}
    if scope is not None:
        params["scope"] = scope
    if task_key is not None:
        params["task_key"] = task_key
    if run_version is not None:
        params["run_version"] = run_version
    if projection_revision is not None:
        params["projection_revision"] = projection_revision
    if status is not None:
        params["status"] = status
    if q_text is not None:
        params["q"] = q_text
    if check_task_key is not None and check_run_version is not None:
        params["check_task_key"] = check_task_key
        params["check_run_version"] = check_run_version
    if cursor is not None:
        params["cursor"] = cursor
    if limit is not None:
        params["limit"] = limit
    if from_ms is not None:
        params["from_ms"] = from_ms
    if to_ms is not None:
        params["to_ms"] = to_ms
    if order is not None:
        params["order"] = order
    if sources is not None:
        params["sources"] = sources
    return params


def _trace_task_query(handler, query, selector, *, mode: str) -> dict:
    actor = _read_actor(handler)
    qmap = _raw_query_map(handler, query)
    params = _validate_task_trace_query(mode, qmap)
    try:
        root, entry, cfg, resolved_project_id = _target(handler, selector)
    except SessionRouteError as exc:
        if exc.status_code == 404:
            raise SessionRouteError("trace_task_not_found", 404) from None
        raise
    except (KeyError, LookupError, ValueError):
        raise SessionRouteError("trace_task_not_found", 404) from None
    registered_project_id = entry.get("project_id") if isinstance(entry, dict) else None
    if not registered_project_id or str(registered_project_id) != resolved_project_id:
        raise SessionRouteError("trace_task_not_found", 404)
    proj_param = _single_nonblank_value(qmap, "project", code="invalid_trace_query")
    if proj_param is not None and proj_param != resolved_project_id:
        raise SessionRouteError("invalid_trace_query", 400)
    from .trace_lane_registry import query_trace_tasks
    from .trace_timeline_contract import TraceTaskError

    try:
        return query_trace_tasks(
            root,
            project_id=resolved_project_id,
            actor=actor,
            mode=mode,
            global_config_path=cfg.get("global_config_path"),
            **params,
        )
    except TraceTaskError as exc:
        raise SessionRouteError(exc.code, exc.status) from None


def _trace_timeline(handler, query, selector) -> dict:
    actor = _read_actor(handler)
    return _build_timeline(handler, query, selector, actor)


def _trace_export_has_pagination(handler, query) -> bool:
    qmap = _raw_query_map(handler, query)
    for key in ("limit", "cursor"):
        vals = qmap.get(key)
        if vals is not None and any(str(v).strip() for v in vals):
            return True
    return False


def _full_trace_export_timeline(handler, query, selector, actor) -> dict:
    root, _entry, cfg, project_id = _target(handler, selector)
    effective = _effective(root, cfg)
    _limit, _cursor, sources = _parse_trace_params(query)
    order = _parse_trace_order(query)
    _queued, in_flight = _count_turn_states(root)
    role = actor.get("role") or "viewer"
    from . import trace_lane_registry

    builder = getattr(trace_lane_registry, "build_trace_timeline_export", None)
    if callable(builder):
        timeline = builder(
            root,
            project_id=project_id,
            actor_role=role,
            effective_config=effective,
            session_ledger_path=_master_session_ledger(handler),
            plan_ledger_path=_plan_ledger_path(root),
            source_filter=sources,
            in_flight_attempts=in_flight,
            order=order,
            max_export_spans=MAX_EXPORT_SPANS,
            max_export_flows=MAX_EXPORT_FLOWS,
            global_config_path=cfg.get("global_config_path"),
        )
    else:
        timeline = _build_timeline(handler, query, selector, actor)
    return _scrub_viewer_trace_labels(timeline, role)


def _trace_export(handler, query, selector) -> dict:
    actor = _read_actor(handler)
    role = actor.get("role") or "viewer"
    if _trace_export_has_pagination(handler, query):
        timeline = _build_timeline(handler, query, selector, actor)
    else:
        timeline = _full_trace_export_timeline(handler, query, selector, actor)
    return export_chrome_trace_json(
        timeline, actor_role=role, max_export_bytes=MAX_EXPORT_BYTES)


def _plan_review_max_total_dirs(handler) -> int:
    state = _state(handler)
    options = state.get("snapshot_options") if isinstance(state, dict) else None
    raw = options.get("plan_review_max_total_dirs") if isinstance(options, dict) else None
    if raw is None or isinstance(raw, bool):
        return 512
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 512
    return max(0, value)


def _merged_plan_ledger(handler, root) -> dict:
    return load_merged_plan_review_ledger(
        root,
        primary_ledger_path=_plan_ledger_path(root),
        max_total_dirs=_plan_review_max_total_dirs(handler),
    )


def _parse_plan_pagination(query) -> tuple[int, int]:
    def _value(key: str, default: int) -> int:
        raw = _query_first(query, key)
        if raw is None or raw == "":
            return default
        if isinstance(raw, bool):
            raise SessionRouteError("invalid_pagination", 400)
        try:
            return int(raw)
        except (TypeError, ValueError):
            raise SessionRouteError("invalid_pagination", 400) from None
    offset = _value("offset", 0)
    limit = _value("limit", 32)
    if offset < 0 or not 1 <= limit <= 128:
        raise SessionRouteError("invalid_pagination", 400)
    return offset, limit


def _diag_count(value) -> int:
    return value if type(value) is int and value >= 0 else 0


def _diag_len(value) -> int:
    return len(value) if isinstance(value, (list, tuple)) else 0


def _plan_diagnostics(merged, role: str, *,
                      extra_warnings=()) -> dict:
    raw = merged.get("diagnostics") if isinstance(merged, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    warnings = [item for item in (raw.get("warnings") or [])
                if isinstance(item, str)]
    for warning in extra_warnings:
        if isinstance(warning, str) and warning not in warnings:
            warnings.append(warning)
    result = {
        "corrupt": _diag_count(raw.get("corrupt")),
        "unreadable": _diag_count(raw.get("unreadable")),
        "truncated": bool(raw.get("truncated")),
        "complete_scan": bool(merged.get("complete_scan"))
        if isinstance(merged, dict) else False,
        "scanned_dirs": _diag_count(merged.get("scanned_dirs"))
        if isinstance(merged, dict) else 0,
        "total_request_dirs": _diag_count(merged.get("total_request_dirs"))
        if isinstance(merged, dict) else 0,
        "unsafe_path_count": _diag_len(raw.get("unsafe_paths")),
        "receipt_mismatch_count": _diag_len(raw.get("receipt_mismatches")),
        "version_conflict_count": _diag_len(raw.get("version_conflicts")),
        "warnings": warnings,
    }
    if role != "viewer":
        result["unsafe_paths"] = copy.deepcopy(
            list(raw.get("unsafe_paths") or []))
        result["receipt_mismatches"] = copy.deepcopy(
            list(raw.get("receipt_mismatches") or []))
        result["version_conflicts"] = copy.deepcopy(
            list(raw.get("version_conflicts") or []))
    return result


def _plan_entry_sort_key(record) -> tuple:
    if not isinstance(record, dict):
        return (0.0, "", "")
    return (
        -float(plan_activity_ms(record)),
        str(record.get("plan_id") or ""),
        _trace_plan_sha(record),
    )


def _plan_reviews(handler, query, selector) -> dict:
    actor = _read_actor(handler)
    root, _entry, _cfg, project_id = _target(handler, selector)
    role = actor.get("role") or "viewer"
    offset, limit = _parse_plan_pagination(query)
    merged = _merged_plan_ledger(handler, root)
    conflicting = set(merged.get("conflicting_plan_ids") or [])
    entries = [item for item in (merged.get("entries") or [])
               if isinstance(item, dict)]
    entries.sort(key=_plan_entry_sort_key)
    projected = [
        _project_plan(
            record, str(record.get("plan_id") or ""), role,
            conflicting=str(record.get("plan_id") or "") in conflicting)
        for record in entries
    ]
    page = projected[offset:offset + limit]
    next_offset = offset + len(page)
    has_more = next_offset < len(projected)
    complete_scan = bool(merged.get("complete_scan"))
    conflicting_ids = list(merged.get("conflicting_plan_ids") or [])
    return {
        "schema": "plan-cross-review-projection/1",
        "project_id": project_id,
        "plan_count": len(projected),
        "plans": page,
        "complete_scan": complete_scan,
        "conflicting_plan_ids": [] if role == "viewer" else conflicting_ids,
        "conflicting_plan_count": len(conflicting_ids),
        "pagination": {
            "offset": offset,
            "limit": limit,
            "total_plans": len(projected),
            "scanned_dirs": merged.get("scanned_dirs"),
            "total_request_dirs": merged.get("total_request_dirs"),
            "complete_scan": complete_scan,
            "has_more": has_more,
            "next_offset": next_offset if has_more else None,
        },
        "diagnostics": _plan_diagnostics(merged, role),
    }


def _plan_wanted_sha(query) -> str | None:
    raw = _query_first(query, "plan_sha256")
    if raw is None:
        return None
    text = raw.strip() if isinstance(raw, str) else str(raw).strip()
    return text or None


def _plan_sha_list(matches, role: str) -> list[str]:
    if role == "viewer":
        return []
    values: list[str] = []
    for item in matches:
        sha = _trace_plan_sha(item)
        if sha and sha not in values:
            values.append(sha)
    return values


def _plan_not_found_error(plan_id: str, *, complete_scan: bool,
                          diagnostics: dict, code: str) -> SessionRouteError:
    payload = {
        "error": code,
        "code": code,
        "plan_id": plan_id,
        "scan_incomplete": not complete_scan,
        "complete_scan": bool(complete_scan),
        "diagnostics": diagnostics,
    }
    return SessionRouteError(code, 404, payload=payload)


def _plan_detail_by_sha(matches, plan_id: str, role: str, wanted_sha: str,
                        complete_scan: bool, conflicting: bool,
                        merged) -> dict:
    matched = next(
        (item for item in matches
         if _trace_plan_sha(item) == wanted_sha), None)
    if matched is not None:
        projection = _project_plan(
            matched, plan_id, role, conflicting=conflicting)
        projection["complete_scan"] = bool(complete_scan)
        projection["diagnostics"] = _plan_diagnostics(merged, role)
        return projection
    code = ("plan_not_found" if complete_scan
            else "plan_not_found_in_scanned_window")
    raise _plan_not_found_error(
        plan_id, complete_scan=complete_scan,
        diagnostics=_plan_diagnostics(merged, role), code=code)


def _plan_detail_incomplete(matches, plan_id: str, role: str,
                            merged) -> dict:
    raw_diag = merged.get("diagnostics") if isinstance(merged, dict) else None
    incomplete_extra = ["plan_ledger_scan_incomplete",
                        "unverified_plan_id_uniqueness"]
    if isinstance(raw_diag, dict) and raw_diag.get("truncated"):
        incomplete_extra.insert(0, "plan_ledger_scan_truncated")
    diagnostics = _plan_diagnostics(
        merged, role, extra_warnings=tuple(incomplete_extra))
    return {
        "schema": "plan-cross-review-detail/1",
        "plan_id": plan_id,
        "plan": None,
        "complete_scan": False,
        "unverified_plan_id_uniqueness": True,
        "ambiguous_plan_id": len(matches) > 1,
        "matched_version_count": len(matches),
        "matched_plan_sha256s": _plan_sha_list(matches, role),
        "diagnostics": diagnostics,
    }


def _plan_detail_conflict(matches, plan_id: str, role: str,
                          merged) -> dict:
    diagnostics = _plan_diagnostics(
        merged, role, extra_warnings=("plan_id_version_conflict",))
    return {
        "schema": "plan-cross-review-detail/1",
        "plan_id": plan_id,
        "plan": None,
        "complete_scan": True,
        "ambiguous_plan_id": True,
        "conflicting_version_count": len(matches),
        "conflicting_plan_sha256s": _plan_sha_list(matches, role),
        "diagnostics": diagnostics,
    }


def _plan_review_detail(handler, query, selector, plan_id: str) -> dict:
    actor = _read_actor(handler)
    root, _entry, _cfg, _project_id = _target(handler, selector)
    role = actor.get("role") or "viewer"
    merged = _merged_plan_ledger(handler, root)
    complete_scan = bool(merged.get("complete_scan"))
    versions = merged.get("versions_by_plan_id")
    raw_matches = versions.get(plan_id) if isinstance(versions, dict) else []
    matches = [item for item in (raw_matches or [])
               if isinstance(item, dict)]
    conflicting = plan_id in set(merged.get("conflicting_plan_ids") or [])
    wanted_sha = _plan_wanted_sha(query)
    if wanted_sha:
        return _plan_detail_by_sha(
            matches, plan_id, role, wanted_sha, complete_scan,
            conflicting, merged)
    if not complete_scan:
        return _plan_detail_incomplete(matches, plan_id, role, merged)
    if not matches:
        raise _plan_not_found_error(
            plan_id, complete_scan=True,
            diagnostics=_plan_diagnostics(merged, role),
            code="plan_review_not_found")
    if len(matches) > 1:
        return _plan_detail_conflict(matches, plan_id, role, merged)
    projection = _project_plan(
        matches[0], plan_id, role, conflicting=conflicting)
    projection["complete_scan"] = True
    projection["ambiguous_plan_id"] = False
    projection["diagnostics"] = _plan_diagnostics(merged, role)
    return projection


def _plugin_metadata(root, effective: dict, *,
                     in_flight_attempts: int = 0) -> tuple[list[dict], dict]:
    enabled = effective.get("enabled_plugins")
    enabled = [item for item in enabled if isinstance(item, str)] if isinstance(enabled, (list, tuple)) else []
    state = resolve_trellis_plugin_state(effective, in_flight_attempts=in_flight_attempts)
    index = index_trellis_workspace(root, enabled=(state == "enabled"))
    trellis = {
        "plugin_id": TRELLIS_PLUGIN_ID,
        "state": state,
        "active": bool(index.get("active")),
        "spec_count": len(index.get("specs") or []),
        "task_count": len(index.get("tasks") or []),
        "truncated": bool(index.get("truncated")),
        "skipped_unsafe": int(index.get("skipped_unsafe") or 0),
    }
    rows = [trellis]
    for plugin_id in enabled:
        if plugin_id and plugin_id != TRELLIS_PLUGIN_ID:
            rows.append({
                "plugin_id": plugin_id,
                "state": "enabled",
                "active": True,
                "spec_count": 0,
                "task_count": 0,
                "truncated": False,
                "skipped_unsafe": 0,
            })
    return rows, index


def _attach_trellis_task_files(root, effective: dict, index: dict) -> None:
    tasks = index.get("tasks") if isinstance(index, dict) else None
    if not isinstance(tasks, list):
        return
    found = {}
    for task in tasks:
        if not isinstance(task, dict):
            continue
        name = task.get("task_name") or task.get("task_id")
        if not isinstance(name, str) or not name:
            continue
        try:
            context = build_trellis_dispatch_context(
                root, effective, role_kind="all", trellis_task=name)
        except (OSError, ValueError):
            continue
        for ref in context.get("refs") or []:
            if (isinstance(ref, dict)
                    and str(ref.get("path") or "").startswith(".trellis/tasks/")):
                found[ref["path"]] = ref
    if found:
        index["task_files"] = [found[path] for path in sorted(found)]


def _project_layer_config(root, cfg) -> tuple[dict, str | None]:
    try:
        return read_project_layer_config(
            Path(root), project_config_path=cfg.get("project_config_path"))
    except (LayeredConfigError, OSError, ValueError):
        raise SessionRouteError("config_unavailable", 500) from None


def _read_gc_health(root, effective) -> dict:
    """Best-effort read-only GC projection; never block the plugins route."""
    try:
        summary = summarize_runtime_lifecycle(
            Path(root), policy=effective.get("runtime_gc_policy"), fast_mode=True)
        return build_gc_health_projection(summary)
    except (OSError, ValueError, RuntimeGcPolicyError):
        return {
            "metrics_status": "unknown_read_error",
            "resumable_count": None, "gc_candidate_count": None,
            "reclaimable_bytes": None, "bloat_warning": None,
            "fast_mode": True, "deep_scan_skipped": False,
            "resumable_items": [],
        }


def _plugins(handler, selector) -> dict:
    actor = _read_actor(handler)
    root, _entry, cfg, project_id = _target(handler, selector)
    view = _effective_view(root, cfg)
    effective = view.get("effective") or {}
    project_sha = view.get("project_sha256")
    _queued, in_flight = _count_turn_states(root)
    role = actor.get("role") or "viewer"
    rows, index = _plugin_metadata(root, effective, in_flight_attempts=in_flight)
    observability = build_cost_quota_observability(
        Path(root), global_config_path=cfg.get("global_config_path"),
        project_config_path=cfg.get("project_config_path"),
        effective_config=effective)
    gc_health = _read_gc_health(root, effective)
    payload = {
        "schema": "plugins-view/1", "project_id": project_id,
        "role": role, "viewer": role == "viewer", "redacted": role == "viewer",
    }
    if role == "viewer":
        payload["plugins"] = [
            {key: row[key] for key in ("plugin_id", "state", "spec_count", "task_count")}
            for row in rows
        ]
        payload["cost_summary"] = redact_cost_summary_for_viewer(
            observability["cost_summary"])
        payload["pool_quotas"] = redact_pool_quotas_for_viewer(
            observability["pool_quotas"])
        payload["token_summary"] = redact_token_summary_for_viewer(
            observability["token_summary"])
        payload["public_prior"] = redact_public_prior_for_viewer(
            observability["public_prior"])
        payload["gc_health"] = redact_gc_health_for_viewer(gc_health)
        return payload
    indexed_files = list(index.get("specs") or []) + list(index.get("tasks") or [])
    for row in rows:
        row["version"] = project_sha
        row["etag"] = project_sha
        if row.get("plugin_id") == TRELLIS_PLUGIN_ID:
            row["indexed_files"] = indexed_files
    project_raw, _project_layer_sha = _project_layer_config(root, cfg)
    raw_enabled = project_raw.get("enabled_plugins")
    project_enabled = (
        [item for item in raw_enabled if isinstance(item, str)]
        if isinstance(raw_enabled, (list, tuple)) else [])
    payload["plugins"] = rows
    payload["project_sha256"] = project_sha
    payload["enabled_plugins"] = list(effective.get("enabled_plugins") or [])
    payload["project_enabled_plugins"] = project_enabled
    payload["plugin_configs"] = dict(effective.get("plugin_configs") or {})
    payload["trellis_index"] = index
    _attach_trellis_task_files(root, effective, index)
    payload["cost_summary"] = observability["cost_summary"]
    payload["pool_quotas"] = observability["pool_quotas"]
    payload["roster_drift_alerts"] = observability["roster_drift_alerts"]
    payload["cost_quota_policy_source"] = observability["cost_quota_policy_source"]
    payload["cost_quota_policy_digest"] = observability["cost_quota_policy_digest"]
    payload["token_summary"] = observability["token_summary"]
    payload["public_prior"] = observability["public_prior"]
    payload["gc_health"] = gc_health
    return payload


def _expected_sha_argument(handler, payload) -> str | None:
    keys = ("expected_sha256", "expected_version", "cas_version")
    present = [key for key in keys if key in payload]
    if_match = handler.headers.get("If-Match")
    if not present and if_match is None:
        raise SessionRouteError("expected_sha256_required", 400)
    if present:
        raw = payload[present[0]]
        if raw is None:
            return None
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        raise SessionRouteError("expected_sha256_required", 400)
    if isinstance(if_match, str) and if_match.strip():
        return if_match.strip()
    raise SessionRouteError("expected_sha256_required", 400)


def _apply_plugin_toggle(handler, root, cfg, patch, expected_sha_arg) -> dict:
    patch_kwargs = {
        "target_scope": "project", "expected_sha256": expected_sha_arg, "require_cas": True,
        "global_config_path": cfg.get("global_config_path"),
        "project_config_path": cfg.get("project_config_path"),
    }
    lock = _state(handler).get("write_lock")
    if lock is not None:
        with lock:
            return apply_config_patch(Path(root), patch, **patch_kwargs)
    return apply_config_patch(Path(root), patch, **patch_kwargs)


def _toggle_plugin(handler, body, selector) -> dict:
    _require_owner(handler)
    payload, chosen = _read_body(handler, body, selector)
    plugin_id = payload.get("plugin_id")
    if not isinstance(plugin_id, str) or not plugin_id.strip():
        raise SessionRouteError("invalid_plugin_id", 400)
    plugin_id = plugin_id.strip()
    enabled = payload.get("enabled")
    if not isinstance(enabled, bool):
        raise SessionRouteError("invalid_enabled_flag", 400)
    expected_sha_arg = _expected_sha_argument(handler, payload)
    root, _entry, cfg, project_id = _target(handler, chosen)
    if expected_sha_arg is None:
        updated = [plugin_id] if enabled else []
    else:
        project_raw, _project_layer_sha = _project_layer_config(root, cfg)
        raw_enabled = project_raw.get("enabled_plugins")
        updated = [item for item in raw_enabled if isinstance(item, str)] if isinstance(raw_enabled, (list, tuple)) else []
        if enabled:
            if plugin_id not in updated:
                updated.append(plugin_id)
        else:
            updated = [item for item in updated if item != plugin_id]
    applied = _apply_plugin_toggle(
        handler, root, cfg, {"enabled_plugins": updated}, expected_sha_arg)
    publish_cursor(handler, "plugin_toggled", {
        "project_id": project_id, "plugin_id": plugin_id, "enabled": enabled,
    })
    return {
        "ok": True, "project_id": project_id, "plugin_id": plugin_id, "enabled": enabled,
        "applied_sha256": applied["applied_sha256"], "enabled_plugins": updated,
    }


def _trellis_context_for_status(root, cfg) -> dict:
    effective = _effective_view(root, cfg).get("effective") or {}
    try:
        context = build_trellis_dispatch_context(
            root, effective, role_kind="all")
    except (OSError, ValueError):
        context = None
    if not isinstance(context, dict):
        context = {
            "schema": "trellis-dispatch-context/1",
            "plugin_state": "unknown",
            "active": False,
            "material_paths": [],
            "refs": [],
            "spec_count": 0,
            "task_info": None,
            "citation_only": True,
            "diagnostics": [],
        }
    context = dict(context)
    context.setdefault("plugin_id", TRELLIS_PLUGIN_ID)
    try:
        state = resolve_trellis_plugin_state(effective)
        index = index_trellis_workspace(root, enabled=(state == "enabled"))
        task_count = len(index.get("tasks") or [])
    except (OSError, ValueError):
        task_count = 0
    context["task_count"] = task_count
    return context


def _bootstrap_status(handler, query, selector) -> dict:
    actor = _read_actor(handler)
    chosen = _query_first(query, "project_id") or selector
    root, _entry, cfg, project_id = _target(handler, chosen)
    role = actor.get("role") or "viewer"
    try:
        summary = get_bootstrap_summary(root)
        hub_job = build_hub_bootstrap_job_descriptor(root)
        lessons = [
            {**lesson, "citation_only": True}
            for lesson in list_lessons(root) if isinstance(lesson, dict)
        ]
    except BootstrapLedgerCorruptError:
        error_payload = {
            "ok": False,
            "status": "ledger_corrupt",
            "ledger_corrupt": True,
            "code": "bootstrap_ledger_corrupt",
        }
        if role == "viewer":
            error_payload["redacted"] = True
        raise SessionRouteError(
            "bootstrap_ledger_corrupt", 500, payload=error_payload) from None
    eval_payload = {
        "schema": "bootstrap-eval-status/1",
        "status": "ok",
        "ledger_corrupt": False,
        "summary": summary,
        "hub_job": hub_job,
        "lessons": lessons,
    }
    trellis_context = _trellis_context_for_status(root, cfg)
    if role == "viewer":
        return {
            "ok": True,
            "status": "ok",
            "project_id": project_id,
            "bootstrap_eval": redact_bootstrap_eval_for_viewer(eval_payload),
            "trellis_context": redact_trellis_context_for_viewer(trellis_context),
            "viewer": True,
            "redacted": True,
        }
    return {
        "ok": True,
        "status": "ok",
        "project_id": project_id,
        "bootstrap_eval": eval_payload,
        "trellis_context": trellis_context,
    }


def _bootstrap_ingest(handler, body, selector) -> dict:
    _require_owner(handler)
    payload, chosen = _read_body(handler, body, selector)
    del payload
    root, _entry, _cfg, project_id = _target(handler, chosen)
    result = ingest_runtime_observations(root)
    if result.get("added", 0) > 0:
        publish_cursor(handler, "bootstrap_observations_ingested", {
            "project_id": project_id,
            "event_type": "bootstrap_observations_ingested",
            "status": "ok",
            "added": result.get("added"),
            "total_observations": result.get("total_observations"),
        })
    return {"ok": True, "project_id": project_id, **result}


def _bootstrap_l2_rollback(handler, body, selector) -> dict:
    _require_owner(handler)
    payload, chosen = _read_body(handler, body, selector)
    trial_id = payload.get("trial_id")
    reason = payload.get("reason")
    if not isinstance(trial_id, str) or not trial_id.strip():
        raise SessionRouteError("invalid_trial_id", 400)
    if not isinstance(reason, str) or not reason.strip():
        raise SessionRouteError("invalid_reason", 400)
    root, _entry, _cfg, project_id = _target(handler, chosen)
    try:
        result = stop_or_rollback_l2_trial(
            root, trial_id.strip(), reason=reason.strip(), rollback=True)
    except BootstrapPolicyError as error:
        code = getattr(error, "code", None) or str(error)
        if code == "trial_not_found":
            raise SessionRouteError("trial_not_found", 404) from None
        raise SessionRouteError(code, 400) from None
    publish_cursor(handler, "bootstrap_l2_trial_rolled_back", {
        "project_id": project_id,
        "event_type": "bootstrap_l2_trial_rolled_back",
        "trial_id": result.get("trial_id"),
        "status": result.get("status"),
    })
    return {
        "ok": True,
        "project_id": project_id,
        "trial_id": result.get("trial_id"),
        "status": result.get("status"),
        "trial": result.get("trial"),
        "baseline_snapshot": result.get("baseline_snapshot"),
    }


def _norm_project_root(value) -> str | None:
    if not isinstance(value, (str, os.PathLike)):
        return None
    try:
        text = os.fspath(value)
    except TypeError:
        return None
    if not isinstance(text, str) or not text or "\x00" in text:
        return None
    try:
        return os.path.normcase(os.path.abspath(text))
    except (OSError, ValueError):
        return None


def _nonneg_int(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _row_matches_hub_project(row: dict, wanted_root, wanted_id) -> bool:
    raw_root = row.get("project_root")
    root_present = raw_root is not None and raw_root != ""
    row_root = _norm_project_root(raw_root) if root_present else None
    if root_present and row_root is None:
        return False
    row_id = str(row.get("project_id") or "").strip()
    has_root, has_id = row_root is not None, bool(row_id)
    if not has_root and not has_id:
        return False
    if has_root and has_id:
        if wanted_root and wanted_id:
            return row_root == wanted_root and row_id == wanted_id
        if wanted_root:
            return row_root == wanted_root
        return bool(wanted_id) and row_id == wanted_id
    if has_root:
        return bool(wanted_root) and row_root == wanted_root
    return bool(wanted_id) and row_id == wanted_id


def _hub_count(value, override) -> int:
    if override is not None:
        return _nonneg_int(override) or 0
    return _nonneg_int(value) or 0


def _hub_status(raw, *, project_root=None, project_id=None,
                queued_turns=None, in_flight_attempts=None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    projects = raw.get("projects")
    if isinstance(projects, list):
        wanted_root = _norm_project_root(project_root) if project_root is not None else None
        wanted_id = (str(project_id).strip()
                     if project_id is not None and str(project_id).strip() else None)
        row = next((
            item for item in projects
            if isinstance(item, dict)
            and _row_matches_hub_project(item, wanted_root, wanted_id)
        ), None)
        if row is None:
            return {"running": False, "project_mode": "unknown",
                    "active_turn_id": None, "queued_turns": 0, "in_flight_attempts": 0}
    else:
        row = {}
    bridge = row.get("bridge") if isinstance(row.get("bridge"), dict) else {}
    mode = row.get("execution_mode") or row.get("project_mode") or raw.get("project_mode") or "unknown"
    queued_value = row.get("queued_turns")
    if queued_value is None:
        queued_value = raw.get("queued_turns")
    in_flight_value = row.get("in_flight_attempts")
    if in_flight_value is None:
        in_flight_value = raw.get("in_flight_attempts")
    return {
        "running": bool(raw.get("running", bridge.get("running", False))),
        "project_mode": mode if mode in ("active", "paused", "observe") else "unknown",
        "active_turn_id": bridge.get("active_turn_id", row.get("active_turn_id", raw.get("active_turn_id"))),
        "queued_turns": _hub_count(queued_value, queued_turns),
        "in_flight_attempts": _hub_count(in_flight_value, in_flight_attempts),
    }


def _scheduler_hub_status(handler, root, *, project_id=None, queued_turns=None,
                          in_flight_attempts=None) -> dict | None:
    state = _state(handler)
    for key, arg in (("scheduler_hub", root), ("task_bridge", None)):
        source = state.get(key)
        if source is None or not callable(getattr(source, "status", None)):
            continue
        try:
            raw = source.status(arg) if arg is not None else source.status()
        except Exception:
            raw = None
        normalized = _hub_status(
            raw, project_root=root, project_id=project_id,
            queued_turns=queued_turns, in_flight_attempts=in_flight_attempts)
        if normalized is not None:
            return normalized
    if queued_turns is not None or in_flight_attempts is not None:
        return {
            "running": False,
            "project_mode": "unknown",
            "active_turn_id": None,
            "queued_turns": _hub_count(0, queued_turns),
            "in_flight_attempts": _hub_count(0, in_flight_attempts),
        }
    return None


def _fallback_executors(root, cfg: dict, state: dict) -> tuple:
    try:
        return fallback_runtime_paths(
            "turn-executors.json",
            global_config_path=cfg.get("global_config_path"),
            primary_root=state.get("root"),
            target_root=root,
        )
    except (OSError, ValueError):
        return ()


def _read_readonly_lease_info(root, project_id):
    try:
        return peek_lease_state(
            resolve_turn_store_dir(Path(root)), project_id=project_id)
    except (LeaseFencingError, FencingError):
        return {"state": "unsupported"}
    except (LeaseCorruptError, OSError, ValueError):
        return {"state": "unknown"}


def _scheduler_app(handler, selector) -> dict:
    actor = _read_actor(handler)
    state = _state(handler)
    root, _entry, cfg, project_id = _target(handler, selector)
    view = _effective_view(root, cfg)
    effective = view.get("effective") or {}
    project_sha = view.get("project_sha256")
    role = actor.get("role") or "viewer"
    is_viewer = role == "viewer"
    queued, in_flight = _count_turn_states(root)
    lease_info = _read_readonly_lease_info(root, project_id)
    status = build_scheduler_app_status(
        root,
        effective,
        hub_status=_scheduler_hub_status(
            handler, root, project_id=project_id,
            queued_turns=queued, in_flight_attempts=in_flight),
        lease_info=lease_info,
        fallback_executor_paths=_fallback_executors(root, cfg, state),
        actor_role=role,
    )
    status["project_id"] = project_id
    status["project_sha256"] = None if is_viewer else project_sha
    return status


def _normalized_gc_plan(root, policy: dict, *, now_ts=None) -> dict:
    raw = plan_runtime_gc(Path(root), policy=policy, now_ts=now_ts)
    content = {key: value for key, value in raw.items() if key not in ("plan_id", "plan_digest", "created_at")}
    encoded = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    seed = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    plan = dict(raw)
    plan["plan_id"] = "plan-" + seed[:20]
    plan["created_at"] = 0
    plan.pop("plan_digest", None)
    plan["plan_digest"] = compute_plan_digest(plan)
    return plan


def _read_body(handler, body, selector):
    if isinstance(body, dict):
        payload = body
    else:
        payload = handler._body()
    chosen = selector if selector is not None else _selector_of(handler, payload)
    return payload, chosen


def _gc_plan(handler, body, selector) -> dict:
    _require_operator(handler)
    payload, chosen = _read_body(handler, body, selector)
    root, _entry, cfg, project_id = _target(handler, chosen)
    effective = _effective(root, cfg)
    policy = normalize_runtime_gc_policy(effective.get("runtime_gc_policy"))
    scan = scan_runtime_lifecycle(Path(root), policy=policy)
    plan = _normalized_gc_plan(root, policy, now_ts=scan.get("scanned_at"))
    health = scan.get("runtime_health") or {}
    candidates = scan.get("gc_candidates") or []
    return {
        "schema": "runtime-gc-plan-view/1",
        "ok": True,
        "project_id": project_id,
        "project_root": str(Path(root).resolve()),
        "dry_run": True,
        "plan_id": plan["plan_id"],
        "plan_digest": plan["plan_digest"],
        "resumable_items": scan.get("resumable_items") or [],
        "gc_candidates": candidates,
        "gc_candidate_items": candidates,
        "reclaimable_bytes": health.get("reclaimable_bytes", plan.get("total_reclaimable_bytes", 0)),
        "targets": plan.get("targets") or [],
        "policy": plan.get("policy"),
        "runtime_health": health,
    }


def _gc_apply(handler, body, selector) -> dict:
    actor = _require_owner(handler)
    payload, chosen = _read_body(handler, body, selector)
    requested = payload.get("plan_digest")
    if not isinstance(requested, str) or not requested.strip():
        raise SessionRouteError("plan_digest_required", 400)
    requested = requested.strip()
    root, _entry, cfg, _project_id = _target(handler, chosen)
    effective = _effective(root, cfg)
    policy = normalize_runtime_gc_policy(effective.get("runtime_gc_policy"))
    if policy.get("enabled") is not True:
        raise SessionRouteError("gc_policy_disabled", 409)
    fresh = _normalized_gc_plan(root, policy)
    if requested != fresh["plan_digest"]:
        raise SessionRouteError("gc_plan_digest_mismatch", 409)
    receipt = apply_runtime_gc(
        Path(root),
        fresh,
        expected_plan_digest=fresh["plan_digest"],
        authorization={"authorized": True, "actor": actor.get("actor_id") or "owner", "action": "dashboard_gc_apply"},
    )
    publish_cursor(handler, "runtime_gc_applied", {
        "plan_id": fresh["plan_id"],
        "plan_digest": fresh["plan_digest"],
        "deleted_count": receipt.get("deleted_count"),
        "freed_bytes": receipt.get("freed_bytes"),
    })
    result = {
        "ok": True,
        "plan_id": fresh["plan_id"],
        "plan_digest": fresh["plan_digest"],
        "receipt": receipt,
    }
    for key in ("deleted_count", "skipped_count", "failed_count", "freed_bytes"):
        result[key] = receipt.get(key)
    return result


def _path_id(path: str, prefix: str) -> str | None:
    if not path.startswith(prefix):
        return None
    raw = path[len(prefix):]
    if not raw or "/" in raw:
        return None
    decoded = unquote(raw)
    if not decoded or "/" in decoded or "\\" in decoded:
        return None
    return decoded


def handle_session_and_trace_get(handler, path, query, selector) -> bool:
    if path == "/api/v1/sessions":
        _dispatch(handler, lambda: _list_sessions(handler, query, selector), post=False)
        return True
    session_id = _path_id(path, _SESSION_TRAILER)
    if session_id is not None:
        _dispatch(handler, lambda: _session_detail(handler, selector, session_id), post=False)
        return True
    if path == "/api/v1/trace/tasks":
        _dispatch(handler, lambda: _trace_task_query(handler, query, selector, mode="tasks"), post=False)
        return True
    if path in ("/api/v1/trace/timeline", "/api/v1/trace/export"):
        qmap = _raw_query_map(handler, query)
        if _has_task_trace_selector(qmap):
            mode = path.rsplit("/", 1)[-1]
            _dispatch(handler, lambda: _trace_task_query(handler, query, selector, mode=mode), post=False)
            return True
    if path == "/api/v1/trace/timeline":
        _dispatch(handler, lambda: _trace_timeline(handler, query, selector), post=False)
        return True
    if path == "/api/v1/trace/export":
        _dispatch(handler, lambda: _trace_export(handler, query, selector), post=False)
        return True
    if path == "/api/v1/plan-reviews":
        _dispatch(handler, lambda: _plan_reviews(handler, query, selector), post=False)
        return True
    plan_id = _path_id(path, _PLAN_TRAILER)
    if plan_id is not None:
        _dispatch(handler, lambda: _plan_review_detail(handler, query, selector, plan_id), post=False)
        return True
    if path == "/api/v1/plugins":
        _dispatch(handler, lambda: _plugins(handler, selector), post=False)
        return True
    if path == "/api/v1/scheduler/app":
        _dispatch(handler, lambda: _scheduler_app(handler, selector), post=False)
        return True
    if path == "/api/v1/bootstrap/status":
        _dispatch(handler, lambda: _bootstrap_status(handler, query, selector),
                  post=False)
        return True
    return False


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
