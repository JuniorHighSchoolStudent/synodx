"""Layer 6：调度路由 HTTP 入口 —— 实时版本、确定性幂等派发、审批与隔离解除。

HTTP 适配、鉴权与投影；裁定、落盘、审批、隔离与 viewer 脱敏归既有 Layer 2/4/5 模块，本模块不重复实现。"""
from __future__ import annotations

import time
from collections import Counter
from pathlib import Path

from synodx.interfaces.dashboard.dashboard_fanout_intent_routes import handle_fanout_intent_get, handle_fanout_intent_post
from synodx.interfaces.dashboard.dashboard_mobile_routes import AuthDenied, _reject as _reject_body, _selector as _selector_of, is_direct_loopback_request, is_tunnel_active, resolve_actor
from synodx.policy.lifecycle.device_pairing_policy import DevicePairingError
from synodx.policy.config.layered_config_manager import _GLOBAL_ONLY_SECURITY_FIELDS, LayeredConfigError, default_project_config_path, load_effective_config
from synodx.orchestration.mobile.mobile_task_executor import load_turn_executors, select_turn_executor
from synodx.orchestration.mobile.mobile_task_executor_render import EffortError, _git_text, normalize_effort
from synodx.orchestration.projects.project_capability_matrix import fallback_runtime_paths
from synodx.orchestration.mobile.mobile_task_turn_approval import ApprovalError, build_approval_binding, compute_request_payload_digest, create_idempotent_turn, deterministic_session_id, deterministic_turn_id
from synodx.orchestration.mobile.mobile_task_turn_approval_session import transition_approval_with_session_grant, try_auto_approve_with_grant
from synodx.orchestration.mobile.mobile_task_turn_isolation import IsolationError
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError, create_task_turn, get_task_turn, iter_active_turns, resolve_turn_store_dir, update_task_turn
from synodx.orchestration.projects.onboarded_project_registry import registry_file_lock
from synodx.orchestration.scheduler.feature_lifecycle import FEATURE_ACTIONS, apply_feature_command, read_feature
from synodx.telemetry.watchdog.scheduler_executor_inspector import hub_matches_project_identity, hub_status_projects, inspect_project_executors, redact_scheduler_routing_for_viewer
from synodx.policy.routing.scheduler_routing_policy import ALLOWED_SCHEDULER_ROUTES, SchedulerRoutingError, authorize_project_dispatch, check_pool_gate_for_dispatch, normalize_requested_pool, normalize_scheduler_routing

ROUTING_SCHEMA, _VIEWER, _OWNER, _OPERATOR = "scheduler-routing/1", "viewer", "owner", "operator"
_HEX, _PENDING = frozenset("0123456789abcdef"), ("awaiting_approval", "queued", "running")
_ISOLATION_KEYS = ("isolation_id", "attempt_id", "isolation_revision", "reason", "unknown_pool_occupancy")
_AUTH_ERRORS = (AuthDenied, DevicePairingError, ApprovalError, EffortError, IsolationError, SchedulerRoutingError, TaskTurnError, ValueError, OSError)

def live_revision(project_root):
    """目标项目实时 HEAD（40 位小写 hex）；不可解析返回 None，供调用方拒派发。"""
    text = _git_text(Path(project_root), ["rev-parse", "HEAD"]).strip().lower()
    return text if len(text) == 40 and set(text) <= _HEX else None

def enforce_mode_promotion_owner(handler, project_root, config, patch) -> None:
    """设置项目 ``mode="active"`` 必须 owner（无论之前状态，避免无权刷新授权）；operator 一律 ``owner_required``。"""
    _ = (project_root, config)
    promoted = isinstance(patch, dict) and patch.get("mode") == "active"
    if not promoted:
        return
    try:
        actor = resolve_actor(handler, _OWNER)
    except (AuthDenied, DevicePairingError, ValueError, OSError):
        actor = None
    if not isinstance(actor, dict) or actor.get("role") != _OWNER:
        raise SchedulerRoutingError("owner_required", status_code=403)

