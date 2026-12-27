"""Extracted submodule ``session_scheduler_gc_routes`` from ``dashboard_session_routes.py``."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from urllib.parse import unquote
from synodx.interfaces.dashboard.dashboard_mobile_routes import publish_cursor
from synodx.storage.fencing.journal_fencing_primitives import FencingError
from synodx.orchestration.mobile.mobile_task_turn_store import resolve_turn_store_dir
from synodx.orchestration.projects.project_capability_matrix import fallback_runtime_paths
from synodx.telemetry.gc.runtime_gc_executor import (
    apply_runtime_gc,
    compute_plan_digest,
    plan_runtime_gc,
)
from synodx.policy.lifecycle.runtime_gc_policy import normalize_runtime_gc_policy
from synodx.telemetry.gc.runtime_lifecycle_scanner import scan_runtime_lifecycle
from synodx.telemetry.watchdog.scheduler_executor_inspector import build_scheduler_app_status
from synodx.storage.fencing.scheduler_instance_lease import (
    LeaseCorruptError,
    LeaseFencingError,
    peek_lease_state,
)

from synodx.interfaces.dashboard.session_route_common import (
    SessionRouteError,
    _PLAN_TRAILER,
    _SESSION_TRAILER,
    _count_turn_states,
    _dispatch,
    _effective,
    _effective_view,
    _list_sessions,
    _read_actor,
    _read_body,
    _require_operator,
    _require_owner,
    _session_detail,
    _state,
    _target,
)
from synodx.interfaces.dashboard.session_trace_routes import (
    _has_task_trace_selector,
    _raw_query_map,
    _trace_export,
    _trace_task_query,
    _trace_timeline,
)
from synodx.interfaces.dashboard.session_plan_review_routes import (
    _plan_review_detail,
    _plan_reviews,
)
from synodx.interfaces.dashboard.session_plugins_bootstrap_routes import _bootstrap_status, _plugins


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
