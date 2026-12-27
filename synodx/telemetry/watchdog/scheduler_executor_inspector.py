"""Layer 5：调度执行器巡检与只读脱敏投影 —— 只读，绝不暴露池名/模型名/命令串。"""
from __future__ import annotations

import os
import time
from pathlib import Path

from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError, infer_work_approval_mode, resolve_sensitive_read_isolation, validate_readonly_tool_access
from synodx.orchestration.mobile.mobile_task_executor import load_turn_executors, resolve_pool_model
from synodx.orchestration.mobile.mobile_task_turn_isolation import IsolationError, get_active_isolation
from synodx.orchestration.mobile.mobile_task_turn_store import TERMINAL_TURN_STATES, TaskTurnError, _all_turns, resolve_turn_store_dir
from synodx.policy.routing.pool_gate_policy import evaluate_pool_gate
from synodx.orchestration.projects.project_capability_matrix import executor_command_ready, load_exhausted_models, load_model_metadata_index
from synodx.storage.ledgers.store_project_capability_matrix import ProjectCapabilityMatrixCorruptError
from synodx.runtime.discovery.runtime_model_probe import cached_pool_models
from synodx.policy.routing.scheduler_routing_policy import ALLOWED_SCHEDULER_ROUTES
from synodx.policy.routing.user_selection_policy import normalize_pool_usage_weights

VIEWER_SCHEMA = "scheduler-routing-viewer/1"
SCHEDULER_APP_SCHEMA = "scheduler-app-status/1"
LEASE_STATES = frozenset({
    "disabled", "unsupported", "unknown", "active_verified", "expired",
    "released", "epoch_diverged_stale",
})
_SAFETY_ERROR_CODES = frozenset({
    "approval_binding_drifted", "approval_expired",
    "executor_readonly_not_declared", "pool_disabled_by_gate"})
_ROUTING_KEYS = ("default_route", "allow_auto_failover", "max_concurrent_projects")
_SUMMARY_KEYS = ("project_id", "execution_mode", "revision_status", "bridge_running",
                 "worktree_isolated", "queued_turns", "executors_configured", "executor_count")
_COUNT_KEYS = ("executor_count", "ready_count")

def _modes(entry: dict) -> list[str]:
    modes = entry.get("modes")
    if not isinstance(modes, (list, tuple)) or not modes:
        return ["ask", "work"]
    return [str(mode) for mode in modes]

def _command_basename(entry: dict) -> str:
    argv = entry.get("argv_template")
    head = argv[0] if isinstance(argv, list) and argv and isinstance(argv[0], str) else ""
    return os.path.basename(head.replace("\\", "/")) if head else ""

def _safe_profile_field(fn, entry: dict) -> str:
    try:
        return fn(entry)
    except DispatchProfileError:
        return "invalid"


def _executor_row(entry: dict, config: dict) -> dict:
    pool = str(entry.get("pool") or "").strip()
    return {"pool": pool, "modes": _modes(entry), "command_basename": _command_basename(entry),
            "resolved_model": entry.get("resolved_model") or entry.get("model_id"),
            "declared_readonly": entry.get("declared_readonly"),
            "tool_access": _safe_profile_field(validate_readonly_tool_access, entry),
            "sensitive_read_isolation": _safe_profile_field(resolve_sensitive_read_isolation, entry),
            "work_approval_mode": _safe_profile_field(infer_work_approval_mode, entry),
            "pool_gate_allowed": bool(evaluate_pool_gate(pool, config).get("allowed")),
            "command_ready": bool(executor_command_ready(entry, True))}

def _pool_blocked_row(entry: dict, pool: str, config: dict, probed: dict, model_meta: dict | None = None, exhausted_models: set | None = None) -> bool:
    inc_p = {s.strip() for s in (config.get("include_pools") or ()) if isinstance(s, str) and s.strip()}
    exc_p = {s.strip() for s in (config.get("exclude_pools") or ()) if isinstance(s, str) and s.strip()}
    if (inc_p and pool not in inc_p) or pool in exc_p:
        return True
    if normalize_pool_usage_weights(config.get("pool_usage_weights") or None).get(pool, 1.0) <= 0.0:
        return True
    raw_id = entry.get("model_id")
    named = isinstance(raw_id, str) and bool(raw_id.strip())
    slotted = any(isinstance(part, str) and "{model}" in part
                  for part in (entry.get("argv_template") or ()))
    if not (named or slotted):
        return False
    return resolve_pool_model(pool, entry, config, probed=probed, model_meta=model_meta, exhausted_models=exhausted_models) is None

