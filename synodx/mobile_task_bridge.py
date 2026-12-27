"""Background loop that claims queued mobile task turns and runs one executor."""
from __future__ import annotations
import inspect
import json
import threading
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from .layered_config_manager import LayeredConfigError, load_effective_config
from .mobile_task_executor import (
    build_turn_prompt, load_turn_executors, resolve_turn_executors_path, run_declarative_executor,
    select_turn_executor)
from .mobile_task_bridge_attempts import (
    _bridge_error, _selected_model, _settled, begin_turn_attempt, commit_start_attempt,
    finish_turn_attempt, record_attempt_telemetry_and_usage, record_failover_exhausted,
    settle_stop_proof_outcome, switch_to_attempt)
from .mobile_task_failover import (
    _RETRYABLE_FAILOVER_CODES, _SWITCH_KEYS, _WORK_PARTIAL_WRITE, failover_record as _failover_record,
    record_switch_attempt)
from .mobile_task_turn_approval import (
    ApprovalError, resolve_rotation_handoff, rotation_turn_marked, verify_launch_binding)
from .mobile_task_turn_approval_session import build_grant_launch_validator
from .mobile_task_turn_isolation import IsolationError, get_active_isolation, isolate_orphan_turn
from .mobile_task_turn_store import (
    TaskTurnError, cancel_task_turn, get_task_turn, iter_active_turns,
    pause_queued_turns_after_failure, recover_interrupted_turns, resolve_turn_store_dir, update_task_turn)
from .owner_intent_gateway import append_communication_record, get_mobile_sync_summary
from .paths import resolve_project_runtime_dir
from .scheduler_instance_lease import lease_state_path, read_lease_state
from .scheduler_priority_queue import (
    SchedulerPriorityQueueError, normalize_priority_queue_policy, rank_scheduler_queue)
from .scheduler_routing_policy import SchedulerRoutingError, normalize_scheduler_routing
from .store_project_capability_matrix import load_project_pool_usage, record_project_pool_dispatch
__all__ = ("MobileTaskBridge", "build_turn_prompt", "load_turn_executors",
           "resolve_turn_executors_path", "run_declarative_executor", "select_turn_executor")
_PRIORITY_POLICY_KEYS = ("scheduler_priority_queue", "priority_queue_policy", "priority_queue")


def _extract_priority_policy(config):
    if isinstance(config, Mapping):
        for key in _PRIORITY_POLICY_KEYS:
            value = config.get(key)
            if value is not None:
                return value
    return None


