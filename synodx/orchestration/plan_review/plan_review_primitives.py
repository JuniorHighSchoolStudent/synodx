"""Layer 4: plan cross-review primitives — errors, tier normalization, config resolution.

No same-layer dependencies; imports only Layer 2 policy/config modules and stdlib.
"""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.runtime.evidence.capability_evidence_tiers import (
    CURRENT_TIER_TAXONOMY_VERSION,
    normalize_capability_tier,
    resolve_item_taxonomy_version,
)
from synodx.policy.config.layered_config_manager import (
    LayeredConfigError,
    compute_effective_governance_policy_digest,
    default_project_config_path,
    load_effective_config,
    read_project_layer_config,
)
from synodx.policy.plan_review.plan_cross_review_policy import CROSS_REVIEW_MODES, PlanCrossReviewPolicyError, reject_advisory_in_formal_seat
from synodx.policy.plan_review.review_scope_cascade_rules import validate_formal_plan_seats
from synodx.policy.plan_review.routine_review_scope_policy import (
    RoutineReviewScopePolicyError,
    allowed_tiers_for_seat,
    compute_review_scope_binding_digest,
    resolve_effective_review_scope,
    resolve_record_role_min_tiers,
)
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir

_SAFE_PLAN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


class PlanCrossReviewEngineError(ValueError):
    """Engine orchestration failure with a stable machine-readable code."""

    code: str

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


def _now_ts(now_ts: int | None) -> int:
    if now_ts is None:
        return int(time.time())
    if isinstance(now_ts, bool) or not isinstance(now_ts, int):
        raise PlanCrossReviewEngineError("invalid_timestamp")
    return now_ts