def enforce_global_security_patch_owner(handler, patch) -> None:
    """全局安全白名单字段仅 owner 可写，非 owner 一律 ``owner_required``。"""
    if not isinstance(patch, dict) or not any(key in patch for key in _GLOBAL_ONLY_SECURITY_FIELDS):
        return
    try:
        actor = resolve_actor(handler, _OWNER)
    except (AuthDenied, DevicePairingError, ValueError, OSError):
        actor = None
    if not isinstance(actor, dict) or actor.get("role") != _OWNER:
        raise SchedulerRoutingError("owner_required", status_code=403)

def _guarded(handler, action):
    """统一错误出口：鉴权、校验与 IO 失败一律映射到声明的错误码与状态码。"""
    try:
        return action()
    except _AUTH_ERRORS as error:
        _reject_body(handler, getattr(error, "status_code", None) or getattr(error, "status", 400), getattr(error, "code", str(error)))

def _read_actor(handler) -> dict:
    """读角色：未启用配对的本机直连视为 owner，其余按 viewer 下限鉴权。"""
    direct = is_direct_loopback_request(handler) and not is_tunnel_active(handler)
    if direct and not handler.server.coop_state.get("enable_device_pairing"):
        return {"actor_id": "local-loopback", "role": _OWNER}
    return resolve_actor(handler, _VIEWER)

def _effective_view(project_root, config) -> dict:
    try:
        return load_effective_config(Path(project_root), **config)
    except (LayeredConfigError, OSError, ValueError):
        raise TaskTurnError("config_unavailable", status_code=500) from None

def _effective(project_root, config, key: str = "effective", *, strict: bool = False) -> dict:
    try:
        return load_effective_config(Path(project_root), **config)[key]
    except (LayeredConfigError, OSError, ValueError):
        if strict:
            raise TaskTurnError("config_unavailable", status_code=500) from None
        return {}

def _executor_fallbacks(target_root, config, primary_root=None) -> tuple:
    return fallback_runtime_paths(
        "turn-executors.json", global_config_path=config.get("global_config_path"),
        primary_root=primary_root, target_root=target_root)


def _project_row(item: dict, config: dict, selected_root, primary_root=None):
    root = Path(str(item.get("project_root") or ""))
    same = Path(root).resolve() == Path(selected_root).resolve()
    own = dict(config) if same else {"global_config_path": config.get("global_config_path"),
                                      "project_config_path": Path(item["config_path"]) if item.get("config_path") else default_project_config_path(root)}
    bridge, live, isolation = dict(item.get("bridge") or {}), live_revision(root), item.get("isolation")
    try:
        tally = dict(Counter(str(row.get("status") or "") for row in iter_active_turns(root)))
    except (TaskTurnError, OSError):
        tally = {}
    fallbacks = _executor_fallbacks(root, own, primary_root)
    inspection = inspect_project_executors(
        root, _effective(root, own, strict=same), fallback_executor_paths=fallbacks)
    row = {"project_id": str(item.get("project_id") or ""), "execution_mode": str(item.get("execution_mode") or "observe"),
           "live_revision": live, "revision_status": "ok" if live else "unknown", "active_turn_id": bridge.get("active_turn_id"),
           "bridge_running": bool(bridge.get("running")), "worktree_isolated": bool(item.get("worktree_isolated")),
           "executors_configured": bool(bridge.get("executors_configured") or inspection.get("configured")),
           "queued_turns": int(tally.get("queued", 0)), "executor_count": int(inspection.get("executor_count") or 0),
           "active_isolation": {key: isolation.get(key) for key in _ISOLATION_KEYS} if isinstance(isolation, dict) else None}
    return row, tally

