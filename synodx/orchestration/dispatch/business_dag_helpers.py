"""Extracted submodule ``business_dag_helpers`` from ``business_dag_orchestrator.py``."""

from __future__ import annotations

import math
from synodx.storage.ledgers.store_locked_json import canonical_digest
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


def _require(condition, code):
    if not condition:
        raise ValueError(code)


def _text(value):
    return type(value) is str and 0 < len(value.strip()) <= 8192


def compile_frontier(proposal, request, *, root=None, initial=None):
    """Assign identities server-side and discard future or conflicting work before dispatch."""
    from synodx.orchestration.pipeline.stage_policy import compile_feature_stages
    from synodx.orchestration.plan_review import module_authorization as scope

    _require(type(proposal) is dict and set(proposal) == {"packages"}, "invalid_feature_proposal")
    items = proposal["packages"]
    _require(isinstance(items, list) and len(items) <= request["slots"], "invalid_feature_frontier")
    packages, rejected, proposals = [], [], {}
    fields = {"gap", "task", "paths", "verifier_id"}
    if initial is not None:
        fields.add("metadata")
    gaps = request["observation"]["gaps"]
    stage = "r" + str(request["round"])
    for row in items:
        _require(type(row) is dict and set(row) == fields,
                 "invalid_feature_proposal_fields")
        index = row["gap"]
        _require(type(index) is int and 0 <= index < len(gaps) and _text(row["task"]), "unknown_feature_gap")
        paths = row["paths"]
        if not isinstance(paths, list) or not paths or not all(scope.eligible(request, p) for p in paths):
            beyond = (request.get("modules") and isinstance(paths, list)
                      and any(not scope.covers(request["modules"], p) for p in paths))
            rejected.append("module_scope_exceeded" if beyond else "feature_path_ineligible")
            continue
        if row["verifier_id"] not in request["verifiers"]:
            rejected.append("feature_verifier_not_approved")
            continue
        uid = stage + "-" + canonical_digest([request.get("grant", request["plan_sha256"]), index, sorted(paths)])[:24]
        text = "\n".join([gaps[index], row["task"], "## Exclusive Write Set", *("- `" + p + "`" for p in paths)])
        package = dict(wp_id=uid, task_markdown=text, declared_write_set=paths, verifier_id=row["verifier_id"])
        try:
            compile_feature_stages([dict(id=stage, depends_on=[], packages=packages + [package])])
        except ValueError:
            rejected.append("feature_package_conflict")
            continue
        proposals[uid] = row.get("metadata")
        packages.append(package)
    if not packages:
        return [], rejected
    compiled = compile_feature_stages([dict(id=stage, depends_on=[], packages=packages)])
    bind_package_metadata(compiled, proposals, request, root, initial)
    return compiled, rejected


# A rolling package's read and result fingerprints deliberately exclude the Git revision.
# Git ancestry, the live HEAD and the grant are checked by the dispatch boundary.
def _file_rows(root, paths):
    from synodx.orchestration.dispatch.working_tree_diff import compute_working_tree_anchor
    if not paths:
        return {}
    rows = compute_working_tree_anchor(root, sorted(set(paths)))["files"]
    return {row["path"]: row for row in rows}


def _selected_digest(rows, paths):
    return canonical_digest([rows.get(p, dict(path=p, status="deleted", bytes=0,
                                              mode=None, sha256=None)) for p in sorted(paths)])


def planning_inputs(owner):
    from synodx.orchestration.plan_review import module_authorization as scope
    if not owner.grant:
        return None
    return _file_rows(owner.root, scope.inventory(owner.root, owner.grant["modules"]))


def bind_package_metadata(packages, proposals, request, root, initial):
    """Only the proposal's read set and predecessor IDs are advisory. Bind facts on the server."""
    from synodx.orchestration.plan_review.module_authorization import check_paths
    if initial is None:
        return
    prior = {item["id"]: item for item in request["accepted"]}
    declared = {path.casefold() for wp in packages for path in wp["declared_write_set"]}
    for wp in packages:
        raw = proposals[wp["wp_id"]]
        if not isinstance(raw, dict) or set(raw) != {"read_set", "depends_on"}:
            raise ValueError("package_metadata_required")
        reads, before = raw["read_set"], raw["depends_on"]
        if (not isinstance(reads, list) or not isinstance(before, list)
                or any(not isinstance(p, str) or p not in prior for p in before)
                or len(set(before)) != len(before)):
            raise ValueError("invalid_package_dependencies")
        if reads:
            if list(check_paths(root, request, reads)) != reads:
                raise ValueError("noncanonical_package_input")
        if any(p.casefold() in declared for p in reads):
            raise ValueError("package_read_write_conflict")
        upstream = set(before)
        for key, record in prior.items():
            if {p.casefold() for p in record["paths"]}.intersection(p.casefold() for p in reads):
                upstream.add(key)
        inputs = sorted(reads)
        writes = wp["declared_write_set"]
        check_paths(root, request, writes)
        paths = inputs + writes
        digest = _selected_digest(initial, paths)
        if digest != _selected_digest(_file_rows(root, paths), paths):
            raise ValueError("feature_proposal_stale")
        metadata = dict(schema="package-checkpoint/1", read_set=inputs,
                        read_digest=_selected_digest(initial, inputs), before=digest,
                        depends_on={k: prior[k]["snapshot"] for k in sorted(upstream)},
                        verifier_id=wp["verifier_id"], task_digest=canonical_digest(wp["task_markdown"]))
        wp["metadata"] = metadata
        wp["wp_id"] = wp["stage_id"] + "-" + canonical_digest([wp["wp_id"], metadata])[:24]


