"""Extracted submodule ``business_dag_allocation_mixin`` from ``business_dag_orchestrator.py``."""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from synodx.policy.allocator.capability_discovery_allocator import (
    AllocationHoldError,
    allocate_package_topology,
)
from synodx.policy.routing.user_selection_policy import (
    normalize_cascade_routing_policy,
    resolve_cascade_floor_plan,
)

from synodx.orchestration.dispatch.business_dag_helpers import (
    OrchestrationError,
    _ENGINE_OWNED_KWARGS,
)


class BusinessDagAllocationMixin:
    """Mixin for BusinessDagOrchestrator (business_dag_allocation_mixin)."""

    def stage_status(self, stage_id: str) -> str:
        with self._lock:
            stage = self._stages.get(stage_id)
            if stage is None:
                raise OrchestrationError("unknown_stage")
            return stage["status"]

    def is_workflow_complete(self) -> bool:
        with self._lock:
            return all(s["status"] == "accepted" for s in self._stages.values())

    def pending_decision_gates(self) -> list[str]:
        with self._lock:
            return [sid for sid, s in self._stages.items() if s["status"] == "awaiting_decision_gate"]

    @staticmethod
    def _pool_of(candidate: Mapping) -> str:
        return str(candidate.get("backend_pool_id") or candidate.get("account_group_id") or candidate.get("runtime_id") or "").strip()

    def _pool_ids(self, candidates: list[dict]) -> set:
        return {self._pool_of(c) for c in candidates} - {"", "unknown"}

    def _merged_in_flight(self) -> tuple[set, dict]:
        by_ref = {s["work_ref"]: s for s in self.fencing.active_claim_scopes()}
        for claim in self.claim_manager.active_claims():
            by_ref[claim["work_ref"]] = claim
        counts: dict[str, int] = {}
        for item in by_ref.values():
            pool = item["backend_pool_id"]
            counts[pool] = counts.get(pool, 0) + 1
        return {item["profile_id"] for item in by_ref.values()}, counts

    @staticmethod
    def _clean_policy_kwargs(policy_kwargs):
        conflicts = _ENGINE_OWNED_KWARGS.intersection(policy_kwargs)
        if conflicts:
            raise OrchestrationError("engine_controlled_kwarg_rejected")
        return dict(policy_kwargs)

    @staticmethod
    def _stage_failed_attempts(d, by_stage, sid):
        extra = () if by_stage is None else by_stage.get(sid, ())
        return list(d["failed_attempts"]) + list(extra)

    def _allocate_stage(self, d, candidates, *, now_ts, max_credit_multiplier,
                        recent_records, public_prior, project_id, failed, busy,
                        avail, policy_kwargs):
        min_rank = d["min_exec_rank"]
        forward = dict(policy_kwargs)
        cascade = forward.pop("cascade_routing_policy", None)
        plan_inputs = {key: forward.pop(key) for key in (
            "auto_escalate", "explicit_complexity",
            "prompt_declared_complexity", "explicit_exec_roles")
            if key in forward}
        call_extra = {"task_trait": d.get("task_trait")}
        if cascade is not None:
            plan = self._cascade_floor_plan(d, forward, plan_inputs, cascade)
            min_rank = plan["baseline_min_rank"]
            free_rank = plan["free_trial_min_rank"]
            if (d.get("free_trial_closed") is True
                    or d.get("free_trials_used", 0) >= plan["max_free_trials"]):
                free_rank = None
            params = inspect.signature(allocate_package_topology).parameters
            for name, value in (
                ("free_trial_min_rank", free_rank),
                ("cascade_routing_policy", cascade),
            ):
                if name in params:
                    call_extra[name] = value
        return allocate_package_topology(
            candidates,
            eligible_exec_roles=d["eligible_exec_roles"],
            min_exec_rank=min_rank,
            purpose="work",
            recent_records=recent_records,
            public_prior=public_prior,
            project_id=project_id,
            failed_attempts=failed,
            audit_roles=self.audit_seats,
            now_ts=now_ts,
            max_credit_multiplier=max_credit_multiplier,
            denylisted_profiles=frozenset(busy),
            prior_tainted_families=frozenset(d["tainted"]["families"]),
            pool_concurrency_limits=avail,
            **forward,
            **call_extra,
        )

    @staticmethod
    def _cascade_floor_plan(d, forward, plan_inputs, cascade):
        auto_escalate = plan_inputs.get("auto_escalate", True)
        if auto_escalate is None:
            auto_escalate = True
        explicit_roles = plan_inputs.get("explicit_exec_roles")
        stage_role = d.get("exec_role")
        if stage_role and (
            not explicit_roles or str(explicit_roles).strip().lower() == "auto"
        ):
            explicit_roles = stage_role
        return resolve_cascade_floor_plan(
            task_trait=d.get("task_trait"),
            cost_balance_mode=forward.get("cost_balance_mode"),
            auto_escalate=auto_escalate,
            explicit_complexity=plan_inputs.get("explicit_complexity"),
            prompt_declared_complexity=plan_inputs.get("prompt_declared_complexity"),
            explicit_exec_roles=explicit_roles,
            policy=normalize_cascade_routing_policy(cascade),
        )

    @staticmethod
    def _selected_role(alloc):
        routing = alloc.get("package_routing") or {}
        role = routing.get("selected_role")
        if role not in (alloc.get("exec_assignments") or {}):
            raise OrchestrationError("allocation_role_invalid")
        return role, routing

    def _hold_code_after_occupancy(self, d, candidates, *, now_ts, max_credit_multiplier,
                                   recent_records, public_prior, project_id, failed,
                                   raw_limits, policy_kwargs):
        """仅诊断：按原始容量且去掉实时占用重算，成功才说明是被实时占用阻塞。"""
        try:
            self._allocate_stage(
                d, candidates, now_ts=now_ts,
                max_credit_multiplier=max_credit_multiplier,
                recent_records=recent_records, public_prior=public_prior,
                project_id=project_id, failed=failed, busy=(),
                avail=raw_limits, policy_kwargs=policy_kwargs)
        except AllocationHoldError:
            return "execution_pool_starved_or_quorum_conflict"
        return "pool_concurrency_busy"
