"""Read-only simple-mode projection; pure and never mutating the snapshot."""
from __future__ import annotations

from collections.abc import Mapping

SIMPLE_MODE_SCHEMA = "dashboard-simple-mode-view/1"
UI_MODES = ("simple", "expert")
NON_HIDEABLE_ALERT_TYPES = ("permission_request", "execution_failure", "pool_blocked",
                            "executor_failover")
HIDDEN_GOVERNANCE_PANELS = ("raw_digest_badge", "doc_audit_button", "kpi_watchdog",
                            "kpi_cross_lane", "archify_viewer", "config_center_matrix")
_DONE = ("done", "completed", "merged", "accepted", "pass")
_RUNNING = ("running", "in_progress", "active")
_FAILED = ("fail", "error", "block")
_WAITING = ("permission_request", "execution_failure", "pool_blocked")
_MAX_RESULTS, _MAX_ACTIVE = 10, 12
_SCHEDULER_SAFETY = {
    "awaiting_approval": ("permission_request", "scheduler_awaiting_approval",
                          "有调度任务等待审批", "批准前 approval_gated 回合不会执行"),
    "worktree_isolated": ("execution_failure", "scheduler_worktree_isolated",
                          "工作树处于隔离状态", "需 owner 精确解除隔离后才能继续派发"),
    "approval_binding_drifted": ("execution_failure", "scheduler_approval_binding_drifted",
                                 "审批绑定已漂移", "批准后指纹变化，已拒绝执行；请重新发起审批"),
    "executor_readonly_not_declared": ("pool_blocked", "scheduler_executor_readonly_not_declared",
                                       "执行器未声明只读", "observe 项目需声明 declared_readonly: true"),
    "pool_disabled_by_gate": ("pool_blocked", "scheduler_pool_disabled_by_gate",
                              "源池被门禁阻断", "请换池或由 owner 启用该源池"),
}


def normalize_ui_mode(value: object) -> str:
    """Return the canonical UI mode; anything outside the contract is rejected."""
    text = value.strip() if isinstance(value, str) else ""
    if text not in UI_MODES:
        raise ValueError("ui_mode_invalid")
    return text


def format_observed_model_label(item: Mapping) -> str:
    """Show the actually observed model; fall back to the configured id (G4)."""
    row = item if isinstance(item, Mapping) else {}
    observed = row.get("observed_model_id")
    if isinstance(observed, str) and observed.strip() and observed.strip() != "unknown":
        return observed.strip()
    for key in ("configured_model_id", "model_id", "model"):
        configured = row.get(key)
        if isinstance(configured, str) and configured.strip():
            return f"observed_model: unknown (configured: {configured.strip()})"
    return "observed_model: unknown"


def _rows(value: object) -> list:
    return [dict(item) for item in (value if isinstance(value, (list, tuple)) else ())
            if isinstance(item, Mapping)]


def _mapping(value: object) -> dict:
    return dict(value) if isinstance(value, Mapping) else {}


def _num(value: object) -> int:
    try:
        return 0 if isinstance(value, bool) else int(value)
    except (TypeError, ValueError):
        return 0


def _pick(item: Mapping, keys: tuple, default: str) -> str:
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return default


