"""Layer 4: mobile turn attempt lifecycle, settlement, stop-proof and failover."""
from __future__ import annotations
import time
import uuid
from collections.abc import Mapping
from synodx.storage.analytics.dispatch_analytics import finalize_dispatch_telemetry_task
from synodx.orchestration.mobile.mobile_task_failover import build_exhausted_record, selected_model as _selected_model, settled_turn as _settled
from synodx.orchestration.mobile.mobile_task_turn_isolation import IsolationError, isolate_orphan_turn
from synodx.orchestration.mobile.mobile_task_turn_store import TERMINAL_TURN_STATES, TaskTurnError, get_task_turn, resolve_turn_store_dir, update_task_turn
from synodx.orchestration.scheduler.owner_intent_gateway import append_communication_record, submit_owner_help_request
from synodx.orchestration.sessions.semantic_checkpoint_producer import maybe_record_turn_checkpoint
from synodx.orchestration.mobile.mobile_attempt_usage_agg import _attempt_policy_snapshot, _valid_number


def build_begin_fields(root, executor: dict, attempted=None, switches=None, *, fresh=True,
                       current_turn=None, attempt_started_at=None) -> dict:
    turn = current_turn if isinstance(current_turn, dict) else {}
    next_index = int(turn.get("attempt_count") or 0) + 1
    raw_started = time.time() if attempt_started_at is None else float(attempt_started_at)
    started_ms = int(round(raw_started * 1000))
    fields = {"status": "running", "paused_deferred": False, "selected_pool": executor.get("pool"),
              "selected_model": _selected_model(executor), "attempt_id": uuid.uuid4().hex,
              "attempt_count": next_index, "attempt_index": next_index,
              "attempt_started_at": int(raw_started),
              "attempt_started_ts_ms": started_ms,
              "worktree_path": str(root), "launch_intent_at": time.time(), "process_spawned": None}
    if fresh:
        fields["started_at"] = time.time()
    fields.update({key: [dict(item) for item in value] for key, value in (
        ("attempted_pools", attempted), ("failover_switches", switches)) if value})
    snapshot = fields.get("attempt_policy_snapshot")
    fields["attempt_policy_snapshot"] = (
        {**snapshot, "attempt_started_ts_ms": started_ms}
        if isinstance(snapshot, dict) else {"attempt_started_ts_ms": started_ms})
    return fields

def build_finish_fields(outcome: dict | None, failure_code: str | None, fresh: dict, *,
                        attempted=None, switches=None, failure_reason=None, extra=None) -> tuple:
    event, fields = _settled(outcome, failure_code, fresh)
    if outcome is not None:
        fields.update({key: outcome.get(key) for key in ("process_spawned", "qualified_stop_proven")})
    for key, value in (("attempted_pools", attempted), ("failover_switches", switches)):
        if value is not None:
            fields[key] = [dict(item) for item in value]
    if failure_reason:
        fields["failure_reason"] = failure_reason
    fields.update(extra or {})
    return event, fields

def settle_stop_proof_outcome(bridge, turn_id: str, chosen: dict, outcome: dict) -> bool:
    spawned = outcome.get("process_spawned") is not False
    proven = bool(outcome.get("qualified_stop_proven", "process_spawned" not in outcome))
    if spawned and proven:
        bridge._release(chosen)
        return True
    if not spawned:
        bridge._release(chosen)
        bridge._mark(turn_id, {"process_spawned": False, "error_code": "executor_not_started"})
        return True
    pool = chosen.get("pool")
    try:
        turn = get_task_turn(bridge._root, turn_id, state_dir=bridge._state_dir) or {}
        isolate_orphan_turn(
            resolve_turn_store_dir(bridge._root, bridge._state_dir),
            {**turn, "selected_pool": pool}, project_id=bridge._project_id,
            unknown_pool_occupancy=not bool(pool),
            reason="stop_unproven_completed" if outcome.get("ok") else "stop_unproven_isolated")
    except (OSError, IsolationError):
        bridge._latched_code = "worktree_isolation_persist_failed"
        if callable(bridge._isolation_latch_fn):
            bridge._isolation_latch_fn(bridge._latched_code)
    extra = {"process_spawned": True, "qualified_stop_proven": False, "isolation_triggered": True}
    finish_turn_attempt(bridge, turn_id, dict(outcome) if outcome.get("ok")
                        else {**outcome, "error_code": "stop_unproven_isolated"}, extra=extra)
    return False

