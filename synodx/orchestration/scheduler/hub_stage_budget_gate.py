"""Layer 4: UnifiedSchedulerHub stage admission, plan ownership verification, and persistent budget reservation."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from synodx.orchestration.plan_review.review_trigger import parent_anchor, plan_owner_task_id, route_work
from synodx.orchestration.scheduler.feature_lifecycle import read_feature
from synodx.orchestration.scheduler.owner_intent_gateway import is_project_dispatch_paused
from synodx.policy.lifecycle.stage_review_budget import evaluate_stage_budget
from synodx.storage.ledgers.store_stage_budget_ledger import (
    merge_persisted_stage_totals,
    reserve_stage_budget_entry,
    settle_stage_budget_entry,
)


def verify_hub_feature_stage_context(hub, project_root, *, task_id: str, paths, state, policy) -> tuple[dict | None, tuple[Path, dict] | None]:
    """Validate project ownership, pause switches, feature binding, and approved parent plan."""
    try:
        project = hub._project_by_root(project_root) if project_root is not None else None
    except (OSError, TypeError, ValueError):
        project = None
    if project is None:
        return {"decision": "hold", "reason": "project_not_managed"}, None
    root = project.root
    if is_project_dispatch_paused(root, state_dir=hub._state_dir):
        return {"decision": "hold", "reason": "project_dispatch_paused"}, None
    read = read_feature(root, task_id=task_id)
    if not read.get("ok"):
        return {"decision": "hold", "reason": str(read.get("code") or "feature_unavailable")}, None
    snapshot = read.get("snapshot")
    if not isinstance(snapshot, dict):
        return {"decision": "hold", "reason": "feature_corrupt"}, None
    if snapshot.get("state") != "plan_bound":
        reason = "feature_paused" if snapshot.get("state") == "paused" else "feature_not_plan_bound"
        return {"decision": "hold", "reason": reason}, None
    plan = snapshot.get("plan")
    if not isinstance(plan, dict) or not isinstance(plan.get("plan_sha256"), str):
        return {"decision": "hold", "reason": "feature_plan_missing"}, None
    plan_id, plan_sha256 = plan.get("plan_id"), plan["plan_sha256"]
    if not isinstance(plan_id, str) or task_id != plan_owner_task_id(root, plan_id):
        return {"decision": "hold", "reason": "task_plan_mismatch"}, None
    revision = snapshot.get("revision")
    if not isinstance(state, Mapping) or state.get("version") != revision:
        return {"decision": "hold", "reason": "state_version_mismatch"}, None
    if not isinstance(policy, Mapping) or policy.get("version") != revision:
        return {"decision": "hold", "reason": "policy_version_mismatch"}, None
    if state.get("scope") != project.project_id or policy.get("scope") != project.project_id:
        return {"decision": "hold", "reason": "project_scope_mismatch"}, None
    try:
        anchor = parent_anchor(root, plan_id)
    except (OSError, ValueError, RuntimeError):
        return {"decision": "hold", "reason": "parent_plan_unverifiable"}, None
    if not isinstance(anchor, dict) or anchor.get("plan_sha256") != plan_sha256 or not anchor.get("base_commit"):
        return {"decision": "hold", "reason": "parent_anchor_mismatch"}, None
    effective = hub._effective(project.project_id)
    if effective is None:
        return {"decision": "hold", "reason": "config_unavailable"}, None
    metadata = {
        "kind": "implementation",
        "task_id": task_id,
        "stage_id": state.get("stage"),
        "wp_id": task_id,
        "parent_plan_id": plan_id,
        "parent_plan_sha256": plan_sha256,
        "base_commit": anchor["base_commit"],
    }
    try:
        routed = route_work(root, effective, metadata, paths, parent_id=plan_id, anchor_digest=plan_sha256)
    except (OSError, ValueError, RuntimeError):
        return {"decision": "hold", "reason": "parent_plan_unverifiable"}, None
    if not routed.get("ok"):
        return {"decision": "hold", "reason": str(routed.get("reason") or routed.get("code") or "parent_plan_not_approved")}, None
    merged = merge_persisted_stage_totals(root, task_id=task_id, state=state)
    return None, (root, dict(merged, plan_approved=True))


def evaluate_hub_feature_stage(hub, project_root, *, task_id: str, paths, state, policy, action: str) -> dict:
    hold, verified = verify_hub_feature_stage_context(
        hub, project_root, task_id=task_id, paths=paths, state=state, policy=policy,
    )
    if hold is not None:
        return hold
    assert verified is not None
    _root, approved_state = verified
    return evaluate_stage_budget(approved_state, policy, action=action)


def reserve_hub_feature_stage_budget(
    hub,
    project_root,
    *,
    task_id: str,
    reservation_id: str,
    paths,
    state,
    policy,
    action: str,
    cost_delta: int = 0,
    time_delta: int = 0,
    count_delta: int = 1,
) -> dict:
    hold, verified = verify_hub_feature_stage_context(
        hub, project_root, task_id=task_id, paths=paths, state=state, policy=policy,
    )
    if hold is not None:
        return {"ok": False, **hold}
    assert verified is not None
    root, approved_state = verified
    return reserve_stage_budget_entry(
        root, task_id=task_id, reservation_id=reservation_id, action=action,
        state=approved_state, policy=policy, cost_delta=cost_delta,
        time_delta=time_delta, count_delta=count_delta,
    )


def settle_hub_feature_stage_budget(
    hub,
    project_root,
    *,
    task_id: str,
    stage: str,
    reservation_id: str,
    outcome: str,
    cost_actual: int = 0,
    time_actual: int = 0,
    count_actual: int = 1,
) -> dict:
    try:
        project = hub._project_by_root(project_root) if project_root is not None else None
    except (OSError, TypeError, ValueError):
        project = None
    if project is None:
        return {"ok": False, "reason": "project_not_managed"}
    return settle_stage_budget_entry(
        project.root, task_id=task_id, stage=stage, reservation_id=reservation_id,
        outcome=outcome, cost_actual=cost_actual, time_actual=time_actual, count_actual=count_actual,
    )
