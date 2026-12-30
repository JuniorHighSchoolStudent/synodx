"""Layer 2: routine small-package risk-tiered review scope policy & fail-closed escalation."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.runtime.evidence.capability_evidence_tiers import (
    AUDIT_RANK,
    CURRENT_TIER_TAXONOMY_VERSION,
    normalize_capability_tier,
    parse_tier_taxonomy_version,
)

VALID_REVIEW_SCOPES = frozenset({"major", "routine"})
ROUTINE_ALLOWED_MIN_TIERS = frozenset({"tier_s1", "tier_s2"})
ROUTINE_ALLOWED_CROSS_MODES = frozenset({"on_disagreement", "always"})
DEFAULT_ROUTINE_MAX_WRITE_SET_FILES = 8
MAX_ROUTINE_WRITE_SET_LIMIT = 64
_MAJOR_ROLE_MIN_TIERS = {"REVIEW": "tier_s1", "SUP": "tier_s1"}
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")

# Minimal Layer-2 floor of core governance/gate files; Layer-6 callers pass live CORE_GATE_FILES to union.
DEFAULT_CORE_GATE_PATHS: frozenset[str] = frozenset({
    "AGENTS.md",
    "pyproject.toml",
    ".github/workflows/ci.yml",
    "synodx/policy/plan_review/routine_review_scope_policy.py",
    "synodx/orchestration/plan_review/plan_review_gate_checker.py",
    "synodx/orchestration/sessions/handshake_evidence_verifier.py",
    "synodx/interfaces/cli/dispatch_working_tree_scope.py",
    "synodx/interfaces/cli/dispatch_working_tree_runner.py",
    "synodx/interfaces/governance/verification.py",
    "synodx/interfaces/governance/verification_helpers.py",
    "synodx/interfaces/governance/verify_change_routing.py",
    "synodx/interfaces/governance/verify_shard_runner.py",
    "synodx/interfaces/governance/gate_plan_and_policy.py",
    "synodx/interfaces/governance/arch_layer_catalog.py",
    "synodx/interfaces/governance/code_size_and_bloat_gate.py",
    "synodx/interfaces/governance/semantic_ssot_gate.py",
})


class RoutineReviewScopePolicyError(ValueError):
    """Deterministic validation error for routine review scope policy."""

    code: str

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(message or code)


def default_routine_package_review_policy() -> dict:
    return {
        "enabled": True,
        "plan_cross_review_mode": "on_disagreement",
        "audit_role_min_tiers": {"REVIEW": "tier_s2", "SUP": "tier_s2"},
        "max_write_set_files": DEFAULT_ROUTINE_MAX_WRITE_SET_FILES,
    }


def _normalize_role_min_tiers(raw: object, *, taxonomy_version: int) -> dict[str, str]:
    defaults = default_routine_package_review_policy()["audit_role_min_tiers"]
    if raw is None:
        return dict(defaults)
    if not isinstance(raw, Mapping):
        raise RoutineReviewScopePolicyError("routine_package_review_policy_invalid")
    unknown = set(raw.keys()) - {"REVIEW", "SUP"}
    if unknown:
        raise RoutineReviewScopePolicyError("routine_package_review_policy_invalid")
    out = dict(defaults)
    for role in ("REVIEW", "SUP"):
        if role not in raw or raw[role] is None:
            continue
        val = raw[role]
        if not isinstance(val, str) or not val.strip():
            raise RoutineReviewScopePolicyError("routine_package_review_policy_invalid")
        norm = normalize_capability_tier(val.strip(), taxonomy_version=taxonomy_version)
        if norm not in ROUTINE_ALLOWED_MIN_TIERS:
            raise RoutineReviewScopePolicyError("routine_package_review_policy_invalid")
        out[role] = norm
    return out


def normalize_routine_package_review_policy(
    raw: object,
    *,
    taxonomy_version: int = CURRENT_TIER_TAXONOMY_VERSION,
) -> dict:
    ver = parse_tier_taxonomy_version(
        taxonomy_version, default=CURRENT_TIER_TAXONOMY_VERSION
    )
    base = default_routine_package_review_policy()
    if raw is None:
        return base
    if not isinstance(raw, Mapping):
        raise RoutineReviewScopePolicyError("routine_package_review_policy_invalid")
    allowed_keys = {
        "enabled", "plan_cross_review_mode",
        "audit_role_min_tiers", "max_write_set_files",
    }
    if set(raw.keys()) - allowed_keys:
        raise RoutineReviewScopePolicyError("routine_package_review_policy_invalid")
    enabled = raw.get("enabled", base["enabled"])
    if type(enabled) is not bool:
        raise RoutineReviewScopePolicyError("routine_package_review_policy_invalid")
    mode = raw.get("plan_cross_review_mode", base["plan_cross_review_mode"])
    if not isinstance(mode, str) or mode not in ROUTINE_ALLOWED_CROSS_MODES:
        raise RoutineReviewScopePolicyError("routine_package_review_policy_invalid")
    max_files = raw.get("max_write_set_files", base["max_write_set_files"])
    if type(max_files) is not int or max_files < 1 or max_files > MAX_ROUTINE_WRITE_SET_LIMIT:
        raise RoutineReviewScopePolicyError("routine_package_review_policy_invalid")
    role_tiers = _normalize_role_min_tiers(
        raw.get("audit_role_min_tiers"), taxonomy_version=ver
    )
    return {
        "enabled": enabled,
        "plan_cross_review_mode": mode,
        "audit_role_min_tiers": role_tiers,
        "max_write_set_files": max_files,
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


def _is_directory_prefix_write_set(
    raw_write_set: object,
    norm_ws: Sequence[str],
    *,
    project_root: str | Path | None = None,
) -> bool:
    raw_items: Sequence[object] = (
        raw_write_set.split(",") if isinstance(raw_write_set, str)
        else (raw_write_set if isinstance(raw_write_set, Sequence) and not isinstance(raw_write_set, (bytes, bytearray)) else ())
    )
    for raw in raw_items:
        if isinstance(raw, str) and raw.strip().endswith(("/", "\\")):
            return True
    root_path = Path(project_root).resolve() if project_root is not None else None
    for rel in norm_ws:
        base = rel.rsplit("/", 1)[-1]
        if not Path(base).suffix:
            return True
        if root_path is not None:
            cand = (root_path / rel).resolve(strict=False)
            if (cand == root_path or root_path in cand.parents) and cand.is_dir():
                return True
    return False


def _matches_protected_path(rel_path: str, patterns: Sequence[object]) -> bool:
    rel_cf = rel_path.casefold()
    for raw in patterns or ():
        if not isinstance(raw, str) or not raw.strip():
            continue
        pat = _norm_pattern(raw)
        if not pat:
            continue
        pat_cf = pat.casefold()
        if rel_cf == pat_cf or rel_cf.startswith(pat_cf + "/") or pat_cf.startswith(rel_cf + "/"):
            return True
        if any(ch in pat_cf for ch in "*?[") and fnmatch.fnmatchcase(rel_cf, pat_cf):
            return True
    return False


def _major_result(
    requested: str, *, escalated: bool = False,
    reason: str | None = None, normalized_ws: list[str] | None = None,
) -> dict:
    return {
        "requested_scope": requested, "effective_scope": "major",
        "escalated_from_routine": escalated, "escalation_reason": reason,
        "effective_cross_review_mode": "always",
        "effective_audit_role_min_tiers": dict(_MAJOR_ROLE_MIN_TIERS),
        "normalized_write_set": list(normalized_ws or ()),
    }


def resolve_effective_review_scope(
    effective_config: Mapping | None, *, requested_scope: str = "major",
    raw_write_set: object = None,
    core_gate_files: Sequence[str] | set[str] | frozenset[str] | None = None,
    project_root: str | Path | None = None,
) -> dict:
    """Resolve effective review scope with deterministic fail-closed escalation."""
    if not isinstance(requested_scope, str) or requested_scope not in VALID_REVIEW_SCOPES:
        raise RoutineReviewScopePolicyError("invalid_review_scope")
    cfg = effective_config if isinstance(effective_config, Mapping) else {}
    norm_ws, ws_err = validate_raw_write_set(raw_write_set)
    if requested_scope == "major":
        return _major_result("major", normalized_ws=norm_ws if ws_err is None else [])
    policy = normalize_routine_package_review_policy(cfg.get("routine_package_review_policy"))
    if policy["enabled"] is not True:
        return _major_result("routine", escalated=True, reason="routine_policy_disabled", normalized_ws=norm_ws)
    if ws_err is not None:
        return _major_result("routine", escalated=True, reason=ws_err)
    if len(norm_ws) > int(policy["max_write_set_files"]):
        return _major_result("routine", escalated=True, reason="write_set_exceeds_routine_limit", normalized_ws=norm_ws)
    protected = cfg.get("protected_paths") or ()
    if any(_matches_protected_path(path, protected) for path in norm_ws):
        return _major_result("routine", escalated=True, reason="touches_protected_path", normalized_ws=norm_ws)
    core_union_cf = {_norm_pattern(p).casefold() for p in DEFAULT_CORE_GATE_PATHS}
    for item in core_gate_files or ():
        if isinstance(item, str) and item.strip():
            core_union_cf.add(_norm_pattern(item).casefold())
    if any(
        (p_cf := path.casefold()) in core_union_cf
        or any(cg.startswith(p_cf + "/") or p_cf.startswith(cg + "/") for cg in core_union_cf)
        for path in norm_ws
    ):
        return _major_result("routine", escalated=True, reason="touches_core_gate_file", normalized_ws=norm_ws)
    if _is_directory_prefix_write_set(raw_write_set, norm_ws, project_root=project_root):
        return _major_result("routine", escalated=True, reason="directory_write_set_requires_major", normalized_ws=norm_ws)
    return {
        "requested_scope": "routine", "effective_scope": "routine",
        "escalated_from_routine": False, "escalation_reason": None,
        "effective_cross_review_mode": policy["plan_cross_review_mode"],
        "effective_audit_role_min_tiers": dict(policy["audit_role_min_tiers"]),
        "normalized_write_set": norm_ws,
    }


def compute_review_scope_binding_digest(
    effective_config: Mapping,
    *,
    governance_digest: str | None = None,
    core_gate_files: Sequence[str] | set[str] | frozenset[str] | None = None,
) -> str:
    """Compute freeze-time scope-binding digest including protected_paths & core_gate_files."""
    if governance_digest is None:
        from synodx.policy.config.config_governance_digest import (
            compute_effective_governance_policy_digest,
        )
        gov = compute_effective_governance_policy_digest(effective_config)
    else:
        gov = str(governance_digest)
    protected = sorted({
        _norm_pattern(str(p)) for p in (effective_config.get("protected_paths") or ())
        if isinstance(p, str) and p.strip()
    })
    routine = normalize_routine_package_review_policy(
        effective_config.get("routine_package_review_policy")
    )
    core_union = sorted(
        set(DEFAULT_CORE_GATE_PATHS)
        | {_norm_pattern(str(p)) for p in (core_gate_files or ()) if isinstance(p, str) and p.strip()}
    )
    payload = {
        "governance_digest": gov,
        "protected_paths": protected,
        "routine_package_review_policy": routine,
        "plan_cross_review_mode": str(effective_config.get("plan_cross_review_mode") or "on_disagreement"),
        "audit_role_min_tiers": dict(sorted((effective_config.get("audit_role_min_tiers") or {}).items())),
        "core_gate_files_sha256": hashlib.sha256("\n".join(core_union).encode("utf-8")).hexdigest(),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def resolve_record_role_min_tiers(record: Mapping | None) -> dict[str, str]:
    """Extract canonical per-role min tiers from a plan record or receipt (legacy -> tier_s1)."""
    if not isinstance(record, Mapping):
        return dict(_MAJOR_ROLE_MIN_TIERS)
    scope = record.get("review_scope")
    if scope != "routine":
        return dict(_MAJOR_ROLE_MIN_TIERS)
    raw = record.get("effective_audit_role_min_tiers")
    if not isinstance(raw, Mapping):
        return dict(_MAJOR_ROLE_MIN_TIERS)
    return _normalize_role_min_tiers(raw, taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION)


def min_tier_for_seat(seat: str, role_min_tiers: Mapping[str, str] | None) -> str:
    """Resolve one seat's canonical minimum tier (REVIEW* / SUP* / ADVISORY* -> tier_s1|tier_s2)."""
    tiers = role_min_tiers if isinstance(role_min_tiers, Mapping) else _MAJOR_ROLE_MIN_TIERS
    upper = str(seat or "").strip().upper()
    if upper.startswith("SUP"):
        cand = tiers.get("SUP", "tier_s1")
    elif upper.startswith("REVIEW"):
        cand = tiers.get("REVIEW", "tier_s1")
    elif ADVISORY_ROLE_RE.fullmatch(str(seat or "").strip()):
        rev = tiers.get("REVIEW", "tier_s1")
        sup = tiers.get("SUP", "tier_s1")
        cand = min((rev, sup), key=lambda t: AUDIT_RANK.get(t, AUDIT_RANK["tier_s1"]))
    else:
        cand = "tier_s1"
    return cand if cand in ROUTINE_ALLOWED_MIN_TIERS else "tier_s1"


