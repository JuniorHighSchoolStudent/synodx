"""Business-DAG orchestration across stage contracts, write claims, quorums, and decision gates."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from synodx.policy.quorum.audit_quorum_replacer import select_audit_quorum
from synodx.policy.allocator.capability_discovery_allocator import AllocationHoldError
from synodx.storage.fencing.disjoint_writeset_claims import (
    ClaimConflictError,
    DisjointWriteSetClaimManager,
    path_within_writeset,
)
from synodx.policy.quorum.family_quorum_policy import AUDIT_SEATS, QuorumStateController
from synodx.storage.fencing.fenced_workspace_commit import FencedEpochCoordinator, FencingError
from synodx.runtime.discovery.live_capability_scanner import AdaptivePoolConcurrencyTracker

from synodx.orchestration.dispatch.business_dag_helpers import (
    OrchestrationError,
    _clean,
    _empty_tainted,
    compute_heft_upward_ranks,
    order_ready_stages_heft,
    validate_business_dag,
    ALL_EXEC_ROLES,
)
from synodx.orchestration.dispatch.business_dag_allocation_mixin import BusinessDagAllocationMixin

from synodx.orchestration.dispatch import (
    business_dag_helpers as _business_dag_helpers,
    business_dag_allocation_mixin as _business_dag_allocation_mixin,
)
from synodx.runtime.facade_bridge import install_facade_bridge


class BusinessDagOrchestrator(BusinessDagAllocationMixin):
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
            ordered_stages, heft_ranks = order_ready_stages_heft(self._stages)
            for sid, d in ordered_stages:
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
                    entry = self._dispatch_stage(sid, d, alloc, raw_limits, role, routing)
                    entry["heft_upward_rank"] = heft_ranks[sid]["upward_rank"]
                    dispatched.append(entry)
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

    def critical_path_ranks(self) -> dict[str, dict]:
        """Return current HEFT bottom-level critical-path ranks per stage."""
        with self._lock:
            return compute_heft_upward_ranks(self._stages)

    def failover_audit_quorum(self, stage_id: str, candidates: list[dict], *, now_ts: int, max_credit_multiplier: float = 0.85) -> dict:
        with self._lock:
            d = self._stages.get(stage_id)
            if d is None:
                raise OrchestrationError("unknown_stage")
            ev = d["quorum"].evaluate()
            existing = {s: v for s, v in ev["counted_votes"].items() if v.get("verdict") == "PASS"}
            tainted = d["tainted"]
            return select_audit_quorum(candidates, tainted_origins=tainted, existing_counted_votes=existing, now_ts=now_ts, max_credit_multiplier=max_credit_multiplier, audit_seats=self.audit_seats)


install_facade_bridge(__name__, (_business_dag_helpers, _business_dag_allocation_mixin))
