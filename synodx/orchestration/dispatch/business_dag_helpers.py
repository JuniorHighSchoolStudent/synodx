"""Extracted submodule ``business_dag_helpers`` from ``business_dag_orchestrator.py``."""

from __future__ import annotations

import math
from collections.abc import Mapping
from synodx.policy.allocator.capability_discovery_allocator import ROLE_RANK
from synodx.storage.fencing.disjoint_writeset_claims import (
    ClaimConflictError,
    normalize_writeset,
    resolve_worktree_root,
)
from synodx.orchestration.pipeline.stage_contracts import validate_stage_contracts
from synodx.policy.routing.user_selection_policy import (
    DEFAULT_TRAIT_MIN_EXEC_RANKS as TRAIT_TO_MIN_RANK,
)


ALL_EXEC_ROLES = tuple(ROLE_RANK)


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


def _stage_weight(spec: Mapping, min_rank: int) -> float:
    raw = spec.get("estimated_duration_sec")
    if raw is None:
        raw = spec.get("stage_weight")
    if raw is None:
        return float(min_rank)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise OrchestrationError("invalid_stage_spec_field")
    val = float(raw)
    if not math.isfinite(val) or val <= 0.0:
        raise OrchestrationError("invalid_stage_spec_field")
    return val


def _build_descriptor(sid, stage, spec, stage_ids, decl_index: int = 0):
    exec_role, eligible, min_rank = _role_constraints(spec)
    weight = _stage_weight(spec, min_rank)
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
            "min_exec_rank": min_rank, "stage_weight": weight, "decl_index": decl_index,
            "task_trait": spec.get("task_trait"), "write_set": write_set,
            "worktree_id": worktree_id, "input_digest": input_digest,
            "policy_digest": policy_digest, "worktree_root": worktree_root,
            "decision_gate_required": bool(spec.get("decision_gate_required", False)),
            "depends_on": stage_deps}


def compute_heft_upward_ranks(stages: Mapping[str, Mapping]) -> dict[str, dict]:
    """Compute HEFT bottom-level upward ranks across unaccepted DAG stages."""
    dependents: dict[str, list[str]] = {sid: [] for sid in stages}
    for sid, desc in stages.items():
        if desc.get("status") == "accepted":
            continue
        for dep in desc.get("depends_on") or ():
            if dep in dependents:
                dependents[dep].append(sid)
    memo: dict[str, float] = {}
    visiting: set[str] = set()

    def _rank_u(sid: str) -> float:
        if sid in memo:
            return memo[sid]
        desc = stages[sid]
        if desc.get("status") == "accepted" or sid in visiting:
            return 0.0
        visiting.add(sid)
        weight = float(desc.get("stage_weight") or desc.get("min_exec_rank") or 1.0)
        succ_max = max((_rank_u(ch) for ch in dependents.get(sid, ())), default=0.0)
        visiting.discard(sid)
        memo[sid] = round(weight + succ_max, 6)
        return memo[sid]

    return {
        sid: {
            "upward_rank": _rank_u(sid),
            "out_degree": len(dependents.get(sid, ())),
            "decl_index": int(desc.get("decl_index", idx)),
        }
        for idx, (sid, desc) in enumerate(stages.items())
    }


def order_ready_stages_heft(stages: Mapping[str, dict]) -> tuple[list[tuple[str, dict]], dict[str, dict]]:
    """Order stages by descending HEFT critical-path rank, out-degree, then decl_index."""
    ranks = compute_heft_upward_ranks(stages)
    ordered = sorted(
        stages.items(),
        key=lambda pair: (
            -ranks[pair[0]]["upward_rank"],
            -ranks[pair[0]]["out_degree"],
            ranks[pair[0]]["decl_index"],
        ),
    )
    return ordered, ranks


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
    return {
        s["id"]: _build_descriptor(s["id"], s, stage_runtime_specs[s["id"]], stage_ids, idx)
        for idx, s in enumerate(workflow["stages"])
    }