def _read_json_object(path) -> dict | None:
    try:
        raw = Path(path).read_text(encoding="utf-8-sig")
        payload = json.loads(raw)
    except (OSError, UnicodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _raw_priority_policy(project_root, config_paths):
    root = Path(project_root)
    paths = config_paths if isinstance(config_paths, Mapping) else {}
    candidates = []
    if paths.get("project_config_path"):
        candidates.append(Path(paths["project_config_path"]))
    candidates.append(root / "coordination" / "project-config.json")
    candidates.append(root / ".synodx" / "project-config.json")
    try:
        candidates.append(resolve_project_runtime_dir(root) / "project-config.json")
    except (OSError, ValueError):
        pass
    seen = set()
    for path in candidates:
        marker = str(path)
        if marker in seen:
            continue
        seen.add(marker)
        raw = _extract_priority_policy(_read_json_object(path))
        if raw is not None:
            return raw
    return None


def _normalize_priority_policy(raw) -> dict:
    try:
        return normalize_priority_queue_policy(raw)
    except SchedulerPriorityQueueError:
        return normalize_priority_queue_policy({"enabled": False})


_PRIORITY_ALIASES = {
    "P0": "human_unblock", "P1": "checkpoint_resume",
    "P2": "execution_wave", "P3": "background_gc",
}


def _priority_item(item: dict) -> dict:
    row = dict(item)
    cls = row.get("priority_class")
    if isinstance(cls, str) and cls in _PRIORITY_ALIASES:
        row["priority_class"] = _PRIORITY_ALIASES[cls]
    return row

class MobileTaskBridge:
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
    def _choose_attempt(self, turn: dict, mode: str, excluded: set[str] | None = None) -> dict:
        try:
            view = load_effective_config(self._root, **self._config_paths)
            effective = view["effective"]
        except (LayeredConfigError, OSError, ValueError):
            raise TaskTurnError("config_unavailable", status_code=500) from None
        source = (view.get("provenance") or {}).get("mode")
        layer = source.get("layer") if isinstance(source, dict) else source
        live_mode = str((effective.get("mode") if layer != "default" else None) or self._project_mode or "active")
        if live_mode == "observe" and mode == "work":
            raise TaskTurnError("project_observe_only", status_code=403)
        rows = load_turn_executors(self._root, executors_path=self._executors_path, fallback_paths=self._fallback_executors)
        try:
            persisted = load_project_pool_usage(self._root, kind="exec", state_dir=self._state_dir)
        except (OSError, ValueError):
            persisted = {}
        with self._guard:
            usage = {pool: max(int(persisted.get(pool, 0)), int(self._prior.get(pool, 0)))
                     for pool in {*persisted, *self._prior}}
        pinned, frozen_model = self._pinned(turn), turn.get("frozen_model_id")
        preferred = turn.get("frozen_pool") or (turn.get("preferred_pool") if (pinned or not excluded) else None)
        exclude = set(excluded or ()) if (pinned or excluded or self._auto_failover()) else set()
        return select_turn_executor(self._root, mode=mode, preferred_pool=preferred, executors=rows,
            prior_usage=usage, effective_config=effective, exclude_pools=exclude or None, exec_tier=turn.get("exec_tier"),
            candidate_models=[frozen_model] if frozen_model else None, require_bound_model=bool(frozen_model),
            require_readonly=turn.get("required_permission") == "readonly" or live_mode == "observe")
    def _render_prompt(self, turn: dict, frozen_prompt: str | None,
                       allow_rotation_fallback: bool = False) -> str:
        if frozen_prompt is not None:
            return frozen_prompt
        render_turn = turn
        if rotation_turn_marked(turn) and allow_rotation_fallback:
            try:
                resolved = resolve_rotation_handoff(
                    self._root, turn, allowed_stages=("completed",))
            except ApprovalError as exc:
                raise TaskTurnError(exc.code, status_code=409) from None
            render_turn = {**turn, "prompt": resolved["envelope_text"]}
        try:
            return build_turn_prompt(self._root, render_turn)
        except TaskTurnError:
            raise
        except Exception:
            raise TaskTurnError("prompt_render_failed", status_code=500) from None

    def _invoke(self, turn: dict, chosen: dict, mode: str, frozen_prompt: str | None = None) -> dict:
        options = {"cancel_event": self._cancel_event}
        try:
            params = inspect.signature(self._executor_fn).parameters
        except (TypeError, ValueError):
            params = {}
        accepts_kwargs = any(param.kind == inspect.Parameter.VAR_KEYWORD
                             for param in params.values())
        fresh = get_task_turn(self._root, str(turn.get("turn_id") or ""),
                              state_dir=self._state_dir) or {}
        launch_record = self._attempt_launch_record(turn, fresh)
        for name, value in (("frozen_prompt", frozen_prompt), ("lease_fence_fn", self._lease_fence_fn),
                            ("child_process_hook", self._child_process_hook),
                            ("attempt_launch_record", launch_record)):
            if accepts_kwargs or name in params:
                options[name] = value
        prompt = self._render_prompt(turn, frozen_prompt, allow_rotation_fallback=True)
        executor = {**dict(chosen), "mode": mode,
                    "frozen_effort": str(turn.get("frozen_effort") or ""),
                    "resolved_effort": str(turn.get("frozen_effort") or "")}
        try:
            return self._executor_fn(executor, prompt, self._root, **options)
        except Exception as exc:
            return {**_bridge_error(exc), "process_spawned": False, "qualified_stop_proven": True}
    def _verify_rotation_before_run(self, turn: dict) -> bool:
        if not rotation_turn_marked(turn):
            return True
        try:
            resolve_rotation_handoff(self._root, turn, allowed_stages=("completed",))
        except (ApprovalError, OSError, ValueError, TypeError, RuntimeError) as exc:
            finish_turn_attempt(self, str(turn.get("turn_id") or ""),
                                failure_code=getattr(exc, "code", "rotation_verification_unavailable"))
            return False
        return True
    def _run_turn(self, turn: dict) -> None:
        turn_id = str(turn.get("turn_id") or "")
        mode = str(turn.get("mode") or "ask")
        pinned = self._pinned(turn)
        if self._isolated():
            return
        if not self._verify_rotation_before_run(turn):
            return
        attempted = [dict(item) for item in (turn.get("attempted_pools") or ())]
        switches = [dict(item) for item in (turn.get("failover_switches") or ())]
        try:
            if attempted and not self._auto_failover():
                finish_turn_attempt(self, turn_id, failure_code="auto_failover_disabled",
                                    attempted=attempted, switches=switches)
                return
            excluded = {str(item.get("pool") or "") for item in attempted if item.get("pool")}
            limit = 1 if pinned else self._failover_limit
            self._run_attempts(turn, turn_id, mode, pinned, attempted, switches, excluded, limit)
        except TaskTurnError as exc:
            finish_turn_attempt(self, turn_id, failure_code=exc.code)
        finally:
            with self._guard:
                self._active_id = None
    def _run_attempts(self, turn: dict, turn_id: str, mode: str, pinned: bool, attempted: list,
                      switches: list, excluded: set[str], limit: int) -> None:
        outcome, reason = None, None
        chosen = self._choose_attempt(turn, mode, excluded)
        while chosen is not None:
            state, frozen, attempt_meta = self._start(turn_id, turn, chosen, attempted, switches, fresh=outcome is None, admitted=outcome is not None, outcome=outcome)
            if state != "ok":
                return
            try:
                outcome = self._invoke(turn, chosen, mode, frozen_prompt=frozen)
            except Exception as exc:
                self._release(chosen)
                if isinstance(exc, TaskTurnError):
                    raise
                raise TaskTurnError("prompt_render_failed", status_code=500) from exc
            record_attempt_telemetry_and_usage(self, turn_id, chosen, outcome, attempt_meta)
            if not settle_stop_proof_outcome(self, turn_id, chosen, outcome):
                return
            if outcome.get("cancelled") is True or bool(outcome.get("ok")):
                break
            attempted.append({"pool": str(chosen.get("pool") or ""), "model": _selected_model(chosen),
                              "error_code": outcome.get("error_code"), "failed_at": round(time.time(), 3)})
            excluded.add(str(chosen.get("pool") or ""))
            stop, reason = self._stop_here(turn_id, mode, pinned, attempted, switches, limit, outcome)
            if stop:
                break
            fresh = get_task_turn(self._root, turn_id, state_dir=self._state_dir) or {}
            if fresh.get("cancel_requested") or not self._auto_failover():
                break
            chosen, deferred = switch_to_attempt(self, turn_id, turn, mode, chosen, attempted,
                                                 switches, excluded, outcome)
            if deferred:
                return
        finish_turn_attempt(self, turn_id, outcome=outcome, attempted=attempted, switches=switches,
                            failure_reason=reason)
    def _stop_here(self, turn_id: str, mode: str, pinned: bool, attempted: list, switches: list,
                   limit: int, outcome: dict) -> tuple[bool, str | None]:
        retryable = outcome.get("error_code") in _RETRYABLE_FAILOVER_CODES
        stop = pinned or len(attempted) >= limit or (mode == "work" and not retryable)
        reason = _WORK_PARTIAL_WRITE if (mode == "work" and not retryable) else None
        if stop and not pinned and reason is None:
            record_failover_exhausted(self, turn_id, attempted, switches, "attempt_limit_reached")
        return stop, reason
    def _prepare_resume_record(self, turn_id: str, attempted: list, switches: list, chosen: dict) -> dict:
        source = {**attempted[-1], "resolved_model": attempted[-1].get("model")}
        reason = str(source.get("error_code") or "pool_capacity_waiting")
        record = _failover_record(turn_id, len(switches) + 1, source, chosen, reason, time.time())
        switches.append({key: record[key] for key in _SWITCH_KEYS})
        return record
    def _start(self, turn_id: str, turn: dict, chosen: dict, attempted: list, switches: list, *,
               fresh: bool, admitted: bool = False, outcome: dict | None = None):
        if not admitted and self._acquire_fn is not None and not self._acquire_fn(str(chosen.get("pool") or "")):
            return "capacity", None, None
        if callable(self._lease_fence_fn) and not self._lease_fence_fn():
            self._release(chosen)
            return "refused", None, None
        frozen, record = None, None
        if fresh and turn.get("approval_required") is True:
            try:
                ok, code, frozen = verify_launch_binding(self._root, turn, chosen_executor=chosen,
                    live_revision=self._live_revision_fn() if callable(self._live_revision_fn) else None,
                    grant_validator=self._grant_validator)
            except Exception:
                self._release(chosen)
                finish_turn_attempt(self, turn_id, failure_code="approval_verification_failed")
                return "refused", None, None
            if not ok:
                self._release(chosen)
                finish_turn_attempt(self, turn_id, failure_code=code)
                return "refused", None, None
        if attempted:
            record = self._prepare_resume_record(turn_id, attempted, switches, chosen)
        if not commit_start_attempt(self, turn_id, chosen, attempted, switches, fresh=fresh, record=record, outcome=outcome):
            return "refused", None, None
        pool = str(chosen.get("pool") or "")
        if pool:
            with self._guard:
                self._prior[pool] = int(self._prior.get(pool, 0)) + 1
            with suppress(OSError, ValueError):
                record_project_pool_dispatch(self._root, turn_pool=pool, role="mobile_turn", model=_selected_model(chosen), state_dir=self._state_dir)
        try:
            fresh_turn = get_task_turn(self._root, turn_id, state_dir=self._state_dir) or {}
        except (TaskTurnError, OSError, ValueError, TypeError) as exc:
            self._release(chosen)
            finish_turn_attempt(self, turn_id, failure_code=getattr(exc, "code", "turn_read_failed"))
            return "refused", None, None
        attempt_index = int(fresh_turn.get("attempt_index") or fresh_turn.get("attempt_count") or 1)
        attempt_meta = {
            "attempt_index": attempt_index,
            "attempt_id": fresh_turn.get("attempt_id"),
            "attempt_started_at": fresh_turn.get("attempt_started_at"),
            "pool": pool,
            "model": _selected_model(chosen),
            "role": str(turn.get("assistant_role") or "mobile_turn"),
        }
        snapshot = fresh_turn.get("attempt_policy_snapshot")
        if isinstance(snapshot, Mapping):
            attempt_meta.update({
                "policy_snapshot": dict(snapshot),
                "cost_quota_policy": snapshot.get("cost_quota_policy"),
                "credit_multiplier": snapshot.get("credit_multiplier"),
                "pricing_snapshot": snapshot.get("pricing_snapshot"),
                "pool_quota_policy": snapshot.get("pool_quota_policy"),
                "public_prior": snapshot.get("public_prior"),
                "policy_snapshot_frozen": True,
                "policy_snapshot_degraded": bool(snapshot.get("degraded")),
            })
        return "ok", frozen, attempt_meta
    def _release(self, executor: dict) -> None:
        if self._release_fn is not None:
            self._release_fn(str(executor.get("pool") or ""))
    def _mark(self, turn_id: str, fields: dict) -> None:
        try:
            update_task_turn(self._root, turn_id, fields, state_dir=self._state_dir)
        except TaskTurnError:
            pass
    def _record_switch(self, record: dict) -> str:
        return record_switch_attempt(
            self._root, record, state_dir=self._state_dir, append_fn=append_communication_record)
    def _pause_successors(self, failed_turn_id: str) -> None:
        try:
            paused = pause_queued_turns_after_failure(
                self._root, failed_turn_id=failed_turn_id, state_dir=self._state_dir)
        except (TaskTurnError, OSError, ValueError):
            return
        paused_ids = [str(item.get("turn_id")) for item in paused]
        if paused_ids:
            self._emit("turns_auto_paused",
                       {"failed_turn_id": failed_turn_id, "paused_turn_ids": paused_ids})
    def _emit(self, event: str, payload: dict) -> None:
        if self._event_sink is not None:
            self._event_sink(event, dict(payload))
    def _clear(self, turn_id: str) -> None:
        with self._guard:
            if self._active_id == turn_id:
                self._active_id = None
