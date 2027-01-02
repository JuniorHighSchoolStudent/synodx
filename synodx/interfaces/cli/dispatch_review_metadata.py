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
    if level in ("routine", "milestone"):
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


def _working_tree_context(args):
    from copy import copy
    from synodx.interfaces.cli.dispatch_cmd_audit_preflight import _audit_author_context
    from synodx.interfaces.cli.dispatch_cmd_plan_draft import _config_view_for_args, _dispatch_root
    if (getattr(args, 'plan_draft', False)
            or getattr(args, 'audit_exec_seat', None) is not None
            or getattr(args, 'advisory_bridge_raw', None) is not None
            or getattr(args, 'ephemeral_worktree', False)):
        raise ValueError('conflicting_working_tree_audit_flags')
    run_base = copy(args)
    if (not getattr(run_base, '_audit_purpose_explicit', False)
            and getattr(run_base, 'audit_purpose', 'general') in (None, 'general')):
        run_base.audit_purpose = 'diff_review'
    root = _dispatch_root(run_base)
    config_view = _config_view_for_args(root, run_base)
    authors = sorted(_audit_author_context(run_base)['effective_tainted'])
    if not authors:
        raise ValueError('audit_author_family_required')
    return root, run_base, config_view, authors


def bind_tree_policy(root, args, effective, paths):
    if getattr(args, "_review_scope_explicit", False):
        args._declared_scope = getattr(args, "review_scope", None)
    if getattr(args, "review_metadata", None) is not None:
        route = review_route(root, args, effective, paths, trait=getattr(args, "task_trait", None))
        if route["ok"]:
            args.review_scope = route["review_scope"]
            args.wp_id = route["review_metadata"]["wp_id"]
            args.slice_id = getattr(args, "slice_id", None) or route["review_metadata"]["stage_id"]
        return route
    from synodx.orchestration.plan_review.review_trigger import HIGH_RISK_TRAITS
    if review_cost_policy(effective) and str(getattr(args, "task_trait", "")).lower() in HIGH_RISK_TRAITS:
        args.review_scope = "major"
        return None
    if review_cost_policy(effective) and getattr(args, "review_scope", None) == "milestone":
        # A label supplied by an unbound caller is not proof of a milestone.
        scope = resolve_effective_review_scope(
            effective, requested_scope="routine", raw_write_set=paths, core_gate_files=CORE_GATE_FILES,
            project_root=root, allow_working_tree_metric_sync=True)
        if scope["effective_scope"] == "routine":
            args.review_scope = "routine"
    # The CLI and MCP default is not a request for major review.
    if getattr(args, "_review_scope_explicit", None) is False and getattr(args, "review_scope", None) == "major":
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
            from synodx.storage.analytics.analytics_task_cost import resolve_plan_explicit_task_id
            original = parent_anchor(root, plan_ns.plan_id)
            if not original.get("base_commit"):
                return {"code": "parent_plan_missing", "wp_id": wp["wp_id"]}
            bound_tid = (
                getattr(base_args, "task_id", None) or spec.get("task_id")
                or resolve_plan_explicit_task_id(root, plan_ns.plan_id) or plan_ns.plan_id
            )
            wp["review_metadata"] = dict(
                kind="implementation", task_id=bound_tid, wp_id=wp["wp_id"],
                stage_id=getattr(base_args, "slice_id", None) or spec.get("stage_id") or wp["wp_id"],
                parent_plan_id=plan_ns.plan_id, parent_plan_sha256=plan_ns.plan_anchor_digest,
                base_commit=original["base_commit"])
            if isinstance(spec, dict) and not spec.get("task_id"):
                spec["task_id"] = bound_tid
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

def review_cost_policy(effective):
    from synodx.policy.plan_review.plan_shortage import COST_GUARDED_TIER_POLICIES
    policy = effective.get("routine_package_review_policy") or {}
    return policy.get("enabled") is True and (
        policy.get("prevent_routine_s1_spillover") is True
        or policy.get("l1_tier_policy") in COST_GUARDED_TIER_POLICIES
        or policy.get("l1_allow_paid") is False
    )


def _local_docs(paths, scope):
    """Never exempt a protected path. HTML/SVG count only with live metric evidence."""
    exempt = set(scope.get("metric_sync_exempt_paths") or ())
    return bool(paths) and all(p in exempt or p in ("README.md", "CHANGELOG.md", ".synodx/doc-code-bindings.json")
                               or (p.startswith("docs/") and p.endswith(".md")) for p in paths)


