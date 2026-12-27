"""Layer 4: mobile turn failover helpers, settlement and bounded switch persistence."""
from __future__ import annotations

import hashlib
import time

from synodx.orchestration.scheduler.owner_intent_gateway import COMM_RECORD_SCHEMA, append_communication_record

_RETRYABLE_FAILOVER_CODES = frozenset({
    "executor_timeout", "executor_idle_timeout", "executor_not_started"})
_WORK_PARTIAL_WRITE = "work 模式可能已产生部分写入"
_SWITCH_RECORD_ATTEMPTS = 3
_SWITCH_RECORD_BACKOFF_SEC = 0.05
_SWITCH_KEYS = ("turn_id", "switch_seq", "from_pool", "from_model", "to_pool", "to_model",
                "reason", "at")


def selected_model(executor: dict):
    return executor.get("resolved_model") or executor.get("model_id")


def bridge_error(exc: Exception) -> dict:
    code = "executor_not_started" if isinstance(exc, OSError) else "bridge_error"
    return {
        "ok": False, "cancelled": False, "reply_text": "", "exit_code": None,
        "error_code": code, "stdout": "", "stderr": str(exc),
        "stderr_excerpt": str(exc)[-600:], "duration_ms": 0}


def settled_turn(outcome: dict | None, failure_code: str | None,
                 fresh: dict) -> tuple[str, dict]:
    if outcome is None:
        return "turn_failed", {
            "status": "failed", "error_code": failure_code, "finished_at": time.time()}
    ok = bool(outcome.get("ok"))
    unproven = (outcome.get("process_spawned") is not False
                and outcome.get("qualified_stop_proven") is False and not ok)
    cancelled = (bool(outcome.get("cancelled"))
                 or (bool(fresh.get("cancel_requested")) and not ok))
    if unproven:
        status = "failed"
    elif cancelled:
        status = "cancelled"
    else:
        status = "completed" if ok else "failed"
    return f"turn_{status}", {
        "status": status, "reply_text": outcome.get("reply_text") or "",
        "error_code": "stop_unproven_isolated" if unproven else outcome.get("error_code"),
        "stderr_excerpt": outcome.get("stderr_excerpt") or "",
        "exit_code": outcome.get("exit_code"), "duration_ms": outcome.get("duration_ms"),
        "finished_at": time.time(),
        "cancel_requested": bool(fresh.get("cancel_requested") or outcome.get("cancelled"))}


def comm_id(turn_id: str, seq: int, kind: str = "switch") -> str:
    digest = hashlib.sha256(f"{kind}:{turn_id}:{seq}".encode("utf-8")).hexdigest()
    return "com-fail-" + digest[:16]


def failover_record(turn_id: str, seq: int, source: dict, target: dict, reason,
                    at: float) -> dict:
    """不可变切换记录：轨迹、去重键与通信元数据一次成型，先落盘再启动备份执行器。"""
    moment = round(float(at), 3)
    return {
        "schema": COMM_RECORD_SCHEMA, "comm_id": comm_id(turn_id, seq), "kind": "turn_failover",
        "work_ref": turn_id, "turn_id": turn_id, "switch_seq": int(seq),
        "from_pool": str(source.get("pool") or ""),
        "from_model": selected_model(source) or "",
        "to_pool": str(target.get("pool") or ""),
        "to_model": selected_model(target) or "",
        "reason": str(reason or ""), "at": moment, "recorded_at": moment, "dismissible": True,
        "source_channel": "mobile_task_bridge", "requires_owner_action": False,
        "dedup_key": f"turn_failover:{turn_id}:{seq}"}


def record_switch_attempt(root, record: dict, state_dir=None, append_fn=None) -> str:
    """先持久化不可变切换记录再启动备份执行器；重试有界，失败返回原因。"""
    writer = append_fn if append_fn is not None else append_communication_record
    error = ""
    for attempt in range(_SWITCH_RECORD_ATTEMPTS):
        try:
            writer(root, record, state_dir=state_dir)
            return ""
        except (OSError, ValueError) as exc:
            error = str(exc)[:200]
            time.sleep(_SWITCH_RECORD_BACKOFF_SEC * (attempt + 1))
    return error


def build_exhausted_record(turn_id: str, attempted: list, switches: list, reason: str,
                           at: float) -> dict:
    """耗尽通信记录：记录最后一次尝试池/模型与尝试次数，供去重与 owner 求助绑定。"""
    moment = round(float(at), 3)
    seq = len(switches) + 1
    last = attempted[-1] if attempted else {}
    return {
        "schema": COMM_RECORD_SCHEMA, "comm_id": comm_id(turn_id, seq, "exhausted"),
        "kind": "turn_failover_exhausted", "work_ref": turn_id, "turn_id": turn_id,
        "switch_seq": seq, "from_pool": last.get("pool") or "",
        "from_model": last.get("model") or "", "to_pool": "", "to_model": "",
        "reason": str(reason), "recorded_at": moment, "attempted_count": len(attempted),
        "source_channel": "mobile_task_bridge", "requires_owner_action": True,
        "dismissible": True,
        "dedup_key": f"turn_failover_exhausted:{turn_id}:{len(attempted)}"}