def _routing_payload(handler, selector, viewer: bool = False, *, actor_id=None) -> dict:
    root, entry, config, _opts = handler._resolve_target(selector)
    hub = handler.server.coop_state.get("scheduler_hub")
    if hub is None:
        raise SchedulerRoutingError("scheduler_hub_unavailable", status_code=503)
    project_id = str(entry.get("project_id") or Path(root).name)
    if not hub_matches_project_identity(hub, root, project_id):
        raise SchedulerRoutingError("project_hub_identity_mismatch", status_code=409)
    primary_root = handler.server.coop_state.get("root")
    pairs = [_project_row(item, config, root, primary_root)
             for item in hub_status_projects(hub) or []]
    rows, tallies = [row for row, _tally in pairs], [tally for _row, tally in pairs]
    cfg_view = _effective_view(root, config)
    effective = cfg_view["effective"]
    pending = {key: sum(int(tally.get(key, 0)) for tally in tallies) for key in _PENDING}
    pending["isolated"] = sum(1 for row in rows if row["worktree_isolated"])
    fallbacks = _executor_fallbacks(root, config, primary_root)
    inspection = inspect_project_executors(root, effective, fallback_executor_paths=fallbacks)
    payload = {"schema": ROUTING_SCHEMA, "project_id": project_id, "project_sha256": cfg_view.get("project_sha256"),
               "scheduler_routing": normalize_scheduler_routing(effective.get("scheduler_routing")),
               "provenance": {"scheduler_routing_source": "layered_config", "max_concurrent_projects": {"effective_scope": "hub_primary"}},
               "allowed_routes": list(ALLOWED_SCHEDULER_ROUTES), "projects": rows,
               "pending_counts": pending, "executor_inspection": inspection}
    if not viewer:
        clean_actor = actor_id.strip() if isinstance(actor_id, str) and actor_id.strip() else None
        payload["actor_id"], payload["actor_verifiable"] = clean_actor, clean_actor is not None
    return redact_scheduler_routing_for_viewer(payload) if viewer else payload

