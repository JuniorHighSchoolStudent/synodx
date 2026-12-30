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
from synodx.policy.plan_review.routine_review_scope_policy import resolve_effective_review_scope
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir

_HIGH_RISK_TASK_TRAITS = frozenset({
    "architecture", "architectural", "cross_cutting", "security",
    "governance", "core_gate", "protocol",
})
_MAJOR_TIERS = {"REVIEW": "tier_s1", "SUP": "tier_s1"}


def _plan_hold(reason: str) -> dict:
    return {"code": "blocked_by_plan_review", "reason": reason, "message": reason, "gaps": ["blocked_by_plan_review"]}


def resolve_expected_plan_review_requirements(
    effective: Mapping | None,
    raw_write_set: object,
    *,
    task_trait: str | None = None,
    requested_scope: str | None = None,
    project_root: str | Path | None = None,
) -> tuple[str, dict[str, str], bool]:
    """Compute minimum required review_scope, per-role tiers, and R2 requirement."""
    trait = str(task_trait or "").strip().lower()
    if requested_scope == "major" or trait in _HIGH_RISK_TASK_TRAITS:
        return "major", dict(_MAJOR_TIERS), True
    if not raw_write_set:
        cfg_mode = (
            str(effective.get("plan_cross_review_mode") or "always")
            if isinstance(effective, Mapping) else "always"
        )
        return "major", dict(_MAJOR_TIERS), (cfg_mode == "always")
    resolved = resolve_effective_review_scope(
        effective,
        requested_scope="routine",
        raw_write_set=raw_write_set,
        core_gate_files=CORE_GATE_FILES,
        project_root=project_root,
    )
    require_r2 = resolved["effective_cross_review_mode"] == "always"
    return resolved["effective_scope"], dict(resolved["effective_audit_role_min_tiers"]), require_r2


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
    if not require_plan and not has_explicit_receipt:
        plan_id, digest = _resolve_approved_plan_binding(root, args)
        return plan_id, digest, None
    if has_explicit_receipt:
        receipt_path = _resolve_confined_receipt_path(root, explicit_raw)
        if receipt_path is None:
            return None, None, _plan_hold("plan_receipt_missing")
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
    expected_scope, expected_tiers, expected_require_r2 = resolve_expected_plan_review_requirements(
        effective, resolved_ws, task_trait=task_trait, requested_scope=explicit_scope, project_root=root,
    )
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
        expected_write_set=resolved_ws,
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
    requested = getattr(args, "review_scope", None) or "major"
    ws_input = (
        _expand_cli_raw_write_set(args, raw_write_set)
        if raw_write_set is not None else write_set
    )
    scope_res = resolve_effective_review_scope(
        config_view.get("effective"),
        requested_scope=requested,
        raw_write_set=ws_input,
        core_gate_files=CORE_GATE_FILES,
        project_root=project_root,
    )
    run_args = copy.copy(args)
    scoped_sel = dict(config_view.get("selection_policy") or {})
    if scope_res["effective_scope"] == "routine":
        role_tiers = dict(scope_res["effective_audit_role_min_tiers"])
        run_args._effective_audit_role_min_tiers = role_tiers
        scoped_sel["audit_role_min_tiers"] = role_tiers
        scoped_sel["tier_taxonomy_version"] = CURRENT_TIER_TAXONOMY_VERSION
    elif hasattr(run_args, "_effective_audit_role_min_tiers"):
        delattr(run_args, "_effective_audit_role_min_tiers")
    scoped_view = {**config_view, "selection_policy": scoped_sel}
    return run_args, scoped_view, scope_res


def _quorum_strictly_declared(config_view: Mapping) -> bool:
    prov = config_view.get("provenance") if isinstance(config_view, Mapping) else None
    if not isinstance(prov, Mapping):
        return False
    return any(
        prov.get(k) not in (None, "default")
        for k in ("quorum_min_reviewers", "quorum_min_supervisors", "audit_quorum_shortage_strategy")
    )


def validate_working_tree_entry_quorum(
    config_view: Mapping,
    roles: tuple[str, ...],
    *,
    explicit_roles: bool,
) -> None:
    """Enforce formal seat floor and declared project per-role quorum at entry."""
    formal = [r for r in roles if not ADVISORY_ROLE_RE.fullmatch(r)]
    if not formal:
        raise ValueError("formal_audit_roles_required")
    rev_cnt = sum(1 for r in formal if r.upper().startswith("REVIEW"))
    sup_cnt = sum(1 for r in formal if r.upper().startswith("SUP"))
    if len(formal) < 2 or rev_cnt < 1 or sup_cnt < 1:
        raise ValueError("insufficient_formal_audit_roles")
    effective = config_view.get("effective") if isinstance(config_view, Mapping) else {}
    strategy = str(effective.get("audit_quorum_shortage_strategy") or "strict_hold").strip()
    min_rev = int(effective.get("quorum_min_reviewers", 2))
    min_sup = int(effective.get("quorum_min_supervisors", 1))
    if not explicit_roles or _quorum_strictly_declared(config_view):
        if strategy in ("strict_hold", "hold"):
            if rev_cnt < min_rev or sup_cnt < min_sup:
                raise ValueError("insufficient_formal_audit_roles")
        else:
            s_rev = max(1, int(effective.get("quorum_shortage_min_reviewers", 1)))
            s_sup = max(1, int(effective.get("quorum_shortage_min_supervisors", 1)))
            if rev_cnt < s_rev or sup_cnt < s_sup:
                raise ValueError("insufficient_formal_audit_roles")


