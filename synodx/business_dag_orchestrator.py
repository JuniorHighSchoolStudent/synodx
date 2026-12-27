"""Business-DAG orchestration across stage contracts, write claims, quorums, and decision gates."""

from __future__ import annotations

import inspect
import threading
from collections.abc import Mapping

from synodx.audit_quorum_replacer import select_audit_quorum
from synodx.capability_discovery_allocator import (
    ROLE_RANK,
    AllocationHoldError,
    allocate_package_topology,
)
from synodx.disjoint_writeset_claims import (
    ClaimConflictError,
    DisjointWriteSetClaimManager,
    normalize_writeset,
    path_within_writeset,
    resolve_worktree_root,
)
from synodx.family_quorum_policy import AUDIT_SEATS, QuorumStateController
from synodx.fenced_workspace_commit import FencedEpochCoordinator, FencingError
from synodx.live_capability_scanner import AdaptivePoolConcurrencyTracker
from synodx.stage_contracts import validate_stage_contracts
from synodx.user_selection_policy import (
    DEFAULT_TRAIT_MIN_EXEC_RANKS as TRAIT_TO_MIN_RANK,
    normalize_cascade_routing_policy,
    resolve_cascade_floor_plan,
)

ALL_EXEC_ROLES = tuple(ROLE_RANK)

# 引擎独占的分配参数：上游策略 kwargs 不得改写实时容量、繁忙模型、污点、时间与审监。
_ENGINE_OWNED_KWARGS = frozenset({
    "audit_roles", "now_ts", "denylisted_profiles", "prior_tainted_families",
    "pool_concurrency_limits", "exec_roles", "purpose", "catalog_candidates",
    "eligible_exec_roles", "min_exec_rank", "failed_attempts",
    "free_trial_min_rank", "task_trait",
})


def _empty_tainted() -> dict:
    return {"families": frozenset(), "actors": frozenset(), "sessions": frozenset()}


