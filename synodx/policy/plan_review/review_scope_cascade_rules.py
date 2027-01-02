"""Layer 2: 4-tier review-scope cascade constants, seat/invariant validators, and manifest write-set inspection."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence

from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.runtime.evidence.capability_evidence_tiers import AUDIT_RANK

VALID_REVIEW_SCOPES: frozenset[str] = frozenset({"major", "milestone", "routine"})
REVIEW_SCOPE_RANK: dict[str, int] = {"routine": 1, "milestone": 2, "major": 3}
VALID_REVIEW_DEPTHS: frozenset[str] = frozenset({"lightweight", "deep"})
DEFAULT_MILESTONE_MAX_WRITE_SET_FILES = 24
MAJOR_ROLE_MIN_TIERS: dict[str, str] = {"REVIEW": "tier_s1", "SUP": "tier_s1"}

_REVIEW_SEAT_RE = re.compile(r"^REVIEW(?:-[A-Za-z0-9_]+)?$", re.IGNORECASE)
_SUP_SEAT_RE = re.compile(r"^SUP(?:-[A-Za-z0-9_]+)?$", re.IGNORECASE)
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")

# Single Layer-2 SSOT for review-scope escalation across all plan-review consumers
# (without modifying verification_helpers.CORE_GATE_FILES used by verify --changed).
REVIEW_SCOPE_CORE_GATE_PATHS: frozenset[str] = frozenset({
    "AGENTS.md",
    "pyproject.toml",
    ".github/workflows/ci.yml",
    ".synodx/doc-governance-policy.json",
    "synodx/__init__.py",
    "tests/__init__.py",
    "synodx/runtime/git_metric_diff.py",
    "synodx/policy/plan_review/review_scope_cascade_rules.py",
    "synodx/policy/plan_review/routine_review_scope_policy.py",
    "synodx/policy/plan_review/working_tree_quorum_rules.py",
    "synodx/orchestration/plan_review/plan_review_gate_checker.py",
    "synodx/orchestration/plan_review/plan_review_scope_binding.py",
    "synodx/orchestration/sessions/handshake_evidence_verifier.py",
    "synodx/telemetry/watchdog/headless_watchdog_helpers.py",
    "synodx/interfaces/cli/cli.py",
    "synodx/interfaces/cli/dispatch_working_tree_scope.py",
    "synodx/interfaces/cli/dispatch_working_tree_runner.py",
    "synodx/interfaces/governance/verification.py",
    "synodx/interfaces/governance/verification_helpers.py",
    "synodx/interfaces/governance/verify_change_routing.py",
    "synodx/interfaces/governance/verify_shard_runner.py",
    "synodx/interfaces/governance/gate_plan_and_policy.py",
    "synodx/interfaces/governance/arch_layer_catalog.py",
    "synodx/interfaces/governance/arch_doc_sync_auditor.py",
    "synodx/interfaces/governance/code_size_and_bloat_gate.py",
    "synodx/interfaces/governance/semantic_ssot_gate.py",
})


class RoutineReviewScopePolicyError(ValueError):
    """Deterministic validation error for review scope cascade policy."""

    code: str

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(message or code)


def is_canonical_review_seat(seat: str) -> bool:
    return bool(_REVIEW_SEAT_RE.fullmatch(str(seat or "").strip()))


def is_canonical_supervisor_seat(seat: str) -> bool:
    return bool(_SUP_SEAT_RE.fullmatch(str(seat or "").strip()))


_ADVISORY_COMPLETED_VERDICTS: tuple[str, ...] = ("PASS", "CLEAR", "CONCERNS")


def expected_verdicts_for_role(role: str) -> tuple[str, tuple[str, ...]]:
    text = str(role or "").strip()
    if ADVISORY_ROLE_RE.fullmatch(text):
        return "ADVISORY_VERDICT: ", _ADVISORY_COMPLETED_VERDICTS
    if is_canonical_review_seat(text):
        return "VERDICT: ", ("PASS", "CHANGES_REQUESTED")
    if is_canonical_supervisor_seat(text):
        return "VERDICT: ", ("SUPPORT", "BLOCK")
    return "VERDICT: ", ()


def is_passing_verdict_for_role(role: str, verdict: str) -> bool:
    text, v = str(role or "").strip(), str(verdict or "").strip().upper()
    if ADVISORY_ROLE_RE.fullmatch(text):
        return v in _ADVISORY_COMPLETED_VERDICTS
    if is_canonical_review_seat(text):
        return v == "PASS"
    return v == "SUPPORT" if is_canonical_supervisor_seat(text) else False


def classify_seat_row(seat: Mapping) -> tuple[str | None, str | None]:
    if not isinstance(seat, Mapping):
        return None, "review_receipt_integrity_failed"
    role = str(seat.get("role") or "").strip()
    if ADVISORY_ROLE_RE.fullmatch(role):
        vw = seat.get("voting_weight")
        if seat.get("advisory_only") is True and type(vw) is int and vw == 0:
            return "advisory", None
        return None, "review_receipt_integrity_failed"
    if is_canonical_review_seat(role) or is_canonical_supervisor_seat(role):
        vw = seat.get("voting_weight", 1)
        if seat.get("advisory_only") is not True and type(vw) is int and vw == 1:
            return "formal", None
    return None, "review_receipt_integrity_failed"


def validate_formal_plan_seats(
    seats: object,
    *,
    min_formal_seats: int = 2,
    require_supervisor: bool = False,
) -> list[str]:
    """Validate formal seat list for duplicates, advisory rejection, count, and role composition."""
    if not isinstance(seats, (list, tuple)) or not seats:
        raise RoutineReviewScopePolicyError("insufficient_required_seats")
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in seats:
        if not isinstance(raw, str) or not raw.strip():
            raise RoutineReviewScopePolicyError("invalid_required_seats")
        seat = raw.strip()
        if ADVISORY_ROLE_RE.fullmatch(seat):
            raise RoutineReviewScopePolicyError("advisory_seat_forbidden_in_formal_quorum")
        if seat in seen:
            raise RoutineReviewScopePolicyError("duplicate_required_seats")
        seen.add(seat)
        normalized.append(seat)
    floor = max(1, int(min_formal_seats))
    if len(normalized) < floor:
        raise RoutineReviewScopePolicyError("insufficient_required_seats")
    if len(normalized) == 1 and not is_canonical_review_seat(normalized[0]):
        raise RoutineReviewScopePolicyError("single_reviewer_must_be_review_role")
    if require_supervisor:
        has_rev = any(is_canonical_review_seat(seat) for seat in normalized)
        has_sup = any(is_canonical_supervisor_seat(seat) for seat in normalized)
        if not (has_rev and has_sup):
            raise RoutineReviewScopePolicyError("major_requires_reviewer_and_supervisor")
    return normalized


def validate_plan_scope_invariants(
    *,
    review_scope: object,
    review_depth: object,
    min_formal_seats: object,
    cross_review_mode: object,
    required_seats: object,
    state: object = None,
    has_r2_roster: bool = False,
    has_r2_data: bool = False,
    role_min_tiers: Mapping[str, str] | None = None,
    validated_shortage: bool = False,
    require_major_supervisor: bool | None = None,
) -> list[str]:
    """Validate cross-field invariants across review_scope, depth, seat count, roles, and R2."""
    if review_scope is not None and (
        not isinstance(review_scope, str) or review_scope not in VALID_REVIEW_SCOPES
    ):
        raise RoutineReviewScopePolicyError("invalid_review_scope")
    if review_depth is not None and (
        not isinstance(review_depth, str) or review_depth not in VALID_REVIEW_DEPTHS
    ):
        raise RoutineReviewScopePolicyError("invalid_review_depth")
    if min_formal_seats is not None and (
        type(min_formal_seats) is not int or min_formal_seats < 1
    ):
        raise RoutineReviewScopePolicyError("invalid_min_formal_seats")
    if review_scope in (None, "major"):
        if review_depth not in (None, "deep"):
            raise RoutineReviewScopePolicyError("review_depth_scope_mismatch")
        if min_formal_seats is not None and min_formal_seats < 2:
            raise RoutineReviewScopePolicyError("single_reviewer_forbidden_for_major")
        if (review_scope == "major" and role_min_tiers is not None
                and dict(role_min_tiers) != MAJOR_ROLE_MIN_TIERS and not validated_shortage):
            raise RoutineReviewScopePolicyError("invalid_review_scope")
    elif review_scope == "routine":
        if review_depth not in (None, "lightweight"):
            raise RoutineReviewScopePolicyError("review_depth_scope_mismatch")
    elif review_scope == "milestone":
        if review_depth != "deep":
            raise RoutineReviewScopePolicyError("review_depth_scope_mismatch")
    enforce_major_sup = (
        require_major_supervisor
        if require_major_supervisor is not None
        else (
            review_scope == "major"
            and (review_depth is not None or min_formal_seats is not None)
        )
    )
    seats = validate_formal_plan_seats(
        required_seats, min_formal_seats=1, require_supervisor=bool(enforce_major_sup and not validated_shortage),
    )
    is_two_seat_mode = (
        review_scope in (None, "major")
        or cross_review_mode == "always"
        or state == "r2_cross"
        or has_r2_roster
        or has_r2_data
    )
    seat_floor = max(2 if is_two_seat_mode else 1, int(min_formal_seats or 1))
    if len(seats) < seat_floor:
        raise RoutineReviewScopePolicyError("insufficient_required_seats")
    if len(seats) == 1:
        expected_depth = "lightweight" if review_scope == "routine" else "deep"
        if review_scope not in ("routine", "milestone"):
            raise RoutineReviewScopePolicyError("single_reviewer_forbidden_for_major")
        if min_formal_seats != 1 or review_depth != expected_depth:
            raise RoutineReviewScopePolicyError("single_reviewer_policy_mismatch")
        if cross_review_mode != "on_disagreement":
            raise RoutineReviewScopePolicyError("single_reviewer_requires_on_disagreement")
        if state == "r2_cross" or has_r2_roster or has_r2_data:
            raise RoutineReviewScopePolicyError("single_reviewer_r2_forbidden")
    return seats


def _stricter_tier(tier_a: str | None, tier_b: str | None) -> str:
    left = str(tier_a or "tier_s1")
    right = str(tier_b or "tier_s1")
    rank_l = AUDIT_RANK.get(left, AUDIT_RANK["tier_s1"])
    rank_r = AUDIT_RANK.get(right, AUDIT_RANK["tier_s1"])
    return left if rank_l >= rank_r else right


def merge_stricter_scope_requirements(req_a: Mapping, req_b: Mapping) -> dict:
    """Merge two review-scope requirement envelopes fail-closed per dimension."""
    scope_a = str(req_a.get("effective_scope") or req_a.get("review_scope") or "major")
    scope_b = str(req_b.get("effective_scope") or req_b.get("review_scope") or "major")
    rank_a = REVIEW_SCOPE_RANK.get(scope_a, REVIEW_SCOPE_RANK["major"])
    rank_b = REVIEW_SCOPE_RANK.get(scope_b, REVIEW_SCOPE_RANK["major"])
    merged_scope = scope_a if rank_a >= rank_b else scope_b
    tiers_a = req_a.get("effective_audit_role_min_tiers") or {}
    tiers_b = req_b.get("effective_audit_role_min_tiers") or {}
    merged_tiers = {
        role: _stricter_tier(
            tiers_a.get(role) if isinstance(tiers_a, Mapping) else None,
            tiers_b.get(role) if isinstance(tiers_b, Mapping) else None,
        )
        for role in ("REVIEW", "SUP")
    }
    if merged_scope == "major":
        merged_tiers = dict(MAJOR_ROLE_MIN_TIERS)
    require_r2 = bool(
        req_a.get("require_r2")
        or req_a.get("effective_cross_review_mode") == "always"
        or req_b.get("require_r2")
        or req_b.get("effective_cross_review_mode") == "always"
    )
    min_a = int(req_a.get("min_formal_seats") or (2 if scope_a == "major" else 1))
    min_b = int(req_b.get("min_formal_seats") or (2 if scope_b == "major" else 1))
    merged_min = max(min_a, min_b, 2 if (merged_scope == "major" or require_r2) else 1)
    return {
        "effective_scope": merged_scope,
        "effective_audit_role_min_tiers": merged_tiers,
        "require_r2": require_r2,
        "min_formal_seats": merged_min,
    }


def _normalize_single_rel_path(item: object) -> str | None:
    if not isinstance(item, str):
        return None
    if not item or item != item.strip() or not item.strip():
        return None
    if _CTRL_RE.search(item) or "\x00" in item:
        return None
    if _WINDOWS_DRIVE_RE.match(item) or item.startswith(("/", "\\")) or os.path.isabs(item):
        return None
    posix = item.replace("\\", "/")
    while posix.startswith("./"):
        posix = posix[2:]
    posix = posix.rstrip("/")
    if not posix or "//" in posix:
        return None
    parts = posix.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return "/".join(parts)


def validate_raw_write_set(raw_write_set: object) -> tuple[list[str], str | None]:
    """Validate raw write_set BEFORE any lossy filtering; return (normalized, err_code)."""
    if raw_write_set is None:
        return [], "write_set_missing"
    if isinstance(raw_write_set, str):
        if not raw_write_set.strip():
            return [], "write_set_missing"
        items: Sequence[object] = raw_write_set.split(",")
    elif isinstance(raw_write_set, Sequence) and not isinstance(raw_write_set, (bytes, bytearray)):
        if len(raw_write_set) == 0:
            return [], "write_set_missing"
        items = raw_write_set
    else:
        return [], "write_set_unsafe_path"
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in items:
        clean = _normalize_single_rel_path(raw)
        if clean is None:
            return [], "write_set_unsafe_path"
        key = clean.casefold()
        if key not in seen:
            seen.add(key)
            normalized.append(clean)
    if not normalized:
        return [], "write_set_missing"
    return normalized, None


def _norm_pattern(raw: str) -> str:
    text = raw.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.rstrip("/")


def _norm_ws_list(raw: object) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(x).strip().replace("\\", "/") for x in raw if isinstance(x, str) and str(x).strip()]


def _ws_covered_by(items: Sequence[str], allowed: Sequence[str]) -> bool:
    allow_cf = [a.rstrip("/").casefold() for a in allowed if a.strip()]
    for item in items:
        i_cf = item.rstrip("/").casefold()
        if not any(i_cf == a or i_cf.startswith(a + "/") for a in allow_cf):
            return False
    return True


def _extract_commit_file_paths(raw: object) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        vals = (item,) if isinstance(item, str) else (
            (item.get("path"), item.get("old_path")) if isinstance(item, Mapping) else ()
        )
        out.extend(v.strip().replace("\\", "/") for v in vals if isinstance(v, str) and v.strip())
    return out


def inspect_manifest_write_set(
    manifest: Mapping | None,
) -> tuple[list[str] | None, list[str] | None, list[str]]:
    """Extract (declared_ws, union_ws, consistency_reasons) from an execution manifest.

    Preserves exact baseline semantics:
    - ``union_ws`` is the sorted unique union of top-level ``write_set``,
      dict-shaped ``work_packages[*].write_set``, and ``commits[*].files``
      (``str`` or dict ``path``/``old_path``), or ``None`` when empty.
    - ``declared_ws`` is ``union_ws`` when top-level or work-package write sets
      are declared, else ``None`` (including commit-only manifests).
    - ``consistency_reasons`` lists internal coverage violations in order.
    """
    if not isinstance(manifest, Mapping):
        return None, None, []
    top_ws = _norm_ws_list(manifest.get("write_set"))
    wp_map = manifest.get("work_packages")
    wp_ws = [
        path
        for cfg in (wp_map.values() if isinstance(wp_map, Mapping) else ())
        if isinstance(cfg, Mapping)
        for path in _norm_ws_list(cfg.get("write_set"))
    ]
    commit_files = [
        path
        for entry in (manifest.get("commits") or ())
        if isinstance(entry, Mapping)
        for path in _extract_commit_file_paths(entry.get("files"))
    ]
    reasons: list[str] = []
    if top_ws and commit_files and not _ws_covered_by(commit_files, top_ws):
        reasons.append("manifest_write_set_commit_mismatch")
    if top_ws and wp_ws and not _ws_covered_by(wp_ws, top_ws):
        reasons.append("manifest_write_set_wp_mismatch")
    if wp_ws and commit_files and not _ws_covered_by(commit_files, wp_ws):
        reasons.append("manifest_write_set_commit_mismatch")
    union_ws = sorted({*top_ws, *wp_ws, *commit_files}) or None
    declared_ws = union_ws if (top_ws or wp_ws) else None
    return declared_ws, union_ws, reasons


def is_advisory_only_code_scope_eligible(effective: Mapping | None, scope_res: Mapping | None) -> bool:
    """True when an L1 routine code audit is authorized for zero-paid advisory-only fast-path."""
    cfg = effective if isinstance(effective, Mapping) else {}
    strat = str(cfg.get("audit_quorum_shortage_strategy") or "strict_hold").strip()
    hold_lock = cfg.get("s1_review_mode") not in ("dual_s1", "dual_s1_or_mixed") and strat in ("strict_hold", "hold")
    return bool(
        isinstance(scope_res, Mapping) and not hold_lock
        and cfg.get("advisory_seats_enabled", True) is not False
        and scope_res.get("effective_scope") == "routine" and scope_res.get("escalated_to_major") is not True
        and scope_res.get("routine_code_review_mode") == "advisory_only" and scope_res.get("code_min_formal_seats") == 0
    )