def checkpoint_reason(wp, valid, files):
    data = wp.get("metadata")
    if not data:
        return "metadata_missing"
    if data["schema"] != "package-checkpoint/1" or data["verifier_id"] != wp["verifier_id"]:
        return "contract_changed"
    if canonical_digest(wp["task_markdown"]) != data["task_digest"]:
        return "task_changed"
    if any(valid.get(k) != v for k, v in data["depends_on"].items()):
        return "dependency_changed"
    reads = data["read_set"]
    if _selected_digest(files, reads) != data["read_digest"]:
        return "input_changed"
    return None


def checkpoint_evidence(barrier, wp, approved):
    version = approved["revision"]
    target, proof = wp, approved
    if "group_id" in approved:
        from synodx.orchestration.pipeline.frontier_review import group_checkpoint
        target, proof = group_checkpoint(barrier, wp, approved)
    label = f"review-{proof['revision']}"
    if "resolution_digest" in approved:
        label = f"resolution-{version}"
    elif barrier._path(target, label + "-recheck").exists():
        label += "-recheck"
    review = barrier._load(target, label)
    if (review.get("working_tree_anchor") != proof["anchor"]
            or review.get("formal_quorum_satisfied") is not True or review.get("all_passed") is not True
            or review.get("working_tree_drifted") is not False or review.get("status") != "passed"):
        raise ValueError("feature_checkpoint_unverified")
    return dict(review_sha256=canonical_digest(review), output_sha256=canonical_digest(approved["anchor"]["files"]),
                execution_sha256=canonical_digest(barrier._load(wp, f"execution-{version}")),
                package_sha256=canonical_digest(wp), revision=version)


def seal_checkpoints(barrier, row):
    row["checkpoints"] = {wp["wp_id"]: checkpoint_evidence(barrier, wp, barrier._load(wp, "accepted"))
                          for wp in row["packages"]}


def valid_packages(owner):
    """Recompute affected dependency closure in acceptance order, without replacing old evidence."""
    valid, retained = {}, []
    invalid = owner.state.setdefault("invalidated", {})
    # Resolve Git once and read each referenced file once per validation pass.
    active = [wp for row in owner.state["rounds"] if row.get("accepted")
              for wp in row["packages"] if wp["wp_id"] not in invalid and wp.get("metadata")]
    files = _file_rows(owner.root, [p for wp in active
                                    for p in wp["declared_write_set"] + wp["metadata"]["read_set"]])
    for row in owner.state["rounds"]:
        if not row.get("accepted"):
            continue
        for wp in row["packages"]:
            key = wp["wp_id"]
            if key in invalid:
                continue
            proof = owner.barrier._load(wp, "accepted")
            if proof["package"] != wp:
                raise ValueError("feature_checkpoint_binding_changed")
            reason = checkpoint_reason(wp, valid, files)
            if not reason:
                expected = row["checkpoints"][key]
                if checkpoint_evidence(owner.barrier, wp, proof) != expected:
                    raise ValueError("feature_checkpoint_evidence_changed")
                if expected["output_sha256"] != _selected_digest(files, wp["declared_write_set"]):
                    reason = "output_changed"
            if reason:
                invalid[key] = dict(reason=reason, paths=wp["declared_write_set"])
            else:
                valid[key] = canonical_digest(expected)
                retained.append(dict(id=key, paths=wp["declared_write_set"], snapshot=valid[key]))
    owner.state["reusable"] = list(valid)
    return retained


def verify_pending_inputs(owner, packages, *, check_before=False):
    if not owner.grant:
        return
    valid = {item["id"]: item["snapshot"] for item in valid_packages(owner)}
    for wp in packages:
        paths = wp.get("metadata", {}).get("read_set", []) + wp["declared_write_set"]
        files = _file_rows(owner.root, paths)
        if checkpoint_reason(wp, valid, files):
            raise ValueError("pending_package_inputs_changed")
        if check_before and _selected_digest(files, paths) != wp["metadata"]["before"]:
            raise ValueError("pending_package_baseline_changed")