def validate_working_tree_result_quorum(
    config_view: Mapping,
    seat_rows: Sequence[Mapping],
    authors: Sequence[str],
    *,
    explicit_roles: bool,
    shortage_triggered: bool = False,
    shortage_strategy: str | None = None,
) -> tuple[bool, list[str], bool]:
    """Validate formal seat count, disjoint families, and effective per-role quorum."""
    formal_rows = [r for r in seat_rows if not ADVISORY_ROLE_RE.fullmatch(str(r.get("role") or ""))]
    adv_rows = [r for r in seat_rows if ADVISORY_ROLE_RE.fullmatch(str(r.get("role") or ""))]
    formal_fams = [str(r["family"]).strip().lower() for r in formal_rows if r.get("family")]
    distinct_formal = sorted(set(formal_fams))
    author_set = {str(a).strip().lower() for a in authors if str(a).strip()}
    family_collision = len(distinct_formal) < len(formal_fams) or bool(set(distinct_formal) & author_set)
    rev_ok = sum(1 for r in formal_rows if str(r.get("role") or "").upper().startswith("REVIEW") and r.get("ok"))
    sup_ok = sum(1 for r in formal_rows if str(r.get("role") or "").upper().startswith("SUP") and r.get("ok"))
    effective = config_view.get("effective") if isinstance(config_view, Mapping) else {}
    strategy = str(effective.get("audit_quorum_shortage_strategy") or "strict_hold").strip()
    req_rev = 1
    req_sup = 1
    if not explicit_roles or _quorum_strictly_declared(config_view):
        if strategy in ("strict_hold", "hold") or not shortage_triggered:
            req_rev = int(effective.get("quorum_min_reviewers", 2))
            req_sup = int(effective.get("quorum_min_supervisors", 1))
        else:
            req_rev = max(1, int(effective.get("quorum_shortage_min_reviewers", 1)))
            req_sup = max(1, int(effective.get("quorum_shortage_min_supervisors", 1)))
    adv_ok = True
    if shortage_triggered and shortage_strategy in ("advisory_plus_1r1s", "advisory_plus_2r1s_degraded"):
        adv_ok = any(bool(r.get("ok")) for r in adv_rows)
    quorum_ok = (
        len(formal_rows) >= 2
        and len(distinct_formal) >= 2
        and len(distinct_formal) == len(formal_rows)
        and not family_collision
        and rev_ok >= req_rev
        and sup_ok >= req_sup
        and adv_ok
        and all(bool(r.get("ok")) for r in seat_rows)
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


def _propagate_scope_tiers(src_args, dst_args) -> None:
    tiers = getattr(src_args, "_effective_audit_role_min_tiers", None)
    if isinstance(tiers, Mapping) and tiers:
        dst_args._effective_audit_role_min_tiers = dict(tiers)
    elif hasattr(dst_args, "_effective_audit_role_min_tiers"):
        delattr(dst_args, "_effective_audit_role_min_tiers")


def _norm_ws_list(raw) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(x).strip().replace("\\", "/") for x in raw if isinstance(x, str) and str(x).strip()]


def _ws_covered_by(items: list[str], allowed: list[str]) -> bool:
    allow_cf = [a.rstrip("/").casefold() for a in allowed if a.strip()]
    for item in items:
        i_cf = item.rstrip("/").casefold()
        if not any(i_cf == a or i_cf.startswith(a + "/") for a in allow_cf):
            return False
    return True


def _extract_commit_file_paths(raw) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        vals = (item,) if isinstance(item, str) else (
            (item.get("path"), item.get("old_path")) if isinstance(item, dict) else ()
        )
        out.extend(v.strip().replace("\\", "/") for v in vals if isinstance(v, str) and v.strip())
    return out


def resolve_manifest_write_set(manifest, violations, *, flag_fn) -> tuple[list[str] | None, list[str] | None]:
    top_ws = _norm_ws_list(manifest.get("write_set")) if isinstance(manifest, dict) else []
    wp_map = manifest.get("work_packages") if isinstance(manifest, dict) else None
    wp_ws = [
        p for cfg in (wp_map.values() if isinstance(wp_map, dict) else ())
        if isinstance(cfg, dict) for p in _norm_ws_list(cfg.get("write_set"))
    ]
    commit_files = [
        p for entry in ((manifest.get("commits") or ()) if isinstance(manifest, dict) else ())
        if isinstance(entry, dict) for p in _extract_commit_file_paths(entry.get("files"))
    ]
    if top_ws and commit_files and not _ws_covered_by(commit_files, top_ws):
        flag_fn(violations, "blocked_by_plan_review", reason="manifest_write_set_commit_mismatch")
    if top_ws and wp_ws and not _ws_covered_by(wp_ws, top_ws):
        flag_fn(violations, "blocked_by_plan_review", reason="manifest_write_set_wp_mismatch")
    if wp_ws and commit_files and not _ws_covered_by(commit_files, wp_ws):
        flag_fn(violations, "blocked_by_plan_review", reason="manifest_write_set_commit_mismatch")
    union_ws = sorted({*top_ws, *wp_ws, *commit_files}) or None
    return (union_ws if (top_ws or wp_ws) else None), union_ws
