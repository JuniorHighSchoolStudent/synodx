"""Layer 4: project-bound gate context, live full-anchor scope re-evaluation, and receipt binding checks."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from synodx.orchestration.plan_review.plan_review_primitives import _normalized_roster_tier, discover_project_config_for_plan_review
from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
from synodx.policy.plan_review.review_scope_cascade_rules import (
    MAJOR_ROLE_MIN_TIERS, REVIEW_SCOPE_RANK, RoutineReviewScopePolicyError,
    merge_stricter_scope_requirements, validate_formal_plan_seats, validate_raw_write_set,
)
from synodx.policy.plan_review.routine_review_scope_policy import (
    min_tier_for_seat, plan_requires_r2_cross_review, resolve_effective_review_scope, resolve_record_role_min_tiers,
)
from synodx.runtime.evidence.capability_evidence_tiers import AUDIT_RANK
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir


from synodx.orchestration.plan_review.plan_shortage_allocation import _check_per_seat_parity, live_shortage_error


def _is_confined_to_project(path: Path, project_root: Path) -> bool:
    try:
        reject_reparse_chain(path)
        if is_reparse_point(path):
            return False
        resolved = path.resolve(strict=False)
        root_res = project_root.resolve()
        rt_res = resolve_project_runtime_dir(root_res).resolve()
        return resolved.is_relative_to(root_res) or resolved.is_relative_to(rt_res)
    except (OSError, ValueError):
        return False


def _discover_owning_project_root(path: Path) -> Path | None:
    found, _ = discover_project_config_for_plan_review(path)
    if found is not None:
        return found.resolve()
    try:
        current = path.resolve(strict=False).parent
    except (OSError, ValueError):
        return None
    return next((c.resolve() for c in (current, *current.parents) if (c / ".git").exists()), None)


def _same_repo_identity(owner: Path, exp_root: Path) -> bool:
    if owner == exp_root:
        return True
    try:
        if resolve_project_runtime_dir(owner).resolve() == resolve_project_runtime_dir(exp_root).resolve():
            return True
        if owner.is_relative_to(exp_root):
            cur = owner
            while cur != exp_root and cur != cur.parent:
                if (cur / ".git").exists():
                    return False
                cur = cur.parent
            return True
    except (OSError, ValueError):
        return False
    return False


def resolve_receipt_ledger(receipt, ledger_path, receipt_path, project_root, *, allow_sibling):
    """A reviewer-only receipt can only discover a ledger via a bound project."""
    if ledger_path is not None:
        return ledger_path
    if "s1_review_decision" in receipt and project_root is not None:
        from synodx.orchestration.plan_review.automated_plan_review_runner import default_plan_review_ledger_path
        return default_plan_review_ledger_path(project_root)
    if allow_sibling:
        sibling = Path(receipt_path).parent / "plan-cross-review-ledger.json"
        if sibling.is_file():
            return sibling
    return None


def validate_gate_project_binding(
    project_root: str | Path, *, ledger_path: str | Path | None = None,
    receipt_path: str | Path | None = None, require_confined: bool = False,
) -> str | None:
    """Reject cross-project ledger/receipt reuse when a caller binds project_root."""
    exp_root = Path(project_root).resolve()
    for raw, is_ledger in ((ledger_path, True), (receipt_path, False)):
        if not isinstance(raw, (str, Path)) or not str(raw).strip():
            continue
        target = Path(raw)
        try:
            reject_reparse_chain(target)
            if is_reparse_point(target):
                return "plan_ledger_missing_or_unverifiable"
        except ValueError:
            return "plan_ledger_missing_or_unverifiable"
        owner = _discover_owning_project_root(target)
        if owner is not None and not _same_repo_identity(owner, exp_root):
            return "plan_ledger_project_mismatch"
        if require_confined and is_ledger and not _is_confined_to_project(target, exp_root):
            return "plan_ledger_missing_or_unverifiable"
    return None


def resolve_project_bound_gate_context(
    project_root: str | Path | None = None, *, ledger_path: str | Path | None = None,
    receipt_path: str | Path | None = None, global_config_path: str | Path | None = None,
    project_config_path: str | Path | None = None,
) -> tuple[Path | None, dict | None, str | None]:
    """Resolve one canonical owning project root and load its effective config fail-closed."""
    led_p = Path(ledger_path) if isinstance(ledger_path, (str, Path)) and str(ledger_path).strip() else None
    rec_p = Path(receipt_path) if isinstance(receipt_path, (str, Path)) and str(receipt_path).strip() else None
    if project_root is not None:
        target_root = Path(project_root).resolve()
    else:
        led_r = _discover_owning_project_root(led_p) if led_p is not None else None
        rec_r = _discover_owning_project_root(rec_p) if rec_p is not None else None
        if led_r is not None and rec_r is not None and not _same_repo_identity(led_r, rec_r):
            return None, None, "plan_ledger_project_mismatch"
        target_root = led_r or rec_r
        if target_root is None:
            return None, None, None
    bind_err = validate_gate_project_binding(
        target_root, ledger_path=led_p, receipt_path=rec_p, require_confined=True,
    )
    if bind_err is not None:
        return None, None, bind_err
    try:
        view = load_effective_config(
            target_root,
            global_config_path=None if global_config_path is None else Path(global_config_path),
            project_config_path=None if project_config_path is None else Path(project_config_path),
        )
        effective = view.get("effective") if isinstance(view, Mapping) else None
    except (LayeredConfigError, OSError, ValueError, TypeError):
        return target_root, None, "effective_policy_invalid"
    if not isinstance(effective, Mapping):
        return target_root, None, "effective_policy_invalid"
    return target_root, dict(effective), None


def verify_plan_record_live_scope_policy(
    record: Mapping,
    effective_config: Mapping,
    *,
    project_root: str | Path | None = None,
    core_gate_files=None,
    allow_legacy_unscoped_seats: bool = False,
) -> str | None:
    """Re-evaluate a frozen/approved plan record against live effective_config."""
    if error := live_shortage_error(record, effective_config):
        return error
    rec_scope = record.get("review_scope") or "major"
    req_seats = list(record.get("required_seats") or ())
    r2_led = {
        str(s.get("seat") or "")
        for s in (record.get("r2_submissions") or ())
        if isinstance(s, Mapping)
    }
    if rec_scope in ("routine", "milestone"):
        anchor = record.get("anchor") if isinstance(record.get("anchor"), Mapping) else {}
        live = resolve_effective_review_scope(
            effective_config,
            requested_scope=rec_scope,
            raw_write_set=anchor.get("write_set"),
            core_gate_files=core_gate_files,
            project_root=project_root,
        )
        if live["effective_scope"] != rec_scope:
            if live["effective_scope"] == "major":
                return "routine_receipt_forbidden_for_major" if rec_scope == "routine" else "milestone_receipt_forbidden_for_major"
            return "review_scope_insufficient"
        frozen_tiers = resolve_record_role_min_tiers(record)
        for role_key in ("REVIEW", "SUP"):
            req_t = live["effective_audit_role_min_tiers"].get(role_key, "tier_s1")
            got_t = frozen_tiers.get(role_key, "tier_s1")
            if AUDIT_RANK.get(got_t, 0) < AUDIT_RANK.get(req_t, AUDIT_RANK["tier_s1"]):
                return "plan_role_min_tier_insufficient"
        need_r2 = (
            live["effective_cross_review_mode"] == "always"
            or plan_requires_r2_cross_review(
                record, effective_config, core_gate_files=core_gate_files, project_root=project_root,
            )
        )
        if need_r2 and (not req_seats or not set(req_seats).issubset(r2_led)):
            return "plan_r2_cross_review_required"
        live_min = max(1, int(live.get("min_formal_seats") or 2))
        try:
            validate_formal_plan_seats(req_seats, min_formal_seats=live_min, require_supervisor=False)
        except RoutineReviewScopePolicyError as exc:
            return exc.code
        return None
    require_sup = "s1_review_decision" not in record and not (allow_legacy_unscoped_seats and record.get("review_scope") is None)
    try:
        validate_formal_plan_seats(req_seats, min_formal_seats=2, require_supervisor=require_sup)
    except RoutineReviewScopePolicyError as exc:
        return exc.code
    if plan_requires_r2_cross_review(
        record, effective_config, core_gate_files=core_gate_files, project_root=project_root,
    ):
        if not req_seats or not set(req_seats).issubset(r2_led):
            return "plan_r2_cross_review_required"
    return None


def _check_ledger_receipt_parity(
    record: dict | None, receipt: dict,
) -> tuple[list[str], str, bool, str | None]:
    r1_seats = [s for s in (receipt.get("r1_seats") or ()) if isinstance(s, dict)]
    r2_seats = [s for s in (receipt.get("r2_seats") or ()) if isinstance(s, dict)]
    r1_names = [str(s.get("seat") or "") for s in r1_seats]
    if len(set(r1_names)) != len(r1_names):
        return [], "major", False, "plan_receipt_duplicate_r1_seats"
    rec_req = receipt.get("required_seats")
    if isinstance(rec_req, list) and set(r1_names) != set(rec_req):
        return [], "major", False, "plan_receipt_r1_seats_mismatch"
    actual_seats = list(rec_req) if isinstance(rec_req, list) else list(r1_names)
    rec_scope = receipt.get("review_scope") or "major"
    is_opt_in = bool(
        rec_scope == "milestone" or "s1_review_decision" in receipt
        or len(actual_seats) == 1
        or receipt.get("min_formal_seats") == 1
    )
    if record is not None:
        if record.get("s1_review_decision") != receipt.get("s1_review_decision"):
            return actual_seats, rec_scope, is_opt_in, "plan_shortage_mismatch"
        led_scope = record.get("review_scope") or "major"
        if rec_scope != led_scope:
            return actual_seats, rec_scope, is_opt_in, "review_scope_mismatch"
        if resolve_record_role_min_tiers(record) != resolve_record_role_min_tiers(receipt):
            return actual_seats, rec_scope, is_opt_in, "review_scope_mismatch"
        if (record.get("review_depth") is not None or receipt.get("review_depth") is not None) and (
            record.get("review_depth") != receipt.get("review_depth")
        ):
            return actual_seats, rec_scope, is_opt_in, "review_scope_mismatch"
        if (record.get("min_formal_seats") is not None or receipt.get("min_formal_seats") is not None) and (
            record.get("min_formal_seats") != receipt.get("min_formal_seats")
        ):
            return actual_seats, rec_scope, is_opt_in, "review_scope_mismatch"
        if (
            record.get("cross_review_mode") is not None
            and receipt.get("cross_review_mode") is not None
            and record.get("cross_review_mode") != receipt.get("cross_review_mode")
        ):
            return actual_seats, rec_scope, is_opt_in, "review_scope_mismatch"
        led_req = list(record.get("required_seats") or ())
        if set(r1_names) != set(led_req):
            return actual_seats, rec_scope, is_opt_in, "plan_receipt_r1_seats_mismatch"
        parity_err = _check_per_seat_parity(r1_seats, list(record.get("r1_submissions") or ()))
        if parity_err is not None:
            return actual_seats, rec_scope, is_opt_in, parity_err
        if r2_seats:
            parity_err = _check_per_seat_parity(r2_seats, list(record.get("r2_submissions") or ()))
            if parity_err is not None:
                return actual_seats, rec_scope, is_opt_in, parity_err
        is_opt_in = is_opt_in or (
            led_scope == "milestone" or len(led_req) == 1 or record.get("min_formal_seats") == 1
        )
    return actual_seats, rec_scope, is_opt_in, None


def _resolve_merged_gate_requirements(
    record: dict | None, effective_config: Mapping | None, *, project_root: str | Path | None,
    expected_review_scope: str | None, expected_audit_role_min_tiers: Mapping[str, str] | None,
    expected_require_r2: bool | None, expected_min_formal_seats: int | None,
    allow_legacy_unbound_plan: bool = False,
) -> tuple[str | None, dict[str, str] | None, bool | None, int | None, bool, str | None]:
    has_caller = any(v is not None for v in (expected_review_scope, expected_audit_role_min_tiers, expected_require_r2, expected_min_formal_seats))
    legacy_exempt = bool(
        allow_legacy_unbound_plan
        and record is not None
        and record.get("review_scope") is None
        and expected_review_scope != "major"
    )
    if not (isinstance(effective_config, Mapping) and record is not None):
        tiers = dict(expected_audit_role_min_tiers) if expected_audit_role_min_tiers is not None else None
        return expected_review_scope, tiers, expected_require_r2, expected_min_formal_seats, legacy_exempt, None
    live_err = verify_plan_record_live_scope_policy(
        record, effective_config, project_root=project_root,
        allow_legacy_unscoped_seats=legacy_exempt,
    )
    if live_err is not None:
        return None, None, None, None, legacy_exempt, live_err
    if legacy_exempt:
        tiers = dict(expected_audit_role_min_tiers) if expected_audit_role_min_tiers is not None else None
        return expected_review_scope, tiers, expected_require_r2, expected_min_formal_seats, True, None
    rec_scope = record.get("review_scope")
    if rec_scope in ("routine", "milestone"):
        live_req = resolve_effective_review_scope(
            effective_config, requested_scope=rec_scope,
            raw_write_set=(record.get("anchor") or {}).get("write_set"), project_root=project_root,
        )
    else:
        live_req = {
            "effective_scope": "major", "effective_audit_role_min_tiers": dict(MAJOR_ROLE_MIN_TIERS),
            "require_r2": plan_requires_r2_cross_review(record, effective_config, project_root=project_root),
            "min_formal_seats": 2,
        }
    live_r2 = bool(live_req.get("require_r2") or live_req.get("effective_cross_review_mode") == "always")
    live_min = int(live_req.get("min_formal_seats") or 2)
    if not has_caller:
        return live_req["effective_scope"], dict(live_req["effective_audit_role_min_tiers"]), live_r2, live_min, False, None
    caller_env = {
        "effective_scope": expected_review_scope or live_req["effective_scope"],
        "effective_audit_role_min_tiers": dict(expected_audit_role_min_tiers) if expected_audit_role_min_tiers is not None else dict(live_req["effective_audit_role_min_tiers"]),
        "require_r2": bool(expected_require_r2) if expected_require_r2 is not None else live_r2,
        "min_formal_seats": expected_min_formal_seats if expected_min_formal_seats is not None else live_min,
    }
    merged = merge_stricter_scope_requirements(caller_env, live_req)
    return merged["effective_scope"], merged["effective_audit_role_min_tiers"], merged["require_r2"], merged["min_formal_seats"], False, None


def _check_plan_record_bindings_extra(
    record: dict | None,
    receipt: dict,
    plan_id: str,
    *,
    expected_review_scope: str | None = None,
    expected_write_set: object = None,
    expected_audit_role_min_tiers: Mapping[str, str] | None = None,
    expected_require_r2: bool | None = None,
    expected_min_formal_seats: int | None = None,
    effective_config: Mapping | None = None,
    project_root: str | Path | None = None,
    allow_legacy_unbound_plan: bool = False,
) -> str | None:
    """Validate scope lattice, live policy re-evaluation, seat parity, tiers, R2, and write_set."""
    actual_seats, rec_scope, is_opt_in, parity_err = _check_ledger_receipt_parity(record, receipt)
    if parity_err is not None:
        return parity_err
    if is_opt_in:
        if record is None:
            return "plan_ledger_missing_or_unverifiable"
        if not isinstance(effective_config, Mapping):
            return "effective_policy_required_for_scoped_plan"
    m_scope, m_tiers, m_req_r2, m_min_seats, legacy_exempt, live_err = _resolve_merged_gate_requirements(
        record, effective_config, project_root=project_root,
        expected_review_scope=expected_review_scope,
        expected_audit_role_min_tiers=expected_audit_role_min_tiers,
        expected_require_r2=expected_require_r2,
        expected_min_formal_seats=expected_min_formal_seats,
        allow_legacy_unbound_plan=allow_legacy_unbound_plan,
    )
    if live_err is not None:
        return live_err
    if m_scope is not None and REVIEW_SCOPE_RANK.get(rec_scope, 3) < REVIEW_SCOPE_RANK.get(m_scope, 3):
        if m_scope == "major":
            return "routine_receipt_forbidden_for_major" if rec_scope == "routine" else "milestone_receipt_forbidden_for_major"
        return "review_scope_insufficient"
    need_r2 = bool(m_req_r2) if m_req_r2 is not None else (m_scope == "major")
    if receipt.get("review_scope") == "major" and "s1_review_decision" not in receipt:
        try:
            validate_formal_plan_seats(actual_seats, min_formal_seats=2, require_supervisor=True)
        except RoutineReviewScopePolicyError as exc:
            return exc.code
    if m_scope is not None or m_min_seats is not None or need_r2:
        seat_floor = max(1, int(m_min_seats or 0), 2 if (m_scope == "major" or need_r2) else 1)
        try:
            validate_formal_plan_seats(actual_seats, min_formal_seats=seat_floor, require_supervisor=(m_scope == "major" and not legacy_exempt and "s1_review_decision" not in receipt))
        except RoutineReviewScopePolicyError as exc:
            return exc.code
    if need_r2:
        if record is None:
            return "plan_ledger_missing_or_unverifiable"
        req_seats = set(record.get("required_seats") or ())
        r2_led = {str(s.get("seat") or "") for s in (record.get("r2_submissions") or ()) if isinstance(s, dict)}
        r2_rec = {str(s.get("seat") or "") for s in (receipt.get("r2_seats") or ()) if isinstance(s, dict)}
        if not req_seats or not req_seats.issubset(r2_led) or not req_seats.issubset(r2_rec):
            return "plan_r2_cross_review_required"
    if "s1_review_decision" in receipt:
        m_tiers = resolve_record_role_min_tiers(record)
    if m_tiers is not None:
        frozen_tiers = resolve_record_role_min_tiers(record if record is not None else receipt)
        for role_key in ("REVIEW", "SUP"):
            if AUDIT_RANK.get(frozen_tiers.get(role_key, "tier_s1"), 0) < AUDIT_RANK.get(m_tiers.get(role_key, "tier_s1"), AUDIT_RANK["tier_s1"]):
                return "plan_role_min_tier_insufficient"
        seat_rows = list((record.get("r1_submissions") or ()) if record is not None else ()) + list((record.get("r2_submissions") or ()) if record is not None else ())
        for sub in seat_rows:
            if not isinstance(sub, dict):
                return "plan_role_min_tier_insufficient"
            sub_tier = _normalized_roster_tier(sub)
            if sub_tier is None or AUDIT_RANK.get(sub_tier, 0) < AUDIT_RANK[min_tier_for_seat(str(sub.get("seat") or ""), m_tiers)]:
                return "plan_role_min_tier_insufficient"
    if expected_write_set is not None:
        norm_exp, ws_err = validate_raw_write_set(expected_write_set)
        if ws_err is not None or not norm_exp:
            return "write_set_outside_approved_plan"
        if record is None:
            return "plan_ledger_missing_or_unverifiable"
        from synodx.orchestration.plan_review.module_authorization import authorize_package, has_scope
        if has_scope(project_root, record):
            return authorize_package(project_root, record, effective_config, expected_write_set)
        approved_raw = (record.get("anchor") or {}).get("write_set")
        if not (allow_legacy_unbound_plan and record.get("review_scope") is None and not approved_raw):
            norm_app, app_err = validate_raw_write_set(approved_raw)
            if app_err is not None or not norm_app:
                return "approved_plan_missing_write_set"
            if not {p.casefold() for p in norm_exp}.issubset({p.casefold() for p in norm_app}):
                return "write_set_outside_approved_plan"
    return None
