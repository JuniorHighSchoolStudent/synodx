"""Layer 4: plan cross-review primitives — errors, tier normalization, config resolution.

No same-layer dependencies; imports only Layer 2 policy/config modules and stdlib.
"""

from __future__ import annotations

import time
from pathlib import Path

from synodx.runtime.evidence.capability_evidence_tiers import normalize_capability_tier, resolve_item_taxonomy_version
from synodx.policy.config.layered_config_manager import LayeredConfigError, default_project_config_path, load_effective_config, read_project_layer_config
from synodx.policy.plan_review.plan_cross_review_policy import CROSS_REVIEW_MODES, reject_advisory_in_formal_seat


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
    record: dict, *, strict_tier_s1: bool = False
) -> str:
    """Canonicalize a roster tier; formal writes pass ``strict_tier_s1=True``."""
    tier = _normalized_roster_tier(record)
    if strict_tier_s1:
        if tier != "tier_s1":
            raise PlanCrossReviewEngineError("r2_seat_roster_invalid_tier")
        return tier
    if tier not in ("tier_s1", "tier_s2"):
        raise PlanCrossReviewEngineError("r2_seat_roster_invalid_tier")
    return tier


def _validate_formal_submission_tiers(plan: dict) -> None:
    """Every formal R1/R2 submission must resolve to canonical tier_s1."""
    for key in ("r1_submissions", "r2_submissions"):
        for submission in plan.get(key) or ():
            if (not isinstance(submission, dict)
                    or _normalized_roster_tier(submission) != "tier_s1"):
                raise PlanCrossReviewEngineError("formal_submission_invalid_tier")


def _validate_r2_roster_tiers(plan: dict) -> None:
    """Every formal R2 roster seat must resolve to canonical tier_s1."""
    roster = plan.get("r2_seat_roster")
    if not isinstance(roster, dict):
        return
    for entry in roster.values():
        if (not isinstance(entry, dict)
                or _normalized_roster_tier(entry) != "tier_s1"):
            raise PlanCrossReviewEngineError("r2_seat_roster_invalid_tier")


def _formal_seat_tier_ok(item: dict) -> bool:
    """Legacy seat refs without a tier rely on ledger verification when present."""
    if item.get("capability_tier") is None:
        return True
    try:
        return _normalized_roster_tier(item) == "tier_s1"
    except PlanCrossReviewEngineError:
        return False


def _normalize_required_seats(required_seats: list[str] | tuple[str, ...]) -> list[str]:
    if not isinstance(required_seats, (list, tuple)):
        raise PlanCrossReviewEngineError("invalid_required_seats")
    seats = [_require_text(item, "invalid_required_seats") for item in required_seats]
    for seat in seats:
        reject_advisory_in_formal_seat(seat)
    if len(set(seats)) != len(seats):
        raise PlanCrossReviewEngineError("duplicate_required_seats")
    if len(seats) < 2:
        raise PlanCrossReviewEngineError("insufficient_required_seats")
    return seats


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