class OrchestrationError(RuntimeError):
    """Raised when business-DAG orchestration invariants are violated."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


def _clean(value):
    return value.strip() if isinstance(value, str) else ""


def _role_constraints(spec):
    """从 task_trait 推导能力下限，显式 exec_role 只收窄候选不扩权。"""
    raw = spec.get("exec_role")
    if raw is None:
        requested = ""
    elif isinstance(raw, str):
        requested = raw.strip()
    else:
        raise OrchestrationError("unknown_exec_role")
    trait = spec.get("task_trait")
    if requested:
        if requested not in ROLE_RANK:
            raise OrchestrationError("unknown_exec_role")
        return requested, (requested,), TRAIT_TO_MIN_RANK.get(trait, 1)
    if trait in TRAIT_TO_MIN_RANK:
        return None, ALL_EXEC_ROLES, TRAIT_TO_MIN_RANK[trait]
    raise OrchestrationError("unknown_task_trait")


def _build_descriptor(sid, stage, spec, stage_ids):
    exec_role, eligible, min_rank = _role_constraints(spec)
    try:
        write_set = normalize_writeset(spec.get("write_set"))
    except ClaimConflictError as exc:
        raise OrchestrationError("invalid_stage_writeset") from exc
    worktree_id = _clean(spec.get("worktree_id"))
    input_digest = _clean(spec.get("input_digest"))
    policy_digest = _clean(spec.get("policy_digest"))
    worktree_root = _clean(spec.get("worktree_root"))
    if any(not f or f == "unknown" for f in (worktree_id, input_digest, policy_digest)) or not worktree_root:
        raise OrchestrationError("invalid_stage_spec_field")
    try:
        worktree_root = resolve_worktree_root(worktree_root)
    except ClaimConflictError as exc:
        raise OrchestrationError("invalid_stage_spec_field") from exc
    stage_deps = tuple(stage.get("depends_on", ()) or ())
    if not all(dep in stage_ids for dep in stage_deps):
        raise OrchestrationError("invalid_stage_contract")
    return {"id": sid, "exec_role": exec_role, "eligible_exec_roles": eligible,
            "min_exec_rank": min_rank, "task_trait": spec.get("task_trait"),
            "write_set": write_set,
            "worktree_id": worktree_id, "input_digest": input_digest,
            "policy_digest": policy_digest, "worktree_root": worktree_root,
            "decision_gate_required": bool(spec.get("decision_gate_required", False)),
            "depends_on": stage_deps}


def validate_business_dag(workflow: dict, roles: dict, stage_runtime_specs: Mapping[str, dict]) -> dict:
    try:
        report = validate_stage_contracts(workflow, roles)
    except ValueError as exc:
        raise OrchestrationError("invalid_stage_contract") from exc
    if report.get("valid") is not True:
        raise OrchestrationError("invalid_stage_contract")
    if not isinstance(stage_runtime_specs, Mapping):
        raise OrchestrationError("missing_or_extra_stage_spec")
    stage_ids = {s["id"] for s in workflow["stages"]}
    if set(stage_runtime_specs.keys()) != stage_ids:
        raise OrchestrationError("missing_or_extra_stage_spec")
    return {s["id"]: _build_descriptor(s["id"], s, stage_runtime_specs[s["id"]], stage_ids) for s in workflow["stages"]}


class BusinessDagOrchestrator:
    """Coordinates stages through claims, fencing, quorums, and decision gates."""

    def __init__(self, workflow: dict, roles: dict, stage_runtime_specs: Mapping[str, dict], *, pool_tracker: AdaptivePoolConcurrencyTracker | None = None, global_max_parallel: int = 4, audit_seats: tuple[str, ...] = AUDIT_SEATS, journal_dir=None):
        self._lock = threading.RLock()
        self.audit_seats = tuple(audit_seats)
        descriptors = validate_business_dag(workflow, roles, stage_runtime_specs)
        self.claim_manager = DisjointWriteSetClaimManager(global_max_parallel=global_max_parallel)
        self.pool_tracker = pool_tracker if pool_tracker is not None else AdaptivePoolConcurrencyTracker(default_limit=global_max_parallel)
        self.fencing = FencedEpochCoordinator(journal_dir=journal_dir)
        self._stages = {}
        for sid, desc in descriptors.items():
            desc = dict(desc)
            desc["status"] = "pending"
            desc["open_findings"] = set()
            desc["active_claim"] = None
            desc["active_role"] = None
            desc["active_profile_id"] = None
            desc["failed_attempts"] = []
            desc["free_trials_used"] = 0
            desc["free_trial_closed"] = False
            desc["active_credit_multiplier"] = None
            desc["tainted"] = _empty_tainted()
            desc["gate_approver"] = None
            desc["quorum"] = QuorumStateController(expected_input_digest=desc["input_digest"], expected_policy_digest=desc["policy_digest"], audit_seats=self.audit_seats)
            self._stages[sid] = desc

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

    def dispatch_ready_wave(self, candidates: list[dict], *, now_ts: int,
                            max_credit_multiplier: float = 0.85, recent_records=(),
                            public_prior=None, project_id=None,
                            failed_attempts_by_stage=None, **policy_kwargs) -> dict:
        if failed_attempts_by_stage is not None and not isinstance(failed_attempts_by_stage, Mapping):
            raise OrchestrationError("invalid_failed_attempts_by_stage")
        policy = self._clean_policy_kwargs(policy_kwargs)
        dispatched, deferred = [], {}
        with self._lock:
            pool_ids = self._pool_ids(candidates)
            raw_limits = self.pool_tracker.effective_limits(pool_ids=pool_ids, now_ts=now_ts)
            for sid, d in self._stages.items():
                if d["status"] != "pending":
                    continue
                if any(self._stages[dep]["status"] != "accepted" for dep in d["depends_on"]):
                    deferred[sid] = "dependency_pending"
                    continue
                ok, code = self.claim_manager.can_claim_write(sid, write_set=d["write_set"], worktree_id=d["worktree_id"], worktree_root=d["worktree_root"], backend_pool_id="__probe__", profile_id=f"__probe__:{sid}")
                if not ok:
                    deferred[sid] = code
                    continue
                if self.fencing.active_token(sid) is not None:
                    deferred[sid] = "active_epoch_unrevoked"
                    continue
                busy, in_flight = self._merged_in_flight()
                avail = self.pool_tracker.effective_limits(pool_ids=pool_ids, now_ts=now_ts, active_in_flight=in_flight)
                failed = self._stage_failed_attempts(d, failed_attempts_by_stage, sid)
                try:
                    alloc = self._allocate_stage(
                        d, candidates, now_ts=now_ts,
                        max_credit_multiplier=max_credit_multiplier,
                        recent_records=recent_records, public_prior=public_prior,
                        project_id=project_id, failed=failed, busy=busy, avail=avail,
                        policy_kwargs=policy)
                    role, routing = self._selected_role(alloc)
                except AllocationHoldError as err:
                    code = err.code
                    if code == "execution_pool_starved_or_quorum_conflict":
                        code = self._hold_code_after_occupancy(
                            d, candidates, now_ts=now_ts,
                            max_credit_multiplier=max_credit_multiplier,
                            recent_records=recent_records, public_prior=public_prior,
                            project_id=project_id, failed=failed,
                            raw_limits=raw_limits, policy_kwargs=policy)
                    deferred[sid] = "active_epoch_unrevoked" if self.fencing.active_token(sid) is not None else code
                    continue
                try:
                    dispatched.append(self._dispatch_stage(sid, d, alloc, raw_limits, role, routing))
                except ClaimConflictError as err:
                    deferred[sid] = err.code
                    continue
        return {"dispatched": dispatched, "deferred": deferred}

    def _dispatch_stage(self, sid: str, d: dict, alloc: dict, raw_limits: dict,
                        role: str, routing: dict) -> dict:
        exec_cand = alloc["exec_assignments"][role]
        pool_id = self._pool_of(exec_cand)
        with self.fencing.lock:
            if self.fencing.active_token(sid) is not None:
                raise ClaimConflictError("active_epoch_unrevoked")
            claim = self.claim_manager.acquire_write_claim(sid, write_set=d["write_set"], worktree_id=d["worktree_id"], worktree_root=d["worktree_root"], backend_pool_id=pool_id, profile_id=exec_cand["profile_id"], pool_limits=raw_limits)
            try:
                ep = self.fencing.reserve_next_inactive_epoch(sid, claim["claim_id"], claim_scope=claim, global_max_parallel=self.claim_manager.global_max_parallel, pool_limits=raw_limits)
            except FencingError as exc:
                self.claim_manager.rollback_claim(claim["claim_id"])
                raise ClaimConflictError(exc.code) from exc
            claim = self.claim_manager.sync_claim_epoch(claim["claim_id"], ep)
        d["tainted"] = d["quorum"].record_author_attempt({"origin_family": exec_cand["origin_family"], "actor_id": exec_cand.get("actor_id") or exec_cand["profile_id"], "session_id": f"session:{claim['claim_id']}"})
        d["status"] = "claimed_running"
        d["active_claim"] = claim
        d["active_role"] = role
        d["active_profile_id"] = exec_cand["profile_id"]
        d["active_credit_multiplier"] = exec_cand.get("credit_multiplier")
        return {"stage_id": sid, "exec_role": role, "claim": claim,
                "exec_profile": exec_cand, "planned_audit_assignments": alloc["audit_assignments"],
                "package_routing": routing}

    def commit_stage_files(self, stage_id: str, files: Mapping[str, bytes], *, journal_dir) -> list[dict]:
        with self._lock:
            d = self._stages.get(stage_id)
            if d is None or d["status"] != "claimed_running":
                raise OrchestrationError("stage_not_running")
            if not files:
                raise OrchestrationError("empty_files")
            for rel_path in files:
                try:
                    declared = path_within_writeset(rel_path, d["write_set"])
                except ClaimConflictError as exc:
                    raise OrchestrationError("undeclared_write_path") from exc
                if not declared:
                    raise OrchestrationError("undeclared_write_path")
            claim = d["active_claim"]
            receipts = []
            for rel_path, content in files.items():
                receipts.append(self.fencing.write_file(d["worktree_root"], journal_dir, intent_id=None, work_ref=stage_id, claim_id=claim["claim_id"], epoch=claim["epoch"], rel_path=rel_path, content_bytes=content))
            return receipts

    def finish_execution_and_verify(self, stage_id: str, *, verification_passed: bool, qualified_stop_proven: bool, now_ts: int, rate_limited: bool = False, hard_pause: bool = False) -> str:
        with self._lock, self.fencing.lock:
            d = self._stages.get(stage_id)
            if d is None or d["status"] != "claimed_running":
                raise OrchestrationError("stage_not_running")
            claim = d["active_claim"]
            if qualified_stop_proven is not True:
                raise OrchestrationError("stop_unproven")
            try:
                self.fencing.revoke_token(stage_id, qualified_stop_proven=True)
                self.claim_manager.release_claim(claim["claim_id"], qualified_stop_proven=True)
            except (ClaimConflictError, FencingError) as exc:
                raise OrchestrationError(exc.code) from exc
            d["active_claim"] = None
            role, profile = d["active_role"], d["active_profile_id"]
            d["active_role"], d["active_profile_id"] = None, None
            # 真实执行失败才计入该派发的失败序列；限流与领取竞争不算模型失败。
            if not rate_limited and verification_passed is not True:
                if role and profile:
                    d["failed_attempts"].append((role, profile))
                if role in ("EXEC-E2", "EXEC-E1"):
                    d["free_trial_closed"] = True
                if d.get("active_credit_multiplier") == 0.0:
                    d["free_trials_used"] += 1
            if rate_limited is True:
                self.pool_tracker.record_rate_limit(claim["backend_pool_id"], now_ts=now_ts, hard_pause=hard_pause)
                d["status"] = "pending"
                return "pending"
            self.pool_tracker.record_success(claim["backend_pool_id"], now_ts=now_ts)
            d["status"] = "verified_awaiting_audit" if verification_passed is True else "verification_failed"
            return d["status"]

    @staticmethod
    def _strip_ids(values) -> set:
        return {s.strip() for s in values if isinstance(s, str) and s.strip()}

    def record_audit_vote(self, stage_id: str, vote: dict, *, finding_ids_opened=(), finding_ids_closed=()) -> dict:
        with self._lock:
            d = self._stages.get(stage_id)
            if d is None or d["status"] not in ("verified_awaiting_audit", "changes_requested"):
                raise OrchestrationError("stage_not_awaiting_audit")
            ok, reason = d["quorum"].submit_vote(vote)
            if not ok:
                raise OrchestrationError(reason)
            d["open_findings"].update(self._strip_ids(finding_ids_opened))
            d["open_findings"].difference_update(self._strip_ids(finding_ids_closed))
            ev = d["quorum"].evaluate()
            if ev["quorum_passed"] is True and not d["open_findings"]:
                d["status"] = "awaiting_decision_gate" if d["decision_gate_required"] else "accepted"
            elif any(v.get("verdict") in ("CHANGES_REQUESTED", "HOLD") for v in ev["counted_votes"].values()):
                d["status"] = "changes_requested"
            return {"stage_id": stage_id, "status": d["status"], "quorum_met": ev["quorum_passed"], "quorum_passed": ev["quorum_passed"], "open_findings": sorted(d["open_findings"])}

    def resolve_decision_gate(self, stage_id: str, *, actor_id: str, actor_origin_family: str, approved: bool) -> str:
        with self._lock:
            d = self._stages.get(stage_id)
            if d is None or d["status"] != "awaiting_decision_gate":
                raise OrchestrationError("stage_not_awaiting_gate")
            actor_id = (actor_id or "").strip()
            family = (actor_origin_family or "").strip()
            if not actor_id or actor_id == "unknown" or not family or family == "unknown":
                raise OrchestrationError("invalid_gate_actor")
            tainted = d["tainted"]
            if family in tainted["families"] or actor_id in tainted["actors"]:
                raise OrchestrationError("tainted_gate_approver")
            d["gate_approver"] = (actor_id, family)
            d["status"] = "accepted" if approved is True else "gate_rejected"
            return d["status"]

    def requeue_stage_for_remediation(self, stage_id: str, *, new_input_digest: str | None = None, new_policy_digest: str | None = None) -> str:
        with self._lock:
            d = self._stages.get(stage_id)
            if d is None:
                raise OrchestrationError("unknown_stage")
            remediable = d["status"] in ("verification_failed", "changes_requested", "gate_rejected")
            if not remediable or d["active_claim"] is not None:
                raise OrchestrationError("stage_not_remediable")
            next_in = d["input_digest"] if new_input_digest is None else _clean(new_input_digest)
            next_pol = d["policy_digest"] if new_policy_digest is None else _clean(new_policy_digest)
            if not next_in or next_in == "unknown" or not next_pol or next_pol == "unknown":
                raise OrchestrationError("invalid_stage_spec_field")
            d["input_digest"], d["policy_digest"] = next_in, next_pol
            d["quorum"] = QuorumStateController(expected_input_digest=d["input_digest"], expected_policy_digest=d["policy_digest"], initial_tainted=d["tainted"], audit_seats=self.audit_seats)
            d["gate_approver"] = None
            # 业务返工属于新派发：重置失败序列，但 d["tainted"] 经 initial_tainted 保留作者污点，
            # free_trials_used 与 free_trial_closed 也不因返工重置。
            d["failed_attempts"] = []
            d["status"] = "pending"
            return "pending"

    def failover_audit_quorum(self, stage_id: str, candidates: list[dict], *, now_ts: int, max_credit_multiplier: float = 0.85) -> dict:
        with self._lock:
            d = self._stages.get(stage_id)
            if d is None:
                raise OrchestrationError("unknown_stage")
            ev = d["quorum"].evaluate()
            existing = {s: v for s, v in ev["counted_votes"].items() if v.get("verdict") == "PASS"}
            tainted = d["tainted"]
            return select_audit_quorum(candidates, tainted_origins=tainted, existing_counted_votes=existing, now_ts=now_ts, max_credit_multiplier=max_credit_multiplier, audit_seats=self.audit_seats)