def _suffix(item: Mapping, index: int) -> str:
    for key in ("id", "alert_id", "backend_pool_id", "run_id", "profile_id"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return str(index)


def _alert(alert_type, suffix, item, severity, title, detail) -> dict:
    return {"alert_id": f"{alert_type}:{suffix}", "alert_type": alert_type,
            "severity": severity, "title": title, "detail": detail,
            "hideable": False, "observed_model_label": format_observed_model_label(item)}


def _scheduler_safety_alerts(snapshot: Mapping) -> list:
    """S5 调度安全摘要投影；解决即消失，全部 hideable=False。"""
    safety = _mapping(snapshot.get("scheduler_safety"))
    codes = {str(code) for code in safety.get("blocked_errors") or ()}
    keys = [key for key, shown in (
        ("awaiting_approval", bool(safety.get("awaiting_approval") or ())),
        ("worktree_isolated", safety.get("worktree_isolated") is True)) if shown]
    keys += [key for key in _SCHEDULER_SAFETY if key in codes and key not in keys]
    return [{**_alert(spec[0], "", {}, "high", spec[2], spec[3]), "alert_id": spec[1]}
            for spec in (_SCHEDULER_SAFETY[key] for key in keys)]


def _permission_alerts(snapshot: Mapping, explicit: object) -> list:
    alerts = []
    for index, item in enumerate(_rows(explicit)):
        alerts.append(_alert("permission_request", _suffix(item, index), item, "high",
                             _pick(item, ("title", "summary"), "有操作等待你确认"),
                             _pick(item, ("detail", "description", "reason"), "确认前不会执行")))
    sync = _mapping(snapshot.get("mobile_sync"))
    rows = _rows(sync.get("open_help_requests"))
    for index, item in enumerate(rows):
        alerts.append(_alert("permission_request", _suffix(item, index), item, "high",
                             _pick(item, ("title", "summary"), "手机端有待答复的求助"),
                             _pick(item, ("detail", "description"), "请在手机同步页答复后继续")))
    if not rows and _num(sync.get("open_help_count")) > 0:
        alerts.append(_alert("permission_request", "open-help-summary", {}, "high",
                             f"手机端还有 {_num(sync.get('open_help_count'))} 条待答复求助",
                             "这些求助需要你回复，简单模式下也不会隐藏"))
    return alerts


def _failure_alert(item: Mapping, index: int) -> dict:
    return _alert("execution_failure", _suffix(item, index), item, "high",
                  _pick(item, ("title", "summary", "status"), "开发任务执行失败"),
                  _pick(item, ("detail", "description", "reason", "stall_reason"),
                        "失败后需要你决定下一步"))


def _blocking_alerts(snapshot: Mapping) -> list:
    alerts = []
    for index, item in enumerate(_rows(snapshot.get("open_blockers"))):
        alerts.append(_alert("execution_failure", _suffix(item, index), item, "high",
                             _pick(item, ("title", "summary", "id"), "进度被阻断"),
                             _pick(item, ("detail", "description", "reason"), "阻断项需人处理")))
    for index, node in enumerate(_nodes(snapshot)):
        status = str(node.get("status", "")).strip().lower()
        if status.startswith(_FAILED):
            alerts.append(_alert("execution_failure", _suffix(node, index), node, "high",
                                 _pick(node, ("title", "label"), "阶段失败"),
                                 f"阶段状态：{status}，需要人工确认"))
    return alerts


def _failure_alerts(snapshot: Mapping, explicit: object) -> list:
    alerts = [_failure_alert(item, index) for index, item in enumerate(_rows(explicit))]
    telemetry = _mapping(snapshot.get("dev_execution_telemetry"))
    rows = _rows(telemetry.get("recent_failures"))
    alerts.extend(_failure_alert(item, index) for index, item in enumerate(rows))
    if not rows and _num(telemetry.get("failed_count")) > 0:
        alerts.append(_alert("execution_failure", "failed-count-summary", {}, "high",
                             f"有 {_num(telemetry.get('failed_count'))} 次开发执行失败",
                             "失败需要你决定重试还是换个方式"))
    return alerts + _blocking_alerts(snapshot)


def _is_configured_pool_disable(pool: Mapping) -> bool:
    status = str(pool.get("gate_status") or "").strip()
    reason = str(pool.get("reason") or "").strip()
    if (pool.get("quota_exhausted") is True or status == "matrix_corrupt"
            or reason in ("unknown_backend_pool", "project_capability_matrix_corrupt")):
        return False
    if pool.get("configured_enabled") is False:
        return True
    if pool.get("configured_enabled") is True:
        return False
    return reason in ("disabled_by_pool_gate", "disabled_by_default_pool_policy") or status in (
        "blocked_by_pool_gate", "gate_bypassed_disabled_pool")


def _pool_alerts(snapshot: Mapping) -> list:
    alerts = []
    for index, pool in enumerate(_rows(snapshot.get("pools"))):
        status = pool.get("gate_status")
        blocked = (pool.get("allowed") is False or pool.get("quota_exhausted") is True
                   or (isinstance(status, str) and status.strip() != "open"))
        if not blocked or _is_configured_pool_disable(pool):
            continue
        pool_id = _suffix(pool, index)
        ex = [str(m).strip() for m in (pool.get("exhausted_models") or ()) if isinstance(m, str) and m.strip()]
        detail = ("原因：quota_exhausted" + (f" ({', '.join(ex)})" if ex else "")) if pool.get("quota_exhausted") is True else ("原因：" + _pick(pool, ("reason", "gate_status"), "源池不可用"))
        item = {**pool, "configured_model_id": pool.get("configured_model_id") or ex[0]} if pool.get("quota_exhausted") is True and len(ex) == 1 and not pool.get("observed_model_id") else pool
        alerts.append(_alert("pool_blocked", pool_id, item, "medium",
                             f"模型源池 {pool_id} 暂不可用", detail))
    return alerts


def _failover_alert(item: Mapping, index: int) -> dict:
    label = format_observed_model_label(item)
    previous = _pick(item, ("failover_from", "switched_from"), "原执行席位")
    return _alert("executor_failover", _suffix(item, index), item, "medium",
                  "执行席位已自动切换", f"由 {previous} 切换而来；当前 {label}")


def _failover_alerts(snapshot: Mapping, explicit: object) -> list:
    alerts = [_failover_alert(item, index) for index, item in enumerate(_rows(explicit))]
    telemetry = _mapping(snapshot.get("dev_execution_telemetry"))
    rows = _rows(telemetry.get("failover_reports"))
    alerts.extend(_failover_alert(item, index) for index, item in enumerate(rows))
    switched = [item for item in _rows(telemetry.get("active_processes"))
                if item.get("failover_from") or item.get("switched_from")
                or item.get("auto_switched") is True]
    return alerts + [_failover_alert(item, index) for index, item in enumerate(switched)]


def _nodes(snapshot: Mapping) -> list:
    return _rows(_mapping(snapshot.get("swimlane_topology")).get("nodes"))


def _active_row(item: Mapping, index: int) -> dict:
    seconds = item.get("elapsed_sec")
    elapsed = f"已运行 {int(seconds)} 秒" if isinstance(
        seconds, (int, float)) and not isinstance(seconds, bool) else "正在执行"
    return {"id": _suffix(item, index), "status": "进行中", "detail": elapsed,
            "title": _pick(item, ("title", "label", "run_id"), "开发任务"),
            "observed_model_label": format_observed_model_label(item)}


def _active_items(snapshot: Mapping) -> list:
    telemetry = _mapping(snapshot.get("dev_execution_telemetry"))
    rows = _rows(telemetry.get("active_processes"))
    if not rows:
        rows = [node for node in _nodes(snapshot)
                if str(node.get("status", "")).strip().lower() in _RUNNING]
    return [_active_row(item, index) for index, item in enumerate(rows)][:_MAX_ACTIVE]


def _result_row(item: Mapping, index: int, source: str) -> dict:
    return {"id": _suffix(item, index), "status": "已完成", "source": source,
            "raw_status": str(item.get("status", "")).strip().lower(),
            "title": _pick(item, ("title", "label", "id"), "已完成任务"),
            "observed_model_label": format_observed_model_label(item)}


def _result_items(snapshot: Mapping) -> list:
    roadmap = [_result_row(item, index, "roadmap")
               for index, item in enumerate(_rows(snapshot.get("roadmap_projection")))
               if str(item.get("status", "")).strip().lower() in _DONE]
    stages = [_result_row(node, index, "stage")
              for index, node in enumerate(_nodes(snapshot))
              if str(node.get("status", "")).strip().lower() in _DONE]
    return (roadmap + stages)[:_MAX_RESULTS]


def _needs_me(alerts: list) -> list:
    return [{"id": alert["alert_id"], "alert_type": alert["alert_type"],
             "title": alert["title"], "detail": alert["detail"],
             "severity": alert["severity"], "observed_model_label": alert["observed_model_label"]}
            for alert in alerts if alert["alert_type"] in _WAITING]


def _unique_alerts(alerts: list) -> list:
    used: set[str] = set()
    unique = []
    for alert in alerts:
        base, candidate, n = alert["alert_id"], alert["alert_id"], 2
        while candidate in used:
            candidate, n = f"{base}#{n}", n + 1
        used.add(candidate)
        unique.append(alert if candidate == base else {**alert, "alert_id": candidate})
    return unique


def _resolve_mode(snapshot: Mapping, ui_mode: object) -> str:
    if ui_mode is not None:
        return normalize_ui_mode(ui_mode)
    effective = _mapping(_mapping(snapshot.get("config_view")).get("effective"))
    return normalize_ui_mode(effective.get("ui_mode", "expert"))


def build_simple_mode_projection(snapshot: Mapping, *, ui_mode: str | None = None,
                                 permission_requests: object = (),
                                 execution_failures: object = (),
                                 failover_events: object = ()) -> dict:
    """Build the simple-mode view without mutating ``snapshot``."""
    snap = _mapping(snapshot)
    mode = _resolve_mode(snap, ui_mode)
    alerts = _unique_alerts(_permission_alerts(snap, permission_requests)
                            + _scheduler_safety_alerts(snap) + _failure_alerts(snap, execution_failures)
                            + _pool_alerts(snap) + _failover_alerts(snap, failover_events))
    counts = {name: sum(1 for alert in alerts if alert["alert_type"] == name)
              for name in NON_HIDEABLE_ALERT_TYPES}
    simple = mode == "simple"
    return {
        "schema": SIMPLE_MODE_SCHEMA, "ui_mode": mode, "alerts_state": "ok",
        "governance_jargon_hidden": simple,
        "hidden_governance_panels": list(HIDDEN_GOVERNANCE_PANELS) if simple else [],
        "non_hideable_alert_types": list(NON_HIDEABLE_ALERT_TYPES),
        "non_hideable_enforced": True,
        "safety_alerts": alerts, "safety_alert_counts": counts,
        "needs_me": _needs_me(alerts), "in_progress": _active_items(snap),
        "recent_results": _result_items(snap),
    }
