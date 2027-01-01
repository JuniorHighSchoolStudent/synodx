"""Bind an opt-in parent plan to one idempotent wave, revalidating before publication."""
from __future__ import annotations

import inspect
from typing import Callable
from pathlib import Path

from synodx.interfaces.cli.dispatch_review_metadata import review_route
from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError
from synodx.orchestration.dispatch.working_tree_diff import resolve_head_commit
from synodx.orchestration.plan_review.review_trigger import parent_anchor, inherits_children
from synodx.orchestration.scheduler.feature_handoff import WaveHandoff
from synodx.policy.config.layered_config_manager import (
    compute_effective_governance_policy_digest, load_effective_config,
)
from synodx.storage.ledgers.store_locked_json import canonical_digest


def _accepts_pre_harvest_check(fn: Callable) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return True
    return "pre_harvest_check" in params or any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


def prepare_handoff(root, args, spec, effective, read_task):
    if not spec.get("plan_id"):
        return None
    anchor = parent_anchor(root, spec["plan_id"])
    if not inherits_children(anchor):
        return None
    return ApprovedWave(root, args, spec, effective, read_task)


class ApprovedWave:
    """Lifecycle hooks run under the real scheduler lease. No executor is called here."""

    def __init__(self, root, args, spec, effective, read_task):
        self.root, self.args = Path(root), args
        self.packages = sorted(spec["work_packages"], key=lambda item: item["wp_id"])
        self.head = resolve_head_commit(self.root)
        self.policy = compute_effective_governance_policy_digest(effective)
        self.lease = None
        self._pin_tasks(read_task)
        rows = [wp["review_route"] for wp in self.packages]
        stages = {r["review_metadata"]["stage_id"] for r in rows}
        tasks = {r["review_metadata"]["task_id"] for r in rows}
        stage = getattr(args, "slice_id", None)
        if not stage or stages != {stage} or len(tasks) != 1:
            raise DispatchProfileError("wave_stage_identity_required")
        self._validate(effective)
        self.grant = parent_anchor(root, spec["plan_id"]).get("module_grant")
        identity = dict(project=effective["project_id"], parent=spec["plan_id"])
        if self.grant:
            identity["grant"] = canonical_digest(self.grant)
            if any(row["lineage"].get("module_grant_digest") != identity["grant"] for row in rows):
                raise DispatchProfileError("wave_module_grant_drift")
        if not self.grant or self.grant["usage_scope"] != "single_integration":
            identity["stage"] = stage
        key = canonical_digest(identity)
        payload = canonical_digest(dict(wps=self.packages, policy=self.policy, head=self.head))
        self.guard = WaveHandoff(self.root, wave_key=key, payload_digest=payload, paths=spec["union_write_set"])

    def _pin_tasks(self, read_task):
        for wp in self.packages:
            if not wp.get("review_route"):
                raise DispatchProfileError("wave_parent_binding_required")
            if wp.get("task_file") is not None:
                wp["task_markdown"] = read_task(wp["task_file"], "invalid_wave_task_file")
                wp["task_file"] = None

    def _validate(self, effective):
        if compute_effective_governance_policy_digest(effective) != self.policy:
            raise DispatchProfileError("wave_parent_policy_changed")
        for wp in self.packages:
            decision = review_route(self.root, self.args, effective, wp["declared_write_set"],
                                    metadata=wp["review_metadata"], wp_id=wp["wp_id"])
            if (not decision["ok"] or decision.get("action") != "dispatch"
                    or decision["execution_head"] != self.head
                    or decision["routing_digest"] != wp["review_route"]["routing_digest"]):
                raise DispatchProfileError("wave_parent_binding_changed")

    def _refresh(self):
        cfg = load_effective_config(
            self.root, global_config_path=getattr(self.args, "global_config_path", None),
            project_config_path=getattr(self.args, "policy", None))["effective"]
        self._validate(cfg)

    def bind(self, lease_id):
        self._refresh()
        for outcome in (self.guard.reserve, lambda: self.guard.bind(lease_id)):
            result = outcome()
            if result.get("ok") is not True:
                raise DispatchProfileError(result.get("code") or "handoff_hold")
        self.lease = lease_id

    def validate_deletions(self, deleted):
        if self.grant and deleted:
            from synodx.orchestration.plan_review.module_authorization import check_paths
            try:
                check_paths(self.root, self.grant, deleted, deletes=deleted)
            except ValueError as exc:
                raise DispatchProfileError(str(exc)) from exc

    def publish(self, write):
        def checked_write():
            self._refresh()
            return write()
        from synodx.orchestration.plan_review.module_authorization import publication_lock
        if self.grant:
            with publication_lock(self.root):
                return self.guard.publish(checked_write)
        return self.guard.publish(checked_write)