def allowed_tiers_for_seat(seat: str, role_min_tiers: Mapping[str, str] | None) -> tuple[str, ...]:
    floor = min_tier_for_seat(seat, role_min_tiers)
    return ("tier_s1", "tier_s2") if floor == "tier_s2" else ("tier_s1",)


def expand_seat_min_tiers(
    seats: Sequence[str], role_min_tiers: Mapping[str, str] | None
) -> dict[str, str]:
    return {str(seat): min_tier_for_seat(str(seat), role_min_tiers) for seat in seats}


def plan_requires_r2_cross_review(
    plan_rec: Mapping,
    effective: Mapping,
    *,
    core_gate_files: Sequence[str] | set[str] | frozenset[str] | None = None,
    project_root: str | Path | None = None,
) -> bool:
    """True when verified frozen plan_rec + current effective config require complete R2."""
    if not isinstance(plan_rec, Mapping):
        return True
    if plan_rec.get("cross_review_mode") == "always":
        return True
    if isinstance(plan_rec.get("r2_seat_roster"), Mapping) and plan_rec.get("r2_seat_roster"):
        return True
    scope = plan_rec.get("review_scope")
    if scope == "routine":
        anchor = plan_rec.get("anchor") if isinstance(plan_rec.get("anchor"), Mapping) else {}
        resolved = resolve_effective_review_scope(
            effective,
            requested_scope="routine",
            raw_write_set=anchor.get("write_set"),
            core_gate_files=core_gate_files,
            project_root=project_root,
        )
        return resolved["effective_cross_review_mode"] == "always"
    return str(effective.get("plan_cross_review_mode") or "") == "always"