def record_failover_exhausted(bridge, turn_id: str, attempted: list, switches: list,
                              reason: str) -> None:
    moment = round(time.time(), 3)
    bridge._mark(turn_id, {"attempted_pools": [dict(item) for item in attempted],
                           "failover_switches": [dict(item) for item in switches],
                           "failover_exhausted": True, "failure_reason": str(reason)})
    record = build_exhausted_record(turn_id, attempted, switches, reason, moment)
    payload = {"turn_id": turn_id, "switch_seq": record["switch_seq"], "reason": str(reason),
               "at": moment, "attempted_pools": [dict(item) for item in attempted]}
    try:
        saved = append_communication_record(bridge._root, record, state_dir=bridge._state_dir)
        if not saved.get("deduplicated"):
            submit_owner_help_request(
                bridge._root, work_ref=turn_id, role_id="mobile-task-bridge",
                title="执行器自动切换已耗尽",
                question=f"任务 {turn_id} 在 {len(attempted)} 次尝试后失败：{reason}",
                context_refs=(record["comm_id"],), severity="awaiting_owner",
                state_dir=bridge._state_dir, dedup_key=record["dedup_key"])
    except (OSError, ValueError) as exc:
        payload["notification_error"] = str(exc)[:200]
    bridge._emit("turn_failover_exhausted", payload)

def commit_start_attempt(bridge, turn_id: str, chosen: dict, attempted: list, switches: list, *,
                         fresh: bool, record: dict | None, outcome: dict | None) -> bool:
    try:
        state = begin_turn_attempt(bridge, turn_id, chosen, attempted, switches, fresh=fresh)
    except OSError:
        state = "error"
    if state != "ok":
        bridge._release(chosen)
        if record is not None:
            switches.pop()
        if state == "cancelled":
            finish_turn_attempt(bridge, turn_id, outcome={"cancelled": True},
                                attempted=attempted, switches=switches)
        return False
    if record is None:
        return True
    error = bridge._record_switch(record)
    if not error:
        bridge._emit("turn_failover", dict(switches[-1]))
        fresh_turn = get_task_turn(bridge._root, turn_id, state_dir=bridge._state_dir) or {}
        if not fresh_turn.get("cancel_requested"):
            return True
        bridge._release(chosen)
        finish_turn_attempt(bridge, turn_id, outcome={"cancelled": True},
                            attempted=attempted, switches=switches)
        return False
    switches.pop()
    bridge._release(chosen)
    reason = f"failover_record_unavailable: {str(error)[:160]}"
    finish_turn_attempt(bridge, turn_id, outcome=outcome, failure_code="failover_record_unavailable",
                        failure_reason=reason, attempted=attempted, switches=switches,
                        extra={"selected_pool": record["from_pool"],
                               "selected_model": record["from_model"]})
    bridge._emit("turn_failover_blocked", {
        "turn_id": turn_id, "reason": reason, "at": round(time.time(), 3),
        "attempted_pools": [dict(item) for item in attempted]})
    return False

def begin_turn_attempt(bridge, turn_id: str, executor: dict, attempted: list | None = None,
                       switches: list | None = None, *, fresh: bool = True) -> str:
    if fresh:
        bridge._cancel_event.clear()
        with bridge._guard:
            bridge._active_id = turn_id
    current = get_task_turn(bridge._root, turn_id, state_dir=bridge._state_dir)
    fields = build_begin_fields(bridge._root, executor, attempted, switches, fresh=fresh,
                                current_turn=current)
    snapshot = _attempt_policy_snapshot(
        bridge, executor if isinstance(executor, Mapping) else {})
    started_ms = fields.get("attempt_started_ts_ms")
    if isinstance(snapshot, dict) and _valid_number(started_ms):
        snapshot = {**snapshot, "attempt_started_ts_ms": started_ms}
    fields["attempt_policy_snapshot"] = snapshot
    try:
        saved = update_task_turn(bridge._root, turn_id, fields, state_dir=bridge._state_dir,
                                 guard_cancel=not fresh)
    except TaskTurnError as exc:
        bridge._clear(turn_id)
        return "cancelled" if exc.code == "turn_cancel_requested" else "gone"
    if saved.get("status") != "running":
        bridge._clear(turn_id)
        return "gone"
    if fresh:
        bridge._emit("turn_started", saved)
    return "ok"