def _required_text(body: dict, key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise SchedulerRoutingError(key + "_required", status_code=400)
    return value.strip()

def _check_expected_actor(body: dict, actor: dict) -> None:
    if "expected_actor_id" in body and body.get("expected_actor_id") is not None:
        exp = _required_text(body, "expected_actor_id")
        if exp != str(actor.get("actor_id") or "").strip():
            raise SchedulerRoutingError("actor_conflict", status_code=409)

def _dispatch_plan(handler, actor, body) -> dict:
    """解析目标、实时版本、池三态与执行授权；任一不合规立即 fail-closed。"""
    _check_expected_actor(body, actor)
    selector = _selector_of(handler, body)
    root, entry, config, _opts = handler._resolve_target(selector)
    effort = normalize_effort(body.get("effort")) if "effort" in body else ""
    effective = _effective(root, config, strict=True)
    source = (_effective(root, config, "provenance", strict=True) or {}).get("mode")
    routing, prompt = normalize_scheduler_routing(effective.get("scheduler_routing")), body.get("prompt")
    route, mode = body.get("route") or routing["default_route"], body.get("mode")
    mode = mode if mode in ("ask", "work") else "ask"
    if not isinstance(prompt, str) or not prompt.strip():
        raise SchedulerRoutingError("prompt_required")
    key, expected = _required_text(body, "idempotency_key"), _required_text(body, "expected_revision")
    live = live_revision(root)
    if live is None:
        raise SchedulerRoutingError("revision_unknown", status_code=409)
    pool, pinned = normalize_requested_pool(
        requested_pool=body.get("requested_pool"), preferred_pool=body.get("preferred_pool"), default_preferred_pool=routing["default_preferred_pool"])
    if pinned and not check_pool_gate_for_dispatch(pool, effective).get("allowed"):
        raise SchedulerRoutingError("pool_disabled_by_gate", status_code=409)
    raw_pool = body.get("requested_pool") if body.get("requested_pool") is not None else body.get("preferred_pool")
    requested_pool_input = pool if pinned else ("auto" if raw_pool == "auto" else "__follow_default__")
    fallbacks = _executor_fallbacks(root, config, (getattr(getattr(handler, "server", None), "coop_state", None) or {}).get("root"))
    ready = inspect_project_executors(
        root, effective, fallback_executor_paths=fallbacks)["ready_count"]
    authz = authorize_project_dispatch(
        actor_role=actor.get("role"), route=route, turn_mode=mode,
        project_mode=str(effective.get("mode") or "observe"), executor_ready_summary={"ready_count": ready} if ready else None)
    project_id = str(entry.get("project_id") or Path(root).name)
    session_id = deterministic_session_id(actor.get("actor_id"), project_id, body.get("session_id"))
    turn_id = deterministic_turn_id(project_id, actor.get("actor_id"), key)
    digest = compute_request_payload_digest(
        project_id=project_id, actor_id=actor.get("actor_id"), session_id=session_id, route=route,
        mode=mode, prompt=prompt, requested_pool=("pinned:" + pool) if pinned else requested_pool_input, expected_revision=expected)
    return {"root": root, "effective": effective, "project_id": project_id, "route": route, "mode": mode,
            "prompt": prompt, "key": key, "expected": expected, "live": live, "pool": pool, "pinned": pinned,
            "requested_pool_input": requested_pool_input, "authz": authz, "session_id": session_id,
            "turn_id": turn_id, "digest": digest, "selector": selector, "effort": effort,
            "fallbacks": fallbacks}

def _approval_binding(plan: dict) -> dict:
    """审批路由锁定已批准池/模型并冻结一次渲染 prompt 摘要；普通路由返回空绑定。"""
    if plan["route"] != "approval_gated":
        return {}
    executors = load_turn_executors(plan["root"], fallback_paths=plan.get("fallbacks") or ())
    chosen = select_turn_executor(plan["root"], mode=plan["mode"], preferred_pool=plan["pool"],
        effective_config=plan["effective"], executors=executors,
        require_readonly=plan["authz"]["require_readonly"], require_bound_model=True)
    return build_approval_binding(
        plan["root"], turn_id=plan["turn_id"], project_id=plan["project_id"], session_id=plan["session_id"],
        revision=plan["expected"], mode=plan["mode"], prompt=plan["prompt"], chosen_executor=chosen,
        required_permission=plan["authz"]["required_permission"], created_at=time.time(), frozen_effort=plan["effort"])

def _create_turn(plan: dict, actor: dict, hub, handler) -> dict:
    root, entry, _config, _opts = handler._resolve_target(plan["selector"])
    resolved_pid = str(entry.get("project_id") or Path(root).name)
    if root != plan["root"] or resolved_pid != plan["project_id"] or not hub_matches_project_identity(hub, plan["root"], plan["project_id"]):
        raise SchedulerRoutingError("project_not_registered_in_hub", status_code=409)
    binding = _approval_binding(plan)
    grant = {"approved": False}
    if binding:
        grant = try_auto_approve_with_grant(
            resolve_turn_store_dir(plan["root"]), turn_id=plan["turn_id"], project_id=plan["project_id"],
            session_id=plan["session_id"], mode=plan["mode"], required_permission=plan["authz"]["required_permission"],
            live_revision=plan["live"], binding=binding)
    status = "awaiting_approval" if binding and not grant.get("approved") else "queued"
    extra = {"project_id": plan["project_id"], "session_id": plan["session_id"], "idempotency_key": plan["key"],
             "request_payload_digest": plan["digest"], "created_actor_id": actor.get("actor_id"), "approval_required": bool(binding), "required_permission": plan["authz"]["required_permission"], "pool_pinned": bool(plan["pinned"]), "preferred_pool": plan["pool"], "requested_pool": plan["requested_pool_input"], **binding, **(grant.get("extra_fields") or {})}
    return create_task_turn(plan["root"], prompt=plan["prompt"], mode=plan["mode"], actor_id=actor.get("actor_id"),
        preferred_pool=plan["pool"], revision=plan["expected"], turn_id=plan["turn_id"], frozen_effort=plan["effort"] or None,
        frozen_pool=binding.get("approved_pool"), frozen_model_id=binding.get("approved_model"), initial_status=status, extra_fields=extra)

def _dispatch_turn(handler) -> dict:
    actor = resolve_actor(handler, _OPERATOR)
    hub = handler.server.coop_state.get("scheduler_hub")
    if hub is None:
        raise SchedulerRoutingError("scheduler_hub_unavailable", status_code=503)
    plan = _dispatch_plan(handler, actor, handler._body())
    with registry_file_lock(handler.server.coop_state.get("registry_path")):
        turn, dedup = create_idempotent_turn(
            resolve_turn_store_dir(plan["root"]), turn_id=plan["turn_id"], payload_digest=plan["digest"],
            expected_revision=plan["expected"], live_revision=plan["live"], read_turn=lambda turn_id, strict_corrupt=False: get_task_turn(
                plan["root"], turn_id, strict_corrupt=strict_corrupt),
            write_turn=lambda: _create_turn(plan, actor, hub, handler))
    if not dedup and turn.get("status") == "queued":
        hub.wake_project(plan["root"])
    return {"ok": True, "turn": turn, "deduplicated": bool(dedup), "route": plan["route"],
            "live_revision": plan["live"]}

def _approve_turn(handler) -> dict:
    actor, body = resolve_actor(handler, _OWNER), handler._body()
    hub = handler.server.coop_state.get("scheduler_hub")
    if hub is None:
        raise SchedulerRoutingError("scheduler_hub_unavailable", status_code=503)
    digest = body.get("approval_digest")
    if "approval_digest" in body and not isinstance(digest, str):
        raise SchedulerRoutingError("approval_digest_invalid", status_code=400)
    with registry_file_lock(handler.server.coop_state.get("registry_path")):
        root, entry, _config, _opts = handler._resolve_target(_selector_of(handler, body))
        project_id = str(entry.get("project_id") or Path(root).name)
        if not hub_matches_project_identity(hub, root, project_id):
            raise SchedulerRoutingError("project_hub_identity_mismatch", status_code=409)
        result = transition_approval_with_session_grant(
            resolve_turn_store_dir(root), turn_id=_required_text(body, "turn_id"), action=body.get("action"),
            actor_id=actor.get("actor_id"), actor_role=actor.get("role"), live_revision=live_revision(root),
            approval_digest=digest, grant_ttl_sec=body.get("grant_ttl_sec", 1800),
            grant_max_uses=body.get("grant_max_uses", 20), project_root=root,
            read_turn=lambda turn_id, strict_corrupt=False: get_task_turn(root, turn_id, strict_corrupt=strict_corrupt),
            update_turn=lambda turn_id, patch: update_task_turn(root, turn_id, patch))
    if result.get("status") == "queued":
        hub.wake_project(root)
    return {"ok": True, "turn": result}

def _clear_isolation(handler) -> dict:
    actor, body = resolve_actor(handler, _OWNER), handler._body()
    hub = handler.server.coop_state.get("scheduler_hub")
    if hub is None:
        raise SchedulerRoutingError("scheduler_hub_unavailable", status_code=503)
    revision = body.get("expected_revision")
    if type(revision) is not int:
        raise IsolationError("expected_revision_required")
    fields = {"project_id": _required_text(body, "project_id"), "isolation_id": _required_text(body, "isolation_id"),
              "attempt_id": _required_text(body, "attempt_id"), "expected_revision": revision,
              "idempotency_key": _required_text(body, "idempotency_key"), "reason": _required_text(body, "reason"), "actor_id": actor.get("actor_id")}
    with registry_file_lock(handler.server.coop_state.get("registry_path")):
        root, entry, _config, _opts = handler._resolve_target(_selector_of(handler, body))
        project_id = str(entry.get("project_id") or Path(root).name)
        if not hub_matches_project_identity(hub, root, project_id):
            raise SchedulerRoutingError("project_hub_identity_mismatch", status_code=409)
        cleared = hub.clear_isolation(root, **fields)
    return {"ok": True, **cleared}

_FEATURE_COMMAND_FIELDS = frozenset({"project_id", "task_id", "command_id", "expected_revision", "action", "payload", "expected_actor_id"})

def _hub_target(handler, selector):
    """统一解析项目目标与 hub 身份校验，所有项目解析错误共用同一出口。"""
    root, entry, _config, _opts = handler._resolve_target(selector)
    hub = handler.server.coop_state.get("scheduler_hub")
    if hub is None:
        raise SchedulerRoutingError("scheduler_hub_unavailable", status_code=503)
    project_id = str(entry.get("project_id") or Path(root).name)
    if not hub_matches_project_identity(hub, root, project_id):
        raise SchedulerRoutingError("project_hub_identity_mismatch", status_code=409)
    return root, hub

def _feature_command(handler) -> dict:
    actor, body = resolve_actor(handler, _OWNER), handler._body()
    if set(body) - _FEATURE_COMMAND_FIELDS:
        raise SchedulerRoutingError("feature_invalid_fields", status_code=400)
    _required_text(body, "expected_actor_id")
    _check_expected_actor(body, actor)
    root, _hub = _hub_target(handler, _selector_of(handler, body))
    task_id = _required_text(body, "task_id")
    command_id = _required_text(body, "command_id")
    expected = body.get("expected_revision")
    if isinstance(expected, bool) or type(expected) is not int or expected < 0:
        raise SchedulerRoutingError("feature_invalid_expected_revision", status_code=400)
    action = body.get("action")
    if action not in FEATURE_ACTIONS:
        raise SchedulerRoutingError("feature_invalid_action", status_code=400)
    payload = body.get("payload", {})
    if not isinstance(payload, dict):
        raise SchedulerRoutingError("feature_invalid_payload", status_code=400)
    return apply_feature_command(
        root, task_id=task_id, command_id=command_id, expected_revision=expected,
        action=action, payload=payload)

def _feature_read(handler, query, selector) -> dict:
    resolve_actor(handler, _OWNER)
    root, _hub = _hub_target(handler, selector)
    raw_task = query.get("task_id") or []
    task_id = raw_task[0].strip() if len(raw_task) == 1 and isinstance(raw_task[0], str) else ""
    if not task_id:
        raise SchedulerRoutingError("feature_invalid_task_id", status_code=400)
    raw_after = query.get("after") or ["0"]
    if len(raw_after) != 1:
        raise SchedulerRoutingError("feature_invalid_cursor", status_code=400)
    try:
        after = int(raw_after[0])
    except (TypeError, ValueError):
        raise SchedulerRoutingError("feature_invalid_cursor", status_code=400) from None
    if after < 0:
        raise SchedulerRoutingError("feature_invalid_cursor", status_code=400)
    return read_feature(root, task_id=task_id, after=after)

_POST_ROUTES = {"/api/v1/scheduler/dispatch": _dispatch_turn, "/api/v1/scheduler/approve": _approve_turn, "/api/v1/scheduler/isolation/clear": _clear_isolation, "/api/v1/scheduler/feature-command": _feature_command}
def handle_scheduler_get(handler, path, query, selector) -> bool:
    if path == "/api/v1/scheduler/feature":
        payload = _guarded(handler, lambda: _feature_read(handler, query, selector))
        if payload is not None:
            handler._send(200, payload)
        return True
    if path != "/api/v1/scheduler/routing":
        return handle_fanout_intent_get(handler, path, query, selector)
    actor = _guarded(handler, lambda: _read_actor(handler))
    if actor is None:
        return True
    payload = _guarded(handler, lambda: _routing_payload(handler, selector, actor.get("role") == _VIEWER, actor_id=actor.get("actor_id")))
    if payload is not None:
        handler._send(200, payload)
    return True

def handle_scheduler_post(handler, path) -> bool:
    route = _POST_ROUTES.get(path)
    if route is None:
        return handle_fanout_intent_post(handler, path)
    _guarded(handler, lambda: handler._send(200, route(handler)))
    return True