def inspect_project_executors(project_root, effective_config, *, fallback_executor_paths=()) -> dict:
    """只读巡检：配置行、就绪数、可用/被闸门挡住的池；不启动任何执行器。"""
    config = effective_config if isinstance(effective_config, dict) else {}
    try:
        rows = load_turn_executors(Path(project_root), fallback_paths=fallback_executor_paths)
    except TaskTurnError:
        rows = []
    root = Path(project_root)
    probed = cached_pool_models(root)
    model_meta = load_model_metadata_index(root)
    try:
        exhausted, matrix_corrupt = load_exhausted_models(root), False
    except ProjectCapabilityMatrixCorruptError:
        exhausted, matrix_corrupt = set(), True
    executors, available, unready, blocked, ready = [], [], [], [], 0
    for entry in rows:
        row = _executor_row(entry, config)
        executors.append(row)
        if matrix_corrupt:
            blocked.append(row["pool"])
        elif row["pool_gate_allowed"] and row["command_ready"]:
            ready += 1
            if _pool_blocked_row(entry, row["pool"], config, probed, model_meta, exhausted):
                blocked.append(row["pool"])
            else:
                available.append(row["pool"])
        elif row["pool_gate_allowed"]:
            unready.append(row["pool"])
        else:
            blocked.append(row["pool"])
    available_pools = list(dict.fromkeys(available))
    unready_pools = [p for p in dict.fromkeys(unready) if p not in available_pools]
    blocked_pools = [p for p in dict.fromkeys(blocked) if p not in available_pools]
    return {"configured": bool(rows), "executor_count": len(rows), "ready_count": ready,
            "executors": executors, "available_pools": available_pools,
            "unready_pools": unready_pools, "blocked_pools": blocked_pools}

def _summary_row(row: dict) -> dict:
    result = {key: row.get(key) for key in _SUMMARY_KEYS}
    result["queued_turns"] = int(row.get("queued_turns") or 0)
    result["executor_count"] = int(row.get("executor_count") or 0)
    return {"project_id": str(result["project_id"] or ""),
            **{key: result[key] for key in _SUMMARY_KEYS if key != "project_id"}}