def audit_disposition(args, effective, paths, scope, route):
    """No model invocation occurs before the local, ordinary and integration paths diverge."""
    if not review_cost_policy(effective):
        return "standard"
    major = scope["effective_scope"] == "major"
    if major:
        declared = getattr(args, "_declared_scope", None)
        if route or declared == "major":
            return "integration"
        return "integration_required"
    if not route and not getattr(args, "audit_roles", None) and _local_docs(paths, scope):
        return "local_docs"
    return "ordinary"


def _local_doc_result(root, anchor):
    from synodx.interfaces.governance.verification_helpers import run_repository_doc_audit
    from synodx.orchestration.dispatch.working_tree_diff import compute_working_tree_anchor
    report = run_repository_doc_audit(root)
    stable = compute_working_tree_anchor(root, anchor["write_set"]) == anchor
    ok = stable and report.get("aligned") is True and not report.get("skipped_by_soft_plugin")
    return dict(schema="local-verification/1", review_level="L0", status="verified" if ok else "hold",
                code="docs_verified" if ok else "docs_unverified", ok=ok, working_tree_anchor=anchor,
                formal_quorum_satisfied=False, seats=[], process_spawned=False), 0 if ok else 1


def _budget_hold(code, **extra):
    return dict(status="hold", ok=False, code=code, seats=[], process_spawned=False,
                formal_quorum_satisfied=False, **extra), 1


def review_candidate_key(root, effective, anchor, scope):
    from synodx.policy.config.layered_config_manager import compute_effective_governance_policy_digest
    from synodx.storage.ledgers.store_locked_json import canonical_digest
    policy = compute_effective_governance_policy_digest(effective)
    return canonical_digest([str(root.resolve()), policy, anchor["working_tree_sha256"], scope["effective_scope"]])


def _reuse_review(root, effective, anchor, record, binding, receipt):
    from synodx.orchestration.sessions.handshake_evidence_verifier import verify_review_receipt_file
    from synodx.storage.ledgers.store_locked_json import canonical_digest
    if record.get("binding") != binding:
        return _budget_hold("review_candidate_already_submitted", original_run=record.get("run_id"))
    original = json.loads(receipt.read_bytes())
    if (canonical_digest(original) != record["result"] or original.get("working_tree_anchor") != anchor
            or original.get("run_id") != record.get("run_id")):
        return _budget_hold("review_cache_mismatch")
    if original.get("status") not in ("passed", "changes_requested"):
        return _budget_hold("review_outcome_unverified", original_run=record.get("run_id"))
    try:
        proof = verify_review_receipt_file(root, effective, str(receipt), anchor["write_set"])
    except (ValueError, RuntimeError, OSError):
        return _budget_hold("review_evidence_unverified", original_run=record.get("run_id"))
    if proof.get("all_passed") is not (original["status"] == "passed"):
        return _budget_hold("review_evidence_mismatch")
    return original, 0 if proof["all_passed"] else 2


def _local_package(root, anchor):
    import subprocess
    from synodx.orchestration.dispatch.working_tree_diff import compute_working_tree_anchor
    paths = anchor["write_set"]
    check = subprocess.run(["git", "-C", str(root), "--literal-pathspecs", "diff", "--check", "HEAD", "--",
                            *paths], capture_output=True)
    try:
        for name in paths:
            path = root / name
            if name.endswith(".py") and path.is_file():
                compile(path.read_bytes(), name, "exec")
    except (SyntaxError, OSError, ValueError):
        return _budget_hold("package_local_check_failed")
    if compute_working_tree_anchor(root, paths) != anchor:
        return _budget_hold("package_anchor_drift")
    if check.returncode:
        return _budget_hold("package_local_check_failed")
    return _budget_hold("stage_review_pending", local_checks="passed", working_tree_anchor=anchor,
                        checked=["diff_check", "python_syntax", "anchor"], dependencies_verified=False)