def _finalize_turn_telemetry(bridge, turn_id: str, saved: Mapping) -> None:
    status = str(saved.get("status") or "")
    try:
        finalize_dispatch_telemetry_task(
            bridge._root, source_kind="mobile_turn", dispatch_id=f"turn:{turn_id}",
            cancelled=status in ("cancelled", "canceled"),
            error_code=saved.get("error_code"),
            state_dir=getattr(bridge, "_state_dir", None))
    except Exception:
        return


from synodx.orchestration.mobile.mobile_task_turn_store import (
    CHECKPOINT_TERMINAL_TURN_STATES as _CHECKPOINT_TERMINAL_STATES,
)


def _record_turn_checkpoint_safe(bridge, saved_turn) -> None:
    if not isinstance(saved_turn, Mapping):
        return
    if saved_turn.get("status") not in _CHECKPOINT_TERMINAL_STATES:
        return
    try:
        maybe_record_turn_checkpoint(bridge, saved_turn)
    except Exception as error:
        try:
            bridge._emit("checkpoint_record_failed", {
                "turn_id": saved_turn.get("turn_id"),
                "error_code": str(getattr(error, "code", None) or type(error).__name__),
                "message": str(error)[:200],
            })
        except Exception:
            return


def finish_turn_attempt(bridge, turn_id: str, outcome: dict | None = None,
                        failure_code: str | None = None, attempted: list | None = None,
                        switches: list | None = None, failure_reason: str | None = None,
                        extra: dict | None = None) -> None:
    fresh = get_task_turn(bridge._root, turn_id, state_dir=bridge._state_dir)
    if fresh is not None and fresh.get("status") in TERMINAL_TURN_STATES:
        _finalize_turn_telemetry(bridge, turn_id, fresh)
        _record_turn_checkpoint_safe(bridge, fresh)
    if fresh is None or fresh.get("status") in TERMINAL_TURN_STATES:
        bridge._clear(turn_id)
        return
    event, fields = build_finish_fields(outcome, failure_code, fresh, attempted=attempted,
                                        switches=switches, failure_reason=failure_reason, extra=extra)
    try:
        saved = update_task_turn(bridge._root, turn_id, fields, state_dir=bridge._state_dir)
    except TaskTurnError:
        saved = fresh
    _finalize_turn_telemetry(bridge, turn_id, saved)
    with bridge._guard:
        bridge._processed += 1
        if bridge._active_id == turn_id:
            bridge._active_id = None
    bridge._emit(event, saved)
    if saved.get("status") == "failed":
        bridge._pause_successors(turn_id)
    _record_turn_checkpoint_safe(bridge, saved)

def switch_to_attempt(bridge, turn_id: str, turn: dict, mode: str, source: dict, attempted: list,
                      switches: list, excluded: set[str], outcome: dict) -> tuple[dict | None, bool]:
    try:
        target = bridge._choose_attempt(turn, mode, excluded)
    except TaskTurnError as exc:
        record_failover_exhausted(bridge, turn_id, attempted, switches, exc.code)
        finish_turn_attempt(bridge, turn_id, outcome=outcome, attempted=attempted, switches=switches)
        return None, False
    if bridge._acquire_fn is not None and not bridge._acquire_fn(str(target.get("pool") or "")):
        fields = {"status": "queued", "paused_deferred": False, "attempted_pools": attempted,
                  "failover_switches": switches, "error_code": "pool_capacity_waiting"}
        try:
            update_task_turn(bridge._root, turn_id, fields, state_dir=bridge._state_dir)
        except (TaskTurnError, OSError):
            bridge._latched_code = "capacity_wait_persist_failed"
            if callable(bridge._isolation_latch_fn):
                bridge._isolation_latch_fn("capacity_wait_persist_failed")
        return None, True
    return target, False
