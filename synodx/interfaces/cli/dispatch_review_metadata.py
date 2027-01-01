"""Bind a scheduled implementation or aggregate review to its authoritative parent."""
from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
from types import SimpleNamespace

from synodx.interfaces.governance.verification_helpers import CORE_GATE_FILES
from synodx.orchestration.plan_review.review_trigger import FIELDS, WORK_KINDS, route_work, parent_anchor
from synodx.policy.plan_review.routine_review_scope_policy import (
    resolve_effective_review_scope, resolve_minimum_required_review_scope,
)
from synodx.policy.plan_review.working_tree_quorum_rules import is_single_reviewer_scope_eligible


def parse_review_metadata(value):
    data = json.loads(value)
    if not isinstance(data, dict):
        raise ValueError("invalid_review_metadata")
    return data


def review_metadata_schema():
    fields = {key: {"type": "string"} for key in FIELDS}
    fields["kind"]["enum"] = list(WORK_KINDS)
    fields["risk_flags"] = {"type": "array", "items": {"type": "string"}}
    return {"type": "object", "properties": fields, "required": ["kind"], "additionalProperties": False}


def review_route(root, args, effective, paths, *, trait=None, metadata=None, wp_id=None):
    explicit = getattr(args, "_review_scope_explicit", False)
    return route_work(
        Path(root), effective, getattr(args, "review_metadata", None) if metadata is None else metadata,
        paths, core_gate_files=CORE_GATE_FILES, requested_scope=getattr(args, "review_scope", None) if explicit else None,
        task_trait=trait, wp_id=wp_id or getattr(args, "wp_id", None),
        parent_id=getattr(args, "plan_id", None), anchor_digest=getattr(args, "plan_anchor_digest", None),
    )


def bind_package_policy(args, receipt, route, effective, paths, view):
    """Keep execution capability independent from audit scope and its candidate floors."""
    level = route["review_scope"]
    receipt["review_route"] = route
    args.review_scope = level
    scope = resolve_effective_review_scope(effective, requested_scope=level, raw_write_set=paths,
                                           core_gate_files=CORE_GATE_FILES)
    if scope["effective_scope"] != level:
        raise ValueError("review_scope_changed")
    if getattr(args, "audit_roles", None) is not None:
        raise ValueError("explicit_audit_roles_conflict_with_scheduled_work")
    selection = dict(view["selection_policy"], audit_role_min_tiers=scope["effective_audit_role_min_tiers"])
    if level == "routine":
        selection.update(ranking_preference="cost_first", cost_balance_mode="cost_first")
    if scope.get("code_min_formal_seats") == 0:
        roles = ()
        receipt["quorum"] = {"origin": "advisory_only", "roles": [], "reviewers": 0, "supervisors": 0}
    elif is_single_reviewer_scope_eligible(effective, scope):
        roles = ("REVIEW-1",)
        receipt["quorum"] = {"origin": "stage_policy", "roles": list(roles),
                             "reviewers": 1, "supervisors": 0}
    else:
        roles = tuple(receipt["quorum"]["roles"])
    return dict(view, selection_policy=selection), roles, receipt["quorum"]


def require_bound_wave(root, args, pid, paths):
    if not pid:
        return None
    from synodx.orchestration.plan_review.review_trigger import inherits_children
    from synodx.orchestration.dispatch.wave_worktree_integrator import is_active_scheduler_lease_covering
    if not inherits_children(parent_anchor(root, pid)):
        return None
    lease = getattr(args, "_parent_scheduler_lease_id", None)
    if not getattr(args, "review_metadata", None) or not is_active_scheduler_lease_covering(root, lease, paths):
        return {"code": "inherited_plan_requires_bound_wave"}
    return None


def bind_tree_policy(root, args, effective, paths):
    if getattr(args, "review_metadata", None) is not None:
        route = review_route(root, args, effective, paths, trait=getattr(args, "task_trait", None))
        if route["ok"]:
            args.review_scope = route["review_scope"]
            args.wp_id = route["review_metadata"]["wp_id"]
            args.slice_id = getattr(args, "slice_id", None) or route["review_metadata"]["stage_id"]
        return route
    # The CLI and MCP default is not a request for major review.
    if getattr(args, "_review_scope_explicit", None) is False and getattr(args, "review_scope", None) == "major":
        from synodx.orchestration.plan_review.review_trigger import HIGH_RISK_TRAITS
        if str(getattr(args, "task_trait", "")).strip().lower() not in HIGH_RISK_TRAITS:
            scope = resolve_minimum_required_review_scope(
                effective, paths, project_root=root, core_gate_files=CORE_GATE_FILES)
            args.review_scope = scope["effective_scope"]
    return None