def _reservation(root, args, effective, authors, anchor, scope, route, prompt, index, receipt, run):
    import uuid
    from synodx.orchestration.dispatch.working_tree_audit import canonical_working_tree_run_dir
    from synodx.storage.ledgers.store_locked_json import atomic_write_json, canonical_digest
    bound = {name: getattr(args, name, None) for name in (
        "audit_roles", "audit_purpose", "wp_id", "slice_id", "require_readonly_repo",
        "require_sensitive_read_isolation", "context_mode", "exclude_family", "formal_seat_family",
        "max_credit_multiplier", "task_trait", "review_metadata", "author_receipt", "inline_file")}
    binding = canonical_digest([prompt, sorted(authors), scope, route, json.dumps(bound, default=str, sort_keys=True)])
    retries = 0
    try:
        if index.exists():
            record = json.loads(index.read_bytes())
            if record["state"] == "running":
                # The lock was released by the prior writer. A run directory implies possible execution.
                if canonical_working_tree_run_dir(root, record["wp_id"], run_id=record["run_id"]).exists():
                    return _budget_hold("review_interrupted", original_run=record["run_id"])
            elif record["state"] == "outside_drift" and record["binding"] == binding:
                retries = 1
            elif record["state"] == "closed":
                return _reuse_review(root, effective, anchor, record, binding, receipt)
            elif record["state"] != "unstarted":
                return _budget_hold("review_reservation_invalid")
    except (KeyError, OSError, ValueError, TypeError, AttributeError):
        return _budget_hold("review_cache_mismatch")
    delta = None
    if route and scope["effective_scope"] == "major":
        from synodx.orchestration.pipeline.frontier_review import task_revision_context
        try:
            delta = task_revision_context(root, effective, route["review_metadata"], anchor, authors)
        except (KeyError, TypeError, ValueError, RuntimeError, OSError):
            return _budget_hold("incremental_evidence_required")
    args._reserved_run_id = uuid.uuid4().hex
    wp_id = str(getattr(args, "wp_id", None) or "").strip() or "WT-" + args._reserved_run_id[:12]
    atomic_write_json(index, dict(state="running", binding=binding, wp_id=wp_id, run_id=args._reserved_run_id))
    result, code = run(delta) if delta else run()
    rows = result.get("seats") or []
    state = "closed"
    if rows and all(row.get("process_spawned") is False for row in rows):
        state = "unstarted"
    elif not retries and result.get("drift_reason") == "outside_write_set_changed":
        state = "outside_drift"
    if state != "unstarted":
        atomic_write_json(receipt, result)
    atomic_write_json(index, dict(state=state, binding=binding, run_id=result.get("run_id"),
                                 result=canonical_digest(result)))
    return result, code


def run_budgeted_review(root, args, effective, authors, anchor, scope, route, prompt, run):
    """Serialize matching candidates without serializing different write sets."""
    from synodx.runtime.paths import reject_reparse_chain, resolve_project_runtime_dir, win_long_path
    from synodx.storage.ledgers.store_locked_json import locked_file
    disposition = audit_disposition(args, effective, anchor["write_set"], scope, route)
    if disposition == "standard":
        return run()
    if disposition == "local_docs":
        return _local_doc_result(root, anchor)
    if disposition == "integration_required":
        return _budget_hold("aggregate_review_required", reason=scope.get("escalation_reason"))
    if route is not None:
        meta = route.get("review_metadata") if isinstance(route, Mapping) else None
        if not isinstance(meta, Mapping) or not all(meta.get(k) for k in ("task_id", "stage_id", "wp_id", "kind")):
            return _budget_hold("review_metadata_required")
    if disposition == "ordinary" and not route and not getattr(args, "audit_roles", None):
        if scope.get("routine_code_review_mode") == "formal":
            return _local_package(root, anchor)
    args._stage_review = bool(route and route.get("review_metadata", {}).get("kind") == "milestone")
    key = review_candidate_key(root, effective, anchor, scope)
    directory = resolve_project_runtime_dir(root) / "self-host-audits" / ".requests"
    if route:
        from synodx.storage.ledgers.store_locked_json import canonical_digest
        meta = route["review_metadata"]
        key = canonical_digest([meta["task_id"], meta["wp_id"], meta["stage_id"], key])
    index = Path(win_long_path(directory / (key + ".json")))
    receipt = Path(win_long_path(directory / (key + ".receipt")))
    for path in (index, receipt, index.with_name(index.name + ".lock")):
        reject_reparse_chain(path)
    index.parent.mkdir(parents=True, exist_ok=True)

    class Busy(RuntimeError):
        pass

    try:
        with locked_file(index, timeout_sec=0, lock_error_factory=Busy):
            return _reservation(root, args, effective, authors, anchor, scope, route, prompt, index, receipt, run)
    except Busy:
        return _budget_hold("review_in_progress")
