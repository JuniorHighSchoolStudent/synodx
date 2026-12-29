"""Background loop that claims queued mobile task turns and runs one executor."""

from __future__ import annotations

import inspect
import time
from collections.abc import Mapping
from contextlib import suppress
from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
from synodx.runtime.evidence.capability_evidence_policy import (
    CapabilityEvidencePolicyError,
    resolve_evidence_policy,
    with_dispatch_evidence_defaults,
)
from synodx.orchestration.mobile.mobile_task_executor import (
    build_turn_prompt,
    load_turn_executors,
    resolve_turn_executors_path,
    select_turn_executor,
)
from synodx.orchestration.mobile.mobile_task_bridge_attempts import (
    _bridge_error,
    _selected_model,
    _settled,
    begin_turn_attempt,
    commit_start_attempt,
    finish_turn_attempt,
    record_attempt_telemetry_and_usage,
    record_failover_exhausted,
    settle_stop_proof_outcome,
    switch_to_attempt,
)
from synodx.orchestration.mobile.mobile_task_failover import (
    _RETRYABLE_FAILOVER_CODES,
    _SWITCH_KEYS,
    _WORK_PARTIAL_WRITE,
    failover_record as _failover_record,
    record_switch_attempt,
)
from synodx.orchestration.mobile.mobile_task_turn_approval import (
    ApprovalError,
    resolve_rotation_handoff,
    rotation_turn_marked,
    verify_launch_binding,
)
from synodx.orchestration.mobile.mobile_task_turn_store import (
    TaskTurnError,
    get_task_turn,
    pause_queued_turns_after_failure,
    update_task_turn,
)
from synodx.orchestration.scheduler.owner_intent_gateway import append_communication_record
from synodx.storage.ledgers.store_project_capability_matrix import (
    load_project_pool_usage,
    record_project_pool_dispatch,
)

from synodx.orchestration.mobile.mobile_task_bridge_lifecycle_mixin import (
    MobileTaskBridgeLifecycleMixin,
)

from synodx.orchestration.mobile import (
    mobile_task_bridge_helpers as _mobile_task_bridge_helpers,
    mobile_task_bridge_lifecycle_mixin as _mobile_task_bridge_lifecycle_mixin,
)
from synodx.runtime.facade_bridge import install_facade_bridge


class MobileTaskBridge(MobileTaskBridgeLifecycleMixin):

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

    def _resolve_turn_evidence_policy(self) -> dict:
        effective = load_effective_config(self._root, **self._config_paths)["effective"]
        base = resolve_evidence_policy(effective)
        return with_dispatch_evidence_defaults(base)[0]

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
            ev_policy = self._resolve_turn_evidence_policy()
            if accepts_kwargs or "evidence_policy" in params:
                options["evidence_policy"] = ev_policy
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


install_facade_bridge(__name__, (_mobile_task_bridge_helpers, _mobile_task_bridge_lifecycle_mixin))
