"""Layer 2: 调度路由策略 —— 纯配置 schema、源池三态与 observe 授权裁定。

只依赖标准库与同层 ``pool_gate_policy``，不导入任何 Layer ≥3 模块（原子写、存储、执行器
均在外层）；非法输入一律 fail-closed 抛 ``SchedulerRoutingError``。
"""

from __future__ import annotations

from collections.abc import Mapping

from synodx.policy.routing.pool_gate_policy import evaluate_pool_gate

DEFAULT_SCHEDULER_ROUTING = {
    "default_route": "direct_turn",
    "default_preferred_pool": None,
    "allow_auto_failover": True,
    "max_concurrent_projects": 2,
}
ALLOWED_SCHEDULER_ROUTES = ("direct_turn", "approval_gated")
FOLLOW_DEFAULT_POOL = "__follow_default__"
_ROUTING_KEYS = frozenset(DEFAULT_SCHEDULER_ROUTING)


class SchedulerRoutingError(ValueError):
    def __init__(self, code: str, message: str = "", *, status_code: int = 400):
        self.code = code
        self.status_code = status_code
        super().__init__(message or code)


def normalize_scheduler_routing(raw) -> dict:
    """补全默认值并校验 4 键；未知子字段与越界值一律拒绝。"""
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise SchedulerRoutingError("scheduler_routing_invalid")
    if set(raw) - _ROUTING_KEYS:
        raise SchedulerRoutingError("scheduler_routing_unknown_field")
    merged = dict(DEFAULT_SCHEDULER_ROUTING)
    merged.update(raw)
    route = merged["default_route"]
    if route not in ALLOWED_SCHEDULER_ROUTES:
        raise SchedulerRoutingError("scheduler_route_invalid")
    pool = merged["default_preferred_pool"]
    if pool is not None:
        if (not isinstance(pool, str) or not pool.strip() or pool.strip() != pool
                or pool in ("unknown", FOLLOW_DEFAULT_POOL)):
            raise SchedulerRoutingError("default_preferred_pool_invalid")
    if type(merged["allow_auto_failover"]) is not bool:
        raise SchedulerRoutingError("allow_auto_failover_invalid")
    count = merged["max_concurrent_projects"]
    if type(count) is not int or not 1 <= count <= 8:
        raise SchedulerRoutingError("max_concurrent_projects_invalid")
    return {"default_route": route, "default_preferred_pool": pool,
            "allow_auto_failover": merged["allow_auto_failover"],
            "max_concurrent_projects": count}


def normalize_requested_pool(requested_pool=None, preferred_pool=None, *,
                             default_preferred_pool=None) -> tuple[str | None, bool]:
    """三态归一：省略/``__follow_default__`` 继承默认池、``auto`` 放开、显式池锁定。"""
    value = requested_pool if requested_pool is not None else preferred_pool
    if value is None or value == FOLLOW_DEFAULT_POOL:
        return default_preferred_pool, False
    if not isinstance(value, str):
        raise SchedulerRoutingError("invalid_pool_id")
    text = value.strip()
    if text == "auto" and text == value:
        return None, False
    if not text or text != value or text == "unknown":
        raise SchedulerRoutingError("invalid_pool_id")
    return text, True


def check_pool_gate_for_dispatch(pool_id, effective_config) -> dict:
    """非法池名前置拦截（即使门禁关闭）；其余 4 类委托 ``evaluate_pool_gate``。"""
    pid = pool_id.strip() if isinstance(pool_id, str) else ""
    if not pid or pid == "unknown":
        raise SchedulerRoutingError("invalid_pool_id")
    policy = effective_config if isinstance(effective_config, Mapping) else None
    return evaluate_pool_gate(pid, policy)


def authorize_project_dispatch(*, actor_role, project_mode, route, turn_mode,
                              executor_ready_summary=None) -> dict:
    """viewer 拒绝；observe 禁 work 且 ask 只读；direct_turn 需执行器就绪摘要。"""
    if actor_role == "viewer":
        raise SchedulerRoutingError("viewer_forbidden", status_code=403)
    if route not in ALLOWED_SCHEDULER_ROUTES:
        raise SchedulerRoutingError("scheduler_route_invalid")
    require_readonly = False
    if project_mode == "observe":
        if turn_mode == "work":
            raise SchedulerRoutingError("project_observe_only", status_code=403)
        require_readonly = turn_mode == "ask"
    if route == "direct_turn" and executor_ready_summary is None:
        raise SchedulerRoutingError("executor_not_ready", status_code=503)
    return {"require_readonly": bool(require_readonly),
            "required_permission": "readonly" if require_readonly else "worktree_write",
            "approval_required": route == "approval_gated"}
