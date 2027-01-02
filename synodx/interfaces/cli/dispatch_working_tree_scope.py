"""Layer 6: review-scope resolution, authoritative ledger binding, and working-tree quorum checks."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.interfaces.governance.verification_helpers import CORE_GATE_FILES
from synodx.orchestration.plan_review.automated_plan_review_runner import default_plan_review_ledger_path
from synodx.orchestration.plan_review.plan_binding_verifier import _plan_receipt_candidates, _resolve_approved_plan_binding
from synodx.orchestration.plan_review.plan_cross_review_engine import check_plan_approval_gate
from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.policy.plan_review.review_scope_cascade_rules import (
    RoutineReviewScopePolicyError,
    inspect_manifest_write_set,
)
from synodx.policy.plan_review.routine_review_scope_policy import (
    resolve_effective_review_scope,
    resolve_minimum_required_review_scope,
)
from synodx.policy.plan_review.working_tree_quorum_rules import (
    evaluate_working_tree_entry_quorum,
    evaluate_working_tree_result_quorum,
)
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir

from synodx.orchestration.plan_review.review_trigger import HIGH_RISK_TRAITS as _HIGH_RISK_TASK_TRAITS

_MAJOR_TIERS = {"REVIEW": "tier_s1", "SUP": "tier_s1"}


def _plan_hold(reason: str) -> dict:
    return {"code": "blocked_by_plan_review", "reason": reason, "message": reason, "gaps": ["blocked_by_plan_review"]}


def resolve_expected_plan_review_policy(
    effective: Mapping | None,
    raw_write_set: object,
    *,
    task_trait: str | None = None,
    requested_scope: str | None = None,
    project_root: str | Path | None = None,
) -> tuple[str, dict[str, str], bool, int]:
    """Compute minimum required review_scope, per-role tiers, R2 flag, and formal seat floor."""
    trait = str(task_trait or "").strip().lower()
    if requested_scope == "major" or trait in _HIGH_RISK_TASK_TRAITS:
        return "major", dict(_MAJOR_TIERS), True, 2
    if not raw_write_set:
        cfg_mode = (
            str(effective.get("plan_cross_review_mode") or "always")
            if isinstance(effective, Mapping) else "always"
        )
        return "major", dict(_MAJOR_TIERS), (cfg_mode == "always"), 2
    resolved = resolve_minimum_required_review_scope(
        effective,
        raw_write_set,
        requested_scope=requested_scope,
        core_gate_files=CORE_GATE_FILES,
        project_root=project_root,
    )
    require_r2 = resolved["effective_cross_review_mode"] == "always"
    plan_min = int(resolved.get("plan_min_formal_seats", resolved.get("min_formal_seats") or 2))
    return (
        resolved["effective_scope"],
        dict(resolved["effective_audit_role_min_tiers"]),
        require_r2,
        plan_min,
    )


def resolve_expected_plan_review_requirements(
    effective: Mapping | None,
    raw_write_set: object,
    *,
    task_trait: str | None = None,
    requested_scope: str | None = None,
    project_root: str | Path | None = None,
) -> tuple[str, dict[str, str], bool]:
    """Backward-compatible 3-tuple wrapper around resolve_expected_plan_review_policy."""
    scope, tiers, require_r2, _min_seats = resolve_expected_plan_review_policy(
        effective, raw_write_set, task_trait=task_trait,
        requested_scope=requested_scope, project_root=project_root,
    )
    return scope, tiers, require_r2


def resolve_authoritative_plan_ledger_path(
    root: Path,
    *,
    explicit_ledger_path: str | Path | None = None,
) -> Path:
    """Resolve the authoritative project ledger; never guess sibling copies next to a receipt."""
    resolved_root = Path(root).resolve()
    rt_dir = resolve_project_runtime_dir(resolved_root).resolve()
    if explicit_ledger_path is not None and str(explicit_ledger_path).strip():
        cand = Path(str(explicit_ledger_path).strip())
        target = cand if cand.is_absolute() else (resolved_root / cand)
        reject_reparse_chain(target)
        if is_reparse_point(target):
            raise ValueError("plan_ledger_missing_or_unverifiable")
        resolved = target.resolve(strict=False)
        if not (resolved.is_relative_to(resolved_root) or resolved.is_relative_to(rt_dir)):
            raise ValueError("plan_ledger_missing_or_unverifiable")
        return resolved
    return default_plan_review_ledger_path(resolved_root)


def _resolve_confined_receipt_path(root: Path, raw_path: str | Path) -> Path | None:
    resolved_root = Path(root).resolve()
    rt_dir = resolve_project_runtime_dir(resolved_root).resolve()
    cand = Path(str(raw_path).strip())
    target = cand if cand.is_absolute() else (resolved_root / cand)
    try:
        reject_reparse_chain(target)
    except ValueError:
        return None
    if is_reparse_point(target) or not target.is_file():
        return None
    resolved = target.resolve()
    if not (resolved.is_relative_to(resolved_root) or resolved.is_relative_to(rt_dir)):
        return None
    return resolved


def verify_ordinary_dispatch_plan_approval(
    root: Path,
    args,
    effective: Mapping,
    resolved_ws: Sequence[str] | None,
    *,
    task_trait: str | None = None,
) -> tuple[str | None, str | None, dict | None]:
    """Verify plan approval for ordinary dispatch when required or when a receipt is supplied."""
    require_plan = bool(effective.get("require_plan_review"))
    explicit_raw = getattr(args, "plan_approval_receipt", None)
    has_explicit_receipt = explicit_raw is not None and bool(str(explicit_raw).strip())
    bound = getattr(args, "review_metadata", None) is not None
    if not bound and not require_plan and not has_explicit_receipt:
        plan_id, digest = _resolve_approved_plan_binding(root, args)
        return plan_id, digest, None
    if has_explicit_receipt:
        receipt_path = _resolve_confined_receipt_path(root, explicit_raw)
        if receipt_path is None:
            return None, None, _plan_hold("plan_receipt_missing")
    elif bound:
        receipt_path = None  # Check the authoritative ledger directly, never a guessed sibling.
    else:
        candidates, _ = _plan_receipt_candidates(Path(root), args)
        receipt_path = candidates[0] if candidates else None
        if receipt_path is None:
            return None, None, _plan_hold("missing_plan_approval_receipt")
    if not resolved_ws:
        return None, None, _plan_hold("write_set_required_for_plan_approval")
    explicit_scope = (
        getattr(args, "review_scope", None)
        if getattr(args, "_review_scope_explicit", False) else None
    )
    expected_scope, expected_tiers, expected_require_r2, expected_min_seats = resolve_expected_plan_review_policy(
        effective, resolved_ws, task_trait=task_trait, requested_scope=explicit_scope, project_root=root,
    )
    if bound:
        expected_scope, expected_tiers, expected_require_r2, expected_min_seats = "major", dict(_MAJOR_TIERS), True, 2
    try:
        target_ledger = resolve_authoritative_plan_ledger_path(
            root, explicit_ledger_path=getattr(args, "plan_ledger_path", None)
        )
    except ValueError:
        return None, None, _plan_hold("plan_ledger_missing_or_unverifiable")
    gate = check_plan_approval_gate(
        receipt_path=receipt_path,
        ledger_path=target_ledger,
        require_ledger=True,
        plan_id=getattr(args, "plan_id", None),
        expected_plan_sha256=getattr(args, "plan_anchor_digest", None),
        expected_review_scope=expected_scope,
        expected_audit_role_min_tiers=expected_tiers,
        expected_require_r2=expected_require_r2,
        expected_min_formal_seats=expected_min_seats,
        expected_write_set=resolved_ws,
        effective_config=effective,
        project_root=root,
    )
    if gate.get("ok") is not True:
        return None, None, _plan_hold(str(gate.get("reason") or "plan_review_not_approved"))
    return gate["plan_id"], gate["plan_sha256"], None


def _expand_cli_raw_write_set(args, raw_write_set: object) -> object:
    if (getattr(args, "_structured_write_set", False)
            or not isinstance(raw_write_set, (list, tuple))
            or not all(isinstance(x, str) for x in raw_write_set)
            or not any("," in x for x in raw_write_set)):
        return raw_write_set
    expanded: list[str] = []
    for entry in raw_write_set:
        if entry == "":
            return raw_write_set
        for part in entry.split(","):
            if part == "" or part != part.strip():
                return raw_write_set
            expanded.append(part)
    return expanded


def resolve_working_tree_audit_scope(
    args,
    config_view: Mapping,
    *,
    write_set: list[str],
    raw_write_set: object = None,
    project_root: str | Path | None = None,
) -> tuple[object, dict, dict]:
    """Resolve scope on validated write_set and build isolated run_args & scoped config_view."""
    eff = config_view.get("effective")
    requested = getattr(args, "review_scope", None) or "major"
    policy = eff.get("routine_package_review_policy") if isinstance(eff, Mapping) else None
    trait = str(getattr(args, "task_trait", "") or "").strip().lower()
    implicit = (
        getattr(args, "_review_scope_explicit", None) is False
        and isinstance(policy, Mapping) and policy.get("enabled", True) is True
        and getattr(args, "review_metadata", None) is None and trait not in _HIGH_RISK_TASK_TRAITS
    )
    ws_input = _expand_cli_raw_write_set(args, raw_write_set) if raw_write_set is not None else write_set
    scope_res = resolve_minimum_required_review_scope(
        eff, ws_input, requested_scope=(None if implicit else requested),
        core_gate_files=CORE_GATE_FILES, project_root=project_root, allow_working_tree_metric_sync=True,
    )
    if requested == "milestone" and scope_res.get("escalation_reason") == "milestone_policy_disabled":
        raise RoutineReviewScopePolicyError("milestone_policy_disabled")
    run_args = copy.copy(args)
    scoped_sel = dict(config_view.get("selection_policy") or {})
    scoped_eff = dict(config_view.get("effective") or {})
    if scope_res["effective_scope"] in ("routine", "milestone"):
        role_tiers = dict(scope_res["effective_audit_role_min_tiers"])
        run_args._effective_audit_role_min_tiers = role_tiers
        scoped_sel["audit_role_min_tiers"] = role_tiers
        scoped_sel["tier_taxonomy_version"] = CURRENT_TIER_TAXONOMY_VERSION
        if scope_res["effective_scope"] in ("routine", "milestone"):
            scoped_sel["ranking_preference"] = "cost_first"
            scoped_sel["cost_balance_mode"] = "cost_first"
            scoped_eff["ranking_preference"] = "cost_first"
            scoped_eff["cost_balance_mode"] = "cost_first"
        policy = scoped_eff.get("routine_package_review_policy") or {}
        run_args._prevent_routine_s1_spillover = (
            policy.get("prevent_routine_s1_spillover") is True
            and all(tier == "tier_s2" for tier in role_tiers.values())
        )
    else:
        run_args._prevent_routine_s1_spillover = False
        if hasattr(run_args, "_effective_audit_role_min_tiers"):
            delattr(run_args, "_effective_audit_role_min_tiers")
    scoped_view = {**config_view, "effective": scoped_eff, "selection_policy": scoped_sel}
    return run_args, scoped_view, scope_res


def validate_working_tree_entry_quorum(
    config_view: Mapping,
    roles: tuple[str, ...],
    *,
    explicit_roles: bool,
    scope_res: Mapping | None = None,
) -> None:
    """Enforce unified formal seat floor, advisory enablement, and 1R eligibility at entry."""
    _ = explicit_roles
    effective = config_view.get("effective") if isinstance(config_view, Mapping) else {}
    evaluate_working_tree_entry_quorum(effective, roles, scope_res=scope_res)


def validate_working_tree_result_quorum(
    config_view: Mapping,
    seat_rows: Sequence[Mapping],
    authors: Sequence[str],
    *,
    explicit_roles: bool,
    shortage_triggered: bool = False,
    shortage_strategy: str | None = None,
    scope_res: Mapping | None = None,
) -> tuple[bool, list[str], bool]:
    """Validate formal seat count, disjoint families, tiers, and effective per-role quorum."""
    _ = explicit_roles
    effective = config_view.get("effective") if isinstance(config_view, Mapping) else {}
    quorum_ok, distinct_formal, family_collision, _err = evaluate_working_tree_result_quorum(
        effective, seat_rows, authors, scope_res=scope_res,
        shortage_triggered=shortage_triggered, shortage_strategy=shortage_strategy,
    )
    return quorum_ok, distinct_formal, family_collision


def _resolve_audit_write_set_with_raw(args, root: Path) -> tuple[list[str], object]:
    from synodx.interfaces.cli.cli_dispatch_parser import _parse_cli_write_set
    from synodx.interfaces.cli.dispatch_cmd_constants import (
        _extract_packaged_write_set,
        _extract_packaged_write_set_raw,
    )
    from synodx.interfaces.cli.dispatch_cmd_local_targets import _resolve_actual_read_path
    from synodx.orchestration.dispatch.dispatch_prompt import load_task_prompt

    cli_ws = _parse_cli_write_set(args)
    if cli_ws:
        return cli_ws, cli_ws
    prompt_text = load_task_prompt(_resolve_actual_read_path(args.task_file, root))
    raw_ws = _extract_packaged_write_set_raw(prompt_text)
    extracted = _extract_packaged_write_set(prompt_text)
    if not extracted:
        raise ValueError("working_tree_write_set_required")
    return extracted, (raw_ws if raw_ws else extracted)


def _resolve_audit_write_set(args, root: Path) -> list[str]:
    return _resolve_audit_write_set_with_raw(args, root)[0]


def _ensure_matrix_initialized(root: Path, config_view: Mapping) -> bool:
    from synodx.orchestration.projects.project_capability_matrix import sync_project_capability_matrix
    from synodx.storage.ledgers.store_project_capability_matrix import (
        ProjectCapabilityMatrixError, load_project_capability_matrix, resolve_project_matrix_path,
    )

    matrix_path = resolve_project_matrix_path(root)
    doc = load_project_capability_matrix(root) if matrix_path.is_file() else None
    if isinstance(doc, Mapping) and (doc.get("models") or {}):
        return False
    try:
        sync_project_capability_matrix(
            root, effective_config=dict(config_view), allow_live_probe=False,
            use_global_fallbacks=True,
        )
        return True
    except (ProjectCapabilityMatrixError, OSError, ValueError):
        return False


def _probed_used(pb) -> int:
    if not isinstance(pb, Mapping):
        return 0
    raw = pb.get("probed_count", pb.get("used", 0))
    return int(raw or 0) if isinstance(raw, int) and not isinstance(raw, bool) else 0


def _propagate_scope_tiers(src_args, dst_args, *, is_advisory: bool = False) -> None:
    tiers = None if is_advisory else getattr(src_args, "_effective_audit_role_min_tiers", None)
    if isinstance(tiers, Mapping) and tiers:
        dst_args._effective_audit_role_min_tiers = dict(tiers)
    elif hasattr(dst_args, "_effective_audit_role_min_tiers"):
        delattr(dst_args, "_effective_audit_role_min_tiers")
    dst_args._prevent_routine_s1_spillover = (
        False if is_advisory else bool(getattr(src_args, "_prevent_routine_s1_spillover", False))
    )


def _model_credit_multiplier(row: Mapping, multipliers: Mapping | None) -> float:
    mults = multipliers if isinstance(multipliers, Mapping) else {}
    pool = str(row.get("backend_pool_id") or row.get("pool") or "").strip()
    model = str(row.get("model_id") or row.get("model") or "").strip()
    for key in (f"{pool}:{model}" if pool and model else "", model, pool):
        if key and key in mults and isinstance(mults[key], (int, float)) and not isinstance(mults[key], bool):
            return float(mults[key])
    raw = row.get("credit_multiplier")
    return float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else 1.0


def filter_routine_s1_spillover_models(
    models: object, selection_policy: Mapping | None, effective: Mapping | None,
) -> list:
    """Honor the S2 ceiling independently of credit cost on guarded projects."""
    if not isinstance(models, Sequence) or isinstance(models, (str, bytes)):
        return []
    from synodx.runtime.evidence.capability_evidence_tiers import derive_tier, resolve_item_taxonomy_version

    sel = selection_policy if isinstance(selection_policy, Mapping) else {}
    eff = effective if isinstance(effective, Mapping) else {}
    overrides = sel.get("model_tier_overrides") or {}
    mults = eff.get("model_credit_multipliers")
    kept = []
    for row in models:
        if not isinstance(row, Mapping):
            continue
        pool = str(row.get("backend_pool_id") or row.get("pool") or "").strip()
        model = str(row.get("model_id") or row.get("model") or "").strip()
        tier = derive_tier(
            model, model_tier_overrides=overrides, probed_tier=row.get("capability_tier") or row.get("tier"),
            pool=pool, allow_prior=False,
            probed_taxonomy_version=resolve_item_taxonomy_version(row, default=1),
        )
        guard = (eff.get("routine_package_review_policy") or {}).get("prevent_routine_s1_spillover")
        if tier == "tier_s1" and (guard or _model_credit_multiplier(row, mults) > 0.0):
            continue
        kept.append(row)
    return kept


def resolve_manifest_write_set(manifest, violations, *, flag_fn) -> tuple[list[str] | None, list[str] | None]:
    declared_ws, union_ws, reasons = inspect_manifest_write_set(manifest)
    for reason in reasons:
        flag_fn(violations, "blocked_by_plan_review", reason=reason)
    return declared_ws, union_ws