def _counts(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    return {str(key): int(value) for key, value in raw.items()
            if type(value) is int and value >= 0}

def redact_scheduler_routing_for_viewer(payload: dict) -> dict:
    """viewer 投影：只白名单字段，``default_preferred_pool`` 与池/模型/命令一律丢弃。"""
    body = payload if isinstance(payload, dict) else {}
    routing = body.get("scheduler_routing") if isinstance(body.get("scheduler_routing"), dict) else {}
    inspection = body.get("executor_inspection")
    inspection = inspection if isinstance(inspection, dict) else {}
    projects = body.get("projects_summary") or body.get("projects") or []
    routes = body.get("allowed_routes") or list(ALLOWED_SCHEDULER_ROUTES)
    counts = {key: inspection.get(key) for key in _COUNT_KEYS}
    return {
        "schema": VIEWER_SCHEMA,
        "project_id": str(body.get("project_id") or ""),
        "viewer_redacted": True,
        "allowed_routes": [str(route) for route in routes],
        "scheduler_routing": {key: routing.get(key) for key in _ROUTING_KEYS},
        "projects_summary": [_summary_row(row) for row in projects if isinstance(row, dict)],
        "executor_inspection": {"configured": bool(inspection.get("configured")),
                                **{key: int(value or 0) for key, value in counts.items()}},
        "pending_counts": _counts(body.get("pending_counts")),
    }


def _turn_key(row: dict) -> tuple:
    owner = row.get("session_id") or row.get("actor_id")
    return (str(owner or ""), str(row.get("prompt") or "").strip(),
            str(row.get("mode") or "ask"), bool(row.get("approval_required")))


def _unresolved_safety_codes(rows: list[dict]) -> set[str]:
    unresolved: dict[tuple, set[str]] = {}
    ordered = sorted(rows, key=lambda item: (
        float(item.get("created_at") or 0), float(item.get("updated_at") or 0)))
    for row in ordered:
        status = row.get("status")
        if status not in TERMINAL_TURN_STATES:
            continue
        key = _turn_key(row)
        if status == "completed":
            unresolved.pop(key, None)
            continue
        code = row.get("error_code")
        if code in _SAFETY_ERROR_CODES:
            unresolved.setdefault(key, set()).add(code)
    return {code for codes in unresolved.values() for code in codes}


def _readonly_alert_resolved(root, effective_config, fallback_executor_paths=()) -> bool:
    if isinstance(effective_config, dict) and effective_config:
        if effective_config.get("mode") != "observe":
            return True
    inspection = inspect_project_executors(
        root, effective_config, fallback_executor_paths=fallback_executor_paths)
    ask_rows = [row for row in inspection.get("executors") or []
                if "ask" in (row.get("modes") or [])]
    return bool(ask_rows) and all(row.get("declared_readonly") is True for row in ask_rows)


def summarize_scheduler_safety(root, effective_config=None, *, fallback_executor_paths=()) -> dict:
    """S5 全量安全摘要：仅同键 completed 或配置/执行器证明才解除告警。"""
    try:
        directory = resolve_turn_store_dir(root)
        rows = _all_turns(directory, strict_corrupt=True)
        isolation = get_active_isolation(directory)
    except (TaskTurnError, IsolationError, OSError):
        return {"awaiting_approval": [], "worktree_isolated": True, "active_isolation": None,
                "blocked_errors": ["worktree_isolation_unreadable"]}
    ordered = sorted(rows, key=lambda item: (
        float(item.get("created_at") or 0), float(item.get("updated_at") or 0)))
    awaiting = [str(row.get("turn_id")) for row in ordered
                if row.get("status") == "awaiting_approval"]
    blocked = sorted(_unresolved_safety_codes(rows))
    if "executor_readonly_not_declared" in blocked:
        if _readonly_alert_resolved(root, effective_config, fallback_executor_paths):
            blocked = [code for code in blocked if code != "executor_readonly_not_declared"]
    return {"awaiting_approval": awaiting, "worktree_isolated": isolation is not None,
            "active_isolation": isolation, "blocked_errors": blocked}

def _safe_norm_root(raw) -> str | None:
    if not isinstance(raw, (str, os.PathLike)):
        return None
    text = os.fspath(raw)
    if not isinstance(text, str) or not text or "\x00" in text:
        return None
    try:
        return os.path.normcase(os.path.abspath(str(Path(text).resolve())))
    except (ValueError, OSError):
        return None

def hub_status_projects(hub, project_root=None) -> list[dict] | None:
    if hub is None or not callable(getattr(hub, "status", None)):
        return None
    status = hub.status() if project_root is None else hub.status(project_root)
    projects = status.get("projects") if isinstance(status, dict) else None
    return projects if isinstance(projects, list) else None

def _app_hub_status(hub_status) -> dict:
    if not isinstance(hub_status, dict):
        return {"running": False, "project_mode": "unknown",
                "active_turn_id": None, "queued_turns": 0, "in_flight_attempts": 0}
    running = bool(hub_status.get("running", hub_status.get("bridge_running", False)))
    mode = hub_status.get("project_mode", hub_status.get("mode", "unknown"))
    if mode not in ("active", "paused", "observe"):
        mode = "unknown"
    queued = hub_status.get("queued_turns", 0)
    if type(queued) is not int or queued < 0:
        queued = 0
    in_flight = hub_status.get("in_flight_attempts", 0)
    if type(in_flight) is not int or in_flight < 0:
        in_flight = 0
    return {"running": running, "project_mode": mode,
            "active_turn_id": hub_status.get("active_turn_id"),
            "queued_turns": queued, "in_flight_attempts": in_flight}


def _app_effective_routing(effective_config: dict, *, viewer: bool) -> dict:
    routing = effective_config.get("scheduler_routing")
    routing = routing if isinstance(routing, dict) else {}
    body = {
        "default_route": routing.get("default_route", "direct_turn"),
        "allow_auto_failover": routing.get("allow_auto_failover", True),
        "max_concurrent_projects": routing.get("max_concurrent_projects", 2),
    }
    if not viewer:
        preferred = effective_config.get("pool_preferred_models")
        body["default_preferred_pool"] = routing.get("default_preferred_pool")
        body["pool_preferred_models"] = preferred if isinstance(preferred, dict) else {}
    return body


def _lease_now(lease_info: dict) -> float:
    raw = lease_info.get("now_ts")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    return time.time()


def _expiry_state(lease_info: dict) -> tuple[str, bool]:
    expires = lease_info.get("lease_expires_at")
    if isinstance(expires, (int, float)) and not isinstance(expires, bool):
        if _lease_now(lease_info) > float(expires):
            return "expired", True
        return "active_verified", True
    return "unknown", True


def _normalize_lease_state(lease_info) -> tuple[str, bool]:
    if lease_info is None:
        return "disabled", False
    if not isinstance(lease_info, dict):
        return "unknown", True
    if lease_info.get("enabled") is False:
        return "disabled", False
    raw = lease_info.get("state")
    if isinstance(raw, str):
        key = raw.strip().lower()
        if key in LEASE_STATES:
            return key, key != "disabled"
        if key == "active":
            return _expiry_state(lease_info)
        if key in ("epoch_diverged", "stale"):
            return "epoch_diverged_stale", True
        if key in ("not_supported",):
            return "unsupported", True
    if lease_info.get("supported") is False:
        return "unsupported", True
    if lease_info.get("released") is True:
        return "released", True
    return _expiry_state(lease_info)


def _app_lease(lease_info, *, viewer: bool) -> dict:
    state, _enabled = _normalize_lease_state(lease_info)
    if state == "disabled":
        return {"state": "disabled", "enabled": False}
    if viewer:
        body = {"state": state, "enabled": True}
        expires = lease_info.get("lease_expires_at") if isinstance(lease_info, dict) else None
        if isinstance(expires, (int, float)) and not isinstance(expires, bool):
            body["lease_expires_at"] = expires
        return body
    body = dict(lease_info) if isinstance(lease_info, dict) else {}
    body.pop("state", None)
    body["state"] = state
    body["enabled"] = True
    return body


def _app_role_binding(effective_config: dict, *, viewer: bool) -> dict:
    bindings = effective_config.get("role_model_bindings")
    value = bindings.get("SCHEDULER") if isinstance(bindings, dict) else None
    configured = value is not None and value != "" and value != {} and value != []
    if not configured:
        return {"configured": False, "runtime_consumed": False,
                "status_label": "未配置", "bound_value": None}
    return {
        "configured": True, "runtime_consumed": False,
        "status_label": "仅配置保存 · 运行时未接入",
        "bound_value": None if viewer else value,
    }


def _app_executor_status(project_root, effective_config: dict,
                         fallback_executor_paths, *, viewer: bool) -> dict:
    try:
        inspection = inspect_project_executors(
            project_root, effective_config,
            fallback_executor_paths=fallback_executor_paths)
    except Exception:
        inspection = {"configured": False, "executor_count": 0, "ready_count": 0,
                      "executors": [], "available_pools": [],
                      "unready_pools": [], "blocked_pools": []}
    if viewer:
        return {
            "configured": bool(inspection.get("configured")),
            "executor_count": int(inspection.get("executor_count") or 0),
            "ready_count": int(inspection.get("ready_count") or 0),
        }
    return inspection


def build_scheduler_app_status(project_root, effective_config, *, hub_status=None,
                               lease_info=None, fallback_executor_paths=(),
                               actor_role: str = "operator") -> dict:
    """Composite scheduler-app DTO: four facts honestly separated and viewer-redacted."""
    viewer = actor_role == "viewer"
    config = effective_config if isinstance(effective_config, dict) else {}
    return {
        "schema": SCHEDULER_APP_SCHEMA,
        "project_id": str(config.get("project_id") or Path(project_root).name),
        "viewer_redacted": viewer,
        "scheduler_hub": _app_hub_status(hub_status),
        "effective_routing": _app_effective_routing(config, viewer=viewer),
        "lease": _app_lease(lease_info, viewer=viewer),
        "scheduler_role_binding": _app_role_binding(config, viewer=viewer),
        "executor_inspection": _app_executor_status(
            project_root, config, fallback_executor_paths, viewer=viewer),
    }


def hub_matches_project_identity(hub, project_root, project_id: str) -> bool:
    if hub is None:
        return False
    matcher = getattr(hub, "matches_project_identity", None)
    if callable(matcher):
        return bool(matcher(project_root, project_id))
    projects = hub_status_projects(hub, project_root)
    wanted_root = _safe_norm_root(project_root)
    if projects is None or wanted_root is None:
        return False
    wanted_id = str(project_id or "").strip()
    for row in projects:
        if not isinstance(row, dict):
            continue
        row_root = _safe_norm_root(row.get("project_root"))
        if row_root == wanted_root and str(row.get("project_id") or "").strip() == wanted_id:
            return True
    return False