def preflight_bound_wave(root, args, effective, wp):
    """Validate the stage metadata before worktree creation, with no probes or votes."""
    meta = wp.get("review_metadata")
    if meta is None:
        return None
    if not isinstance(meta, Mapping) or meta.get("kind") != "implementation":
        return {"code": "implementation_metadata_required", "wp_id": wp["wp_id"]}
    decision = review_route(root, args, effective, wp["declared_write_set"], metadata=meta, wp_id=wp["wp_id"])
    if not decision["ok"]:
        return dict(decision, wp_id=wp["wp_id"])
    wp["review_route"] = decision
    return None


def preflight_wave(root: Path, base_args, spec: Mapping, effective: Mapping) -> dict | None:
    from synodx.interfaces.cli.dispatch_working_tree_scope import verify_ordinary_dispatch_plan_approval
    plan_ns = SimpleNamespace(
        plan_approval_receipt=getattr(base_args, "plan_approval_receipt", None) or spec["plan_approval_receipt"],
        plan_id=getattr(base_args, "plan_id", None) or spec["plan_id"],
        plan_anchor_digest=getattr(base_args, "plan_anchor_digest", None) or spec["plan_anchor_digest"],
        review_scope=getattr(base_args, "review_scope", "major"),
        _review_scope_explicit=bool(getattr(base_args, "_review_scope_explicit", False)),
        plan_ledger_path=getattr(base_args, "plan_ledger_path", None),
    )
    if getattr(base_args, "review_metadata", None) is not None:
        return {"code": "wave_requires_per_wp_metadata"}
    for field in ("plan_id", "plan_anchor_digest"):
        if spec.get(field) and spec[field] != getattr(plan_ns, field):
            return {"code": "metadata_binding_mismatch", "field": field}
    if plan_ns.plan_approval_receipt and not (plan_ns.plan_id and plan_ns.plan_anchor_digest):
        first = spec["work_packages"][0]
        pid, digest, hold = verify_ordinary_dispatch_plan_approval(
            root, plan_ns, effective, first["declared_write_set"])
        if hold is not None:
            return dict(hold, wp_id=first["wp_id"])
        plan_ns.plan_id, plan_ns.plan_anchor_digest = pid, digest
    for wp in spec["work_packages"]:
        if wp.get("review_metadata") is None and plan_ns.plan_id and plan_ns.plan_anchor_digest:
            original = parent_anchor(root, plan_ns.plan_id)
            if not original.get("base_commit"):
                return {"code": "parent_plan_missing", "wp_id": wp["wp_id"]}
            wp["review_metadata"] = dict(
                kind="implementation", task_id=plan_ns.plan_id, wp_id=wp["wp_id"],
                stage_id=getattr(base_args, "slice_id", None) or wp["wp_id"],
                parent_plan_id=plan_ns.plan_id, parent_plan_sha256=plan_ns.plan_anchor_digest,
                base_commit=original["base_commit"])
        plan_ns.review_metadata = wp.get("review_metadata")
        if failure := preflight_bound_wave(root, plan_ns, effective, wp):
            return failure
        route = wp.get("review_route")
        if route:
            parent = route["review_metadata"]
            plan_ns.plan_id = parent["parent_plan_id"]
            plan_ns.plan_anchor_digest = parent["parent_plan_sha256"]
            spec["plan_id"] = plan_ns.plan_id
            spec["plan_anchor_digest"] = plan_ns.plan_anchor_digest
        _pid, _dig, hold = verify_ordinary_dispatch_plan_approval(root, plan_ns, effective, wp["declared_write_set"])
        if _dig and isinstance(spec, dict):
            spec["plan_anchor_digest"] = _dig
        if hold is not None:
            return {**hold, "wp_id": wp["wp_id"]}
    return None
