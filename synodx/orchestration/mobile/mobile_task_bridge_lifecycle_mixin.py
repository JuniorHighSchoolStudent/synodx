"""Extracted submodule ``mobile_task_bridge_lifecycle_mixin`` from ``mobile_task_bridge.py``."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
from synodx.orchestration.mobile.mobile_task_executor import (
    load_turn_executors,
    run_declarative_executor,
)
from synodx.orchestration.mobile.mobile_task_bridge_attempts import finish_turn_attempt
from synodx.orchestration.mobile.mobile_task_turn_approval import (
    ApprovalError,
    resolve_rotation_handoff,
    rotation_turn_marked,
)
from synodx.orchestration.mobile.mobile_task_turn_approval_session import (
    build_grant_launch_validator,
)
from synodx.orchestration.mobile.mobile_task_turn_isolation import (
    IsolationError,
    get_active_isolation,
    isolate_orphan_turn,
)
from synodx.orchestration.mobile.mobile_task_turn_store import (
    TaskTurnError,
    cancel_task_turn,
    iter_active_turns,
    recover_interrupted_turns,
    resolve_turn_store_dir,
)
from synodx.orchestration.scheduler.owner_intent_gateway import get_mobile_sync_summary
from synodx.storage.fencing.scheduler_instance_lease import lease_state_path, read_lease_state
from synodx.policy.routing.scheduler_priority_queue import (
    SchedulerPriorityQueueError,
    rank_scheduler_queue,
)
from synodx.policy.routing.scheduler_routing_policy import (
    SchedulerRoutingError,
    normalize_scheduler_routing,
)

from synodx.orchestration.mobile.mobile_task_bridge_helpers import (
    _extract_priority_policy,
    _normalize_priority_policy,
    _priority_item,
    _raw_priority_policy,
)


class MobileTaskBridgeLifecycleMixin:
    """Mixin for MobileTaskBridge (mobile_task_bridge_lifecycle_mixin)."""

    def __init__(self, project_root: Path, *, state_dir: Path | None = None, executors_path=None, executor_fn=None,
                 event_sink=None, poll_interval_sec: float = 0.5, max_failover_attempts: int = 3, hub_paced: bool = False,
                 project_id: str | None = None, project_mode: str | None = None, pool_acquirer=None, pool_releaser=None,
                 isolation_latch_fn=None, live_revision_fn=None, global_config_path=None, project_config_path=None,
                 lease_fence_fn=None, child_process_hook=None, grant_validator=None, fallback_executor_paths=(),
                 lease_epoch_fn=None, priority_queue_policy=None):
        self._root, self._state_dir, self._executors_path = Path(project_root), state_dir, executors_path
        self._executor_fn, self._event_sink = executor_fn or run_declarative_executor, event_sink
        self._lease_fence_fn, self._child_process_hook = lease_fence_fn, child_process_hook
        self._lease_epoch_fn = lease_epoch_fn
        self._priority_queue_policy_override = priority_queue_policy
        self._grant_validator = grant_validator if grant_validator is not None else (
            build_grant_launch_validator(resolve_turn_store_dir(self._root, self._state_dir)))
        self._poll, self._guard = float(poll_interval_sec), threading.Lock()
        self._failover_limit = max(1, int(max_failover_attempts))
        self._stop_event, self._wake_event, self._cancel_event = threading.Event(), threading.Event(), threading.Event()
        self._thread, self._active_id, self._processed, self._running, self._prior, self._fallback_executors = None, None, 0, False, {}, tuple(fallback_executor_paths or ())
        self._hub_paced, self._project_mode = bool(hub_paced), project_mode
        self._project_id = project_id or self._root.name or "project"
        self._acquire_fn, self._release_fn, self._latched_code = pool_acquirer, pool_releaser, ""
        self._isolation_latch_fn, self._live_revision_fn = isolation_latch_fn, live_revision_fn
        self._config_paths = {"global_config_path": global_config_path, "project_config_path": project_config_path}

    def start(self) -> None:
        with self._guard:
            if self._thread is not None and self._thread.is_alive():
                return
            try:
                recover_interrupted_turns(self._root, state_dir=self._state_dir, strict_corrupt=True,
                    on_orphan=lambda d, t, **kw: isolate_orphan_turn(d, t, project_id=self._project_id, **kw))
            except OSError:
                self._latched_code = "worktree_isolation_persist_failed"
            for event in (self._stop_event, self._cancel_event, self._wake_event):
                event.clear()
            self._running = True
            if not self._hub_paced:
                self._thread = threading.Thread(target=self._loop, name="mobile-task-bridge", daemon=True)
                self._thread.start()

    def stop(self, timeout_sec: float = 2.0) -> None:
        for event in (self._stop_event, self._wake_event, self._cancel_event):
            event.set()
        thread = self._thread
        if thread is not None:
            thread.join(float(timeout_sec))
        with self._guard:
            self._running = bool(thread is not None and thread.is_alive())

    def wake(self) -> None:
        self._wake_event.set()

    def cancel_turn(self, turn_id: str, reason: str = "cancelled_by_user") -> dict:
        result = cancel_task_turn(self._root, turn_id, reason=reason, state_dir=self._state_dir)
        with self._guard:
            if turn_id == self._active_id:
                self._cancel_event.set()
        return result

    def status(self) -> dict:
        try:
            configured = bool(load_turn_executors(self._root, executors_path=self._executors_path, fallback_paths=self._fallback_executors))
        except (TaskTurnError, OSError):
            configured = 0
        with self._guard:
            alive = self._hub_paced or (self._thread is not None and self._thread.is_alive())
            return {"running": bool(self._running and alive), "active_turn_id": self._active_id,
                    "processed_count": self._processed, "executors_configured": configured}

    def run_next_turn_once(self) -> bool:
        if self._isolated():
            return False
        turn = self._next_turn()
        if turn is None:
            return False
        self._run_turn(turn)
        return True

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            if not self.run_next_turn_once():
                self._wake_event.wait(self._poll)
                self._wake_event.clear()

    def _isolated(self) -> bool:
        latch = self._isolation_latch_fn
        if self._latched_code or (callable(latch) and latch()):
            return True
        try:
            return get_active_isolation(resolve_turn_store_dir(self._root, self._state_dir)) is not None
        except IsolationError:
            return True

    def _resolve_priority_queue_policy(self) -> dict:
        for attr in ("_priority_queue_policy_override", "_priority_queue_policy"):
            raw = self.__dict__.get(attr)
            if raw is not None:
                return _normalize_priority_policy(raw)
        effective = {}
        try:
            view = load_effective_config(self._root, **self._config_paths)
            effective = view.get("effective") if isinstance(view, dict) else {}
        except (LayeredConfigError, OSError, ValueError):
            effective = {}
        raw = _extract_priority_policy(effective)
        if raw is None:
            raw = _raw_priority_policy(self._root, self._config_paths)
        return _normalize_priority_policy(raw)

    def _current_lease_epoch(self):
        if callable(self._lease_epoch_fn):
            try:
                value = self._lease_epoch_fn()
                if value is not None:
                    return value
            except (OSError, ValueError, TypeError, RuntimeError):
                pass
        try:
            turns_dir = resolve_turn_store_dir(self._root, self._state_dir)
            if lease_state_path(turns_dir).is_file():
                lease = read_lease_state(turns_dir, project_id=self._project_id)
                epoch = lease.get("epoch") if isinstance(lease, dict) else None
                if type(epoch) is int:
                    return epoch
        except (OSError, ValueError, TypeError, RuntimeError):
            return None
        return None

    def _attempt_launch_record(self, turn: dict, fresh: dict) -> dict:
        lease_epoch = fresh.get("lease_epoch")
        if lease_epoch is None:
            lease_epoch = self._current_lease_epoch()
        return {
            "attempt_id": str(fresh.get("attempt_id") or turn.get("attempt_id") or ""),
            "session_id": turn.get("session_id"),
            "lease_epoch": lease_epoch,
            "worktree_path": str(self._root),
            "project_root": str(self._root),
        }

    def _fail_unready_rotation(self, turn: dict, code: str) -> None:
        """不可恢复冲突落失败终态并保留原因，不授予授权、不调用执行器。"""
        turn_id = str(turn.get("turn_id") or "").strip()
        if turn_id:
            finish_turn_attempt(self, turn_id, failure_code=code)

    def _rotation_dispatch_visible(self, turn: dict) -> bool:
        """轮换回合仅在 completed 且同引用原文完整可校验时可见。

        暂时不可读、阶段未就绪或已取消保持原状态可重试；不可恢复冲突落失败终态
        并显示原因，均不取走、不执行；普通回合继续按原合同调度。
        """
        if not rotation_turn_marked(turn):
            return True
        try:
            resolve_rotation_handoff(
                self._root, turn, allowed_stages=("completed",))
            return True
        except ApprovalError as error:
            if error.code in ("rotation_evidence_unreadable",
                              "rotation_not_ready", "rotation_aborted"):
                return False
            self._fail_unready_rotation(turn, error.code)
            return False
        except (OSError, ValueError, TypeError, RuntimeError):
            return False

    def _next_turn(self):
        try:
            summary = get_mobile_sync_summary(self._root, state_dir=self._state_dir)
            rows = iter_active_turns(self._root, state_dir=self._state_dir, strict_corrupt=True)
        except (OSError, ValueError, TaskTurnError, IsolationError):
            return None
        if str(summary.get("dispatch_state") or "").startswith("paused"):
            for item in rows:
                if item.get("status") == "queued" and not item.get("paused_deferred"):
                    self._mark(str(item["turn_id"]), {"paused_deferred": True})
            return None
        candidates = [item for item in rows if item.get("status") == "queued"
                      and not (item.get("paused_deferred") and item.get("pause_reason"))
                      and self._rotation_dispatch_visible(item)]
        if not candidates:
            return None
        policy = self._resolve_priority_queue_policy()
        if policy.get("enabled") is True:
            try:
                ranked = rank_scheduler_queue(
                    [_priority_item(item) for item in candidates],
                    now_ts=time.time(), policy=policy)
            except SchedulerPriorityQueueError:
                return candidates[0]
            return ranked[0] if ranked else None
        return candidates[0]

    def _pinned(self, turn: dict) -> bool:
        return bool(turn.get("approval_required") is True or turn.get("frozen_pool")
                    or turn.get("pool_pinned") is True
                    or (turn.get("preferred_pool") and "pool_pinned" not in turn))

    def _auto_failover(self) -> bool:
        try:
            config = load_effective_config(self._root, **self._config_paths)["effective"]
            return normalize_scheduler_routing(config.get("scheduler_routing"))["allow_auto_failover"] is True
        except (LayeredConfigError, SchedulerRoutingError, OSError, ValueError):
            return False