def _require_text(value: object, code: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PlanCrossReviewEngineError(code)
    return value.strip()


def _normalized_roster_tier(record: dict) -> str | None:
    """Normalize a roster/submission tier by that record's own taxonomy version."""
    try:
        version = resolve_item_taxonomy_version(record, default=1)
        return normalize_capability_tier(
            record.get("capability_tier"), taxonomy_version=version)
    except ValueError as error:
        raise PlanCrossReviewEngineError(
            str(error) or "tier_taxonomy_version_invalid") from None


def _canonical_roster_tier_for_write(
    record: dict, *,
    allowed_tiers: tuple[str, ...] | list[str] | None = None,
    strict_tier_s1: bool | None = None,
) -> str:
    """Canonicalize a roster tier against per-seat allowed tiers."""
    tier = _normalized_roster_tier(record)
    if strict_tier_s1 is True:
        tiers = ("tier_s1",)
    elif strict_tier_s1 is False:
        tiers = ("tier_s1", "tier_s2")
    elif allowed_tiers is not None:
        tiers = tuple(allowed_tiers)
    else:
        tiers = ("tier_s1", "tier_s2")
    if tier not in tiers:
        raise PlanCrossReviewEngineError("r2_seat_roster_invalid_tier")
    return tier


def _validate_formal_submission_tiers(plan: dict) -> None:
    """Every formal R1/R2 submission must satisfy its role's frozen min tier."""
    role_min_tiers = resolve_record_role_min_tiers(plan)
    for key in ("r1_submissions", "r2_submissions"):
        for submission in plan.get(key) or ():
            if not isinstance(submission, dict):
                raise PlanCrossReviewEngineError("formal_submission_invalid_tier")
            allowed = allowed_tiers_for_seat(str(submission.get("seat") or ""), role_min_tiers)
            if _normalized_roster_tier(submission) not in allowed:
                raise PlanCrossReviewEngineError("formal_submission_invalid_tier")


def _validate_r2_roster_tiers(plan: dict) -> None:
    """Every formal R2 roster seat must satisfy its role's frozen min tier."""
    roster = plan.get("r2_seat_roster")
    if not isinstance(roster, dict):
        return
    role_min_tiers = resolve_record_role_min_tiers(plan)
    for seat_key, entry in roster.items():
        if not isinstance(entry, dict):
            raise PlanCrossReviewEngineError("r2_seat_roster_invalid_tier")
        allowed = allowed_tiers_for_seat(str(seat_key or ""), role_min_tiers)
        if _normalized_roster_tier(entry) not in allowed:
            raise PlanCrossReviewEngineError("r2_seat_roster_invalid_tier")


def _formal_seat_tier_ok(
    item: dict, *, allowed_tiers: tuple[str, ...] | list[str] = ("tier_s1",),
) -> bool:
    if item.get("capability_tier") is None:
        return True
    try:
        return _normalized_roster_tier(item) in tuple(allowed_tiers or ("tier_s1",))
    except PlanCrossReviewEngineError:
        return False


def _normalize_required_seats(
    required_seats: list[str] | tuple[str, ...], *, min_seats: int = 2, require_supervisor: bool = False,
) -> list[str]:
    if not isinstance(required_seats, (list, tuple)):
        raise PlanCrossReviewEngineError("invalid_required_seats")
    try:
        return validate_formal_plan_seats(
            required_seats, min_formal_seats=min_seats, require_supervisor=require_supervisor,
        )
    except RoutineReviewScopePolicyError as exc:
        if exc.code == "advisory_seat_forbidden_in_formal_quorum":
            raise PlanCrossReviewPolicyError(exc.code) from None
        raise PlanCrossReviewEngineError(exc.code) from None


def _normalize_tainted_families(tainted_families: list[str] | set[str]) -> list[str]:
    if not isinstance(tainted_families, (list, tuple, set, frozenset)):
        raise PlanCrossReviewEngineError("invalid_tainted_families")
    return sorted({_require_text(item, "invalid_tainted_families") for item in tainted_families})


def _require_plan(ledger: dict, plan_id: str) -> tuple[str, dict]:
    key = _require_text(plan_id, "invalid_plan_id")
    plan = ledger["plans"].get(key)
    if not isinstance(plan, dict):
        raise PlanCrossReviewEngineError("plan_not_found")
    return key, plan


def discover_project_config_for_plan_review(
    ledger_path: str | Path,
) -> tuple[Path | None, Path | None]:
    """Discover the owning project root and config by walking up from a ledger path."""
    try:
        current = Path(ledger_path).resolve().parent
    except (OSError, TypeError, ValueError):
        return None, None
    for candidate in (current, *current.parents):
        try:
            cfg = default_project_config_path(candidate)
        except (OSError, TypeError, ValueError):
            cfg = None
        if cfg is not None and cfg.is_file():
            return candidate, cfg
        if (candidate / ".git").exists():
            break
    return None, None


def _resolve_project_config_path(project_root: Path, project_config_path: Path | None) -> Path:
    try:
        if project_config_path is not None:
            path = Path(project_config_path)
        else:
            path = default_project_config_path(Path(project_root))
    except (OSError, TypeError, ValueError):
        raise PlanCrossReviewEngineError("plan_cross_review_mode_unverifiable") from None
    if project_config_path is not None and not path.is_file():
        raise PlanCrossReviewEngineError("plan_cross_review_mode_unverifiable")
    if path.exists() and not path.is_file():
        raise PlanCrossReviewEngineError("plan_cross_review_mode_unverifiable")
    return path


def resolve_plan_cross_review_mode(
    project_root: Path,
    *,
    project_config_path: Path | None = None,
    global_config_path: Path | None = None,
    explicit_mode: str | None = None,
) -> str:
    """Resolve plan cross-review mode from project layer with anti-downgrade guard."""
    if explicit_mode is not None and (
            not isinstance(explicit_mode, str) or explicit_mode not in CROSS_REVIEW_MODES):
        raise PlanCrossReviewEngineError("invalid_cross_review_mode")
    root = Path(project_root)
    p_path = _resolve_project_config_path(root, project_config_path)
    try:
        g_path = None if global_config_path is None else Path(global_config_path)
        load_effective_config(root, global_config_path=g_path, project_config_path=p_path)
        project_layer, _sha = read_project_layer_config(root, project_config_path=p_path)
    except (LayeredConfigError, OSError, ValueError, TypeError) as exc:
        raise PlanCrossReviewEngineError(
            "plan_cross_review_mode_unverifiable",
            str(exc) or "plan_cross_review_mode_unverifiable",
        ) from None
    project_mode = project_layer.get("plan_cross_review_mode", "on_disagreement")
    if project_mode not in ("on_disagreement", "always"):
        raise PlanCrossReviewEngineError("plan_cross_review_mode_unverifiable")
    if project_mode == "always" and explicit_mode in ("on_disagreement", "off"):
        raise PlanCrossReviewEngineError("plan_cross_review_mode_downgrade_forbidden")
    return explicit_mode if explicit_mode is not None else project_mode


def _resolve_freeze_cross_review_mode(
    ledger_path: str | Path,
    explicit_mode: str | None,
    *,
    project_root: Path | None,
    project_config_path: Path | None,
    global_config_path: Path | None,
) -> str:
    root = None if project_root is None else Path(project_root)
    cfg_path = None if project_config_path is None else Path(project_config_path)
    if root is None and cfg_path is None:
        root, cfg_path = discover_project_config_for_plan_review(ledger_path)
    if root is None and cfg_path is None:
        if explicit_mode is None:
            return "on_disagreement"
        if explicit_mode not in CROSS_REVIEW_MODES:
            raise PlanCrossReviewEngineError("invalid_cross_review_mode")
        return explicit_mode
    if cfg_path is not None and not cfg_path.is_file():
        raise PlanCrossReviewEngineError("plan_cross_review_mode_unverifiable")
    resolve_root = root if root is not None else cfg_path.parent
    return resolve_plan_cross_review_mode(
        resolve_root,
        project_config_path=cfg_path,
        global_config_path=global_config_path,
        explicit_mode=explicit_mode,
    )


def resolve_plan_review_scope_and_mode(
    effective: Mapping, *, review_scope: str, explicit_mode: str | None = None,
    raw_write_set: object = None, core_gate_files=None, project_root: str | Path | None = None,
) -> tuple[dict, str]:
    """Resolve scoped review rules with strict anti-downgrade and escalation overrides."""
    if explicit_mode is not None:
        if not isinstance(explicit_mode, str) or explicit_mode not in CROSS_REVIEW_MODES:
            raise PlanCrossReviewEngineError("invalid_cross_review_mode")
        if explicit_mode == "off":
            raise PlanCrossReviewEngineError("plan_cross_review_mode_downgrade_forbidden")
    try:
        scope_res = resolve_effective_review_scope(
            effective, requested_scope=review_scope, raw_write_set=raw_write_set,
            core_gate_files=core_gate_files, project_root=project_root,
        )
    except RoutineReviewScopePolicyError as exc:
        raise PlanCrossReviewEngineError(exc.code) from None
    if scope_res["effective_scope"] == "major":
        if scope_res.get("escalation_reason") == "milestone_policy_disabled":
            raise PlanCrossReviewEngineError("milestone_policy_disabled")
        if scope_res.get("escalated_to_major") or scope_res.get("escalated_from_routine"):
            return scope_res, "always"
        if explicit_mode == "on_disagreement":
            raise PlanCrossReviewEngineError("plan_cross_review_mode_downgrade_forbidden")
        return scope_res, "always"
    policy_mode = scope_res["effective_cross_review_mode"]
    if policy_mode == "always" and explicit_mode == "on_disagreement":
        raise PlanCrossReviewEngineError("plan_cross_review_mode_downgrade_forbidden")
    eff_mode = explicit_mode if explicit_mode is not None else policy_mode
    if eff_mode == "always":
        scope_res = {**scope_res, "effective_cross_review_mode": "always", "min_formal_seats": max(2, int(scope_res.get("min_formal_seats") or 2))}
    return scope_res, eff_mode


def build_plan_review_allocation_snapshot(
    root: Path, *, review_scope: str = "major", raw_write_set: object = None, core_gate_files=None,
    cross_review_mode: str | None = None, global_config_path: Path | None = None, project_config_path: Path | None = None,
) -> dict:
    """Load effective config once and build an immutable scoped selection snapshot."""
    config_view = load_effective_config(root, global_config_path=global_config_path, project_config_path=project_config_path)
    effective = config_view["effective"]
    scope_res, effective_mode = resolve_plan_review_scope_and_mode(
        effective, review_scope=review_scope, explicit_mode=cross_review_mode,
        raw_write_set=raw_write_set, core_gate_files=core_gate_files, project_root=root,
    )
    scoped_selection_policy = {
        **(config_view.get("selection_policy") or {}),
        "audit_role_min_tiers": dict(scope_res["effective_audit_role_min_tiers"]),
        "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
    }
    if scope_res["effective_scope"] in ("routine", "milestone"):
        scoped_selection_policy["ranking_preference"] = "cost_first"
        scoped_selection_policy["cost_balance_mode"] = "cost_first"
        effective = {**effective, "ranking_preference": "cost_first", "cost_balance_mode": "cost_first"}
    policy_digest = compute_effective_governance_policy_digest(effective)
    scope_binding_digest = compute_review_scope_binding_digest(effective, governance_digest=policy_digest, core_gate_files=core_gate_files)
    return {
        "config_view": config_view, "effective": effective, "scope_resolution": scope_res,
        "effective_cross_review_mode": effective_mode, "scoped_selection_policy": scoped_selection_policy,
        "policy_digest": policy_digest, "scope_binding_digest": scope_binding_digest,
    }


def _extract_allocated_plan_seats(
    selection: Mapping, *, role_min_tiers: Mapping[str, str] | None = None,
    min_formal_seats: int = 2, require_supervisor: bool = False,
) -> tuple[list[dict], list[dict]]:
    if not isinstance(selection, Mapping) or selection.get("ok") is not True:
        code = str((selection or {}).get("reason") or (selection or {}).get("code") or "insufficient_cross_family_plan_review_pool")
        raise PlanCrossReviewEngineError("insufficient_cross_family_plan_review_pool", code)
    formal_seats: list[dict] = []
    for row in (selection.get("audit_seats") or ()):
        if not isinstance(row, Mapping) or ADVISORY_ROLE_RE.fullmatch(str(row.get("role") or "")):
            continue
        seat_name = str(row["role"])
        norm_tier = normalize_capability_tier(row.get("tier") or row.get("capability_tier"), taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION)
        allowed = allowed_tiers_for_seat(seat_name, role_min_tiers)
        if norm_tier not in allowed:
            raise PlanCrossReviewEngineError("insufficient_cross_family_plan_review_pool", f"formal plan-review seat {seat_name} requires {allowed}, got {norm_tier!r}")
        formal_seats.append({
            "seat": seat_name, "pool": str(row["pool"]), "model": str(row.get("model") or row["model_id"]),
            "origin_family": str(row.get("family") or row.get("origin_family") or "").strip().lower(),
            "capability_tier": norm_tier, "credit_multiplier": row.get("credit_multiplier"), "is_advisory": False,
        })
    try:
        validate_formal_plan_seats([s["seat"] for s in formal_seats], min_formal_seats=min_formal_seats, require_supervisor=require_supervisor)
    except RoutineReviewScopePolicyError as exc:
        raise PlanCrossReviewEngineError("insufficient_cross_family_plan_review_pool", exc.code) from None
    fams = [s["origin_family"] for s in formal_seats if s["origin_family"]]
    if len(fams) != len(formal_seats) or len(set(fams)) != len(fams):
        raise PlanCrossReviewEngineError("insufficient_cross_family_plan_review_pool", "duplicate_formal_seat_family")
    advisory_seats = [
        {
            "seat": str(row["role"]), "pool": str(row["pool"]),
            "model": str(row.get("model") or row["model_id"]),
            "origin_family": str(row.get("family") or row.get("origin_family") or "").strip().lower(),
            "capability_tier": normalize_capability_tier(
                row.get("tier") or row.get("capability_tier"), taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION
            ) or "tier_e1",
            "credit_multiplier": row.get("credit_multiplier"), "is_advisory": True,
        }
        for row in (selection.get("advisory_seats") or ())
        if isinstance(row, Mapping) and ADVISORY_ROLE_RE.fullmatch(str(row.get("role") or ""))
    ]
    return formal_seats, advisory_seats


def _confine_project_output_path(root: Path, candidate: Path, error_code: str) -> Path:
    rt_dir = resolve_project_runtime_dir(root).resolve()
    target = candidate if candidate.is_absolute() else (root / candidate)
    try:
        reject_reparse_chain(target)
    except ValueError as exc:
        raise PlanCrossReviewEngineError(error_code) from exc
    if is_reparse_point(target):
        raise PlanCrossReviewEngineError(error_code)
    resolved = target.resolve(strict=False)
    if not ((resolved != root and resolved.is_relative_to(root))
            or (resolved != rt_dir and resolved.is_relative_to(rt_dir))):
        raise PlanCrossReviewEngineError(error_code)
    return target


def _publish_exclusive_frozen_plan(
    root: Path, pid: str, stamped_bytes: bytes, expected_sha: str, target_receipt: Path,
) -> tuple[Path, Path, Path]:
    artifact_dir = _confine_project_output_path(root, resolve_project_runtime_dir(root) / "plan-reviews" / pid, "invalid_plan_artifact_dir")
    artifact_dir.mkdir(parents=True, exist_ok=True)
    frozen_file = _confine_project_output_path(root, artifact_dir / "frozen-plan.md", "invalid_plan_artifact_dir")
    if frozen_file.exists():
        raise PlanCrossReviewEngineError("frozen_plan_artifact_already_exists", str(frozen_file))
    with open(frozen_file, "xb") as fh:
        fh.write(stamped_bytes)
        fh.flush()
    if hashlib.sha256(frozen_file.read_bytes()).hexdigest() != expected_sha:
        raise PlanCrossReviewEngineError("frozen_plan_digest_verification_failed")
    return artifact_dir, frozen_file, target_receipt
