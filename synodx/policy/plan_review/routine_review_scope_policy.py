"""Layer 2: routine small-package risk-tiered review scope policy & fail-closed escalation."""

from __future__ import annotations

import fnmatch
import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.policy.plan_review.plan_shortage import SCOPED_TIER_POLICIES, resolve_scoped_tier_policy
from synodx.policy.plan_review.review_scope_cascade_rules import (
    DEFAULT_MILESTONE_MAX_WRITE_SET_FILES,
    MAJOR_ROLE_MIN_TIERS,
    REVIEW_SCOPE_CORE_GATE_PATHS,
    REVIEW_SCOPE_RANK,
    RoutineReviewScopePolicyError,
    VALID_REVIEW_DEPTHS,
    VALID_REVIEW_SCOPES,
    _norm_pattern,
    _normalize_single_rel_path,
    validate_raw_write_set,
)
from synodx.runtime.evidence.capability_evidence_tiers import (
    AUDIT_RANK,
    CURRENT_TIER_TAXONOMY_VERSION,
    normalize_capability_tier,
    parse_tier_taxonomy_version,
)
from synodx.runtime.git_metric_diff import detect_pure_metric_sync_evidence

ROUTINE_ALLOWED_MIN_TIERS = frozenset({"tier_s1", "tier_s2"})
ROUTINE_ALLOWED_CROSS_MODES = frozenset({"on_disagreement", "always"})
ROUTINE_ALLOWED_PLAN_MODES = frozenset({"formal", "advisory_only"})
ROUTINE_ALLOWED_MIN_FORMAL_SEATS = frozenset({1, 2})
DEFAULT_ROUTINE_MAX_WRITE_SET_FILES = 8
MAX_ROUTINE_WRITE_SET_LIMIT = 64
_MAJOR_ROLE_MIN_TIERS = dict(MAJOR_ROLE_MIN_TIERS)

# Re-exported Layer-2 SSOT for review-scope escalation across all plan-review consumers.
DEFAULT_CORE_GATE_PATHS: frozenset[str] = REVIEW_SCOPE_CORE_GATE_PATHS


def default_routine_package_review_policy() -> dict:
    return {
        "enabled": True, "plan_cross_review_mode": "on_disagreement",
        "audit_role_min_tiers": {"REVIEW": "tier_s2", "SUP": "tier_s2"},
        "max_write_set_files": DEFAULT_ROUTINE_MAX_WRITE_SET_FILES,
        "min_formal_seats": 2, "milestone_enabled": False,
        "milestone_max_write_set_files": DEFAULT_MILESTONE_MAX_WRITE_SET_FILES,
        "milestone_min_formal_seats": 2,
        "allow_working_tree_metric_sync_exemption": False,
        "routine_plan_review_mode": "formal", "routine_code_review_mode": "formal",
        "prevent_routine_s1_spillover": False,
        "l1_tier_policy": "legacy", "l2_tier_policy": "legacy",
        "l1_allow_paid": True, "l2_allow_paid": True,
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


def normalize_routine_package_review_policy(raw: object, *, taxonomy_version: int = CURRENT_TIER_TAXONOMY_VERSION) -> dict:
    ver = parse_tier_taxonomy_version(taxonomy_version, default=CURRENT_TIER_TAXONOMY_VERSION)
    base = default_routine_package_review_policy()
    if raw is None:
        return base
    if not isinstance(raw, Mapping):
        raise RoutineReviewScopePolicyError("routine_package_review_policy_invalid")
    allowed_keys = set(base.keys())
    if set(raw.keys()) - allowed_keys:
        raise RoutineReviewScopePolicyError("routine_package_review_policy_invalid")
    bools = {k: raw.get(k, base[k]) for k in (
        "enabled", "milestone_enabled", "allow_working_tree_metric_sync_exemption",
        "prevent_routine_s1_spillover", "l1_allow_paid", "l2_allow_paid",
    )}
    if any(type(v) is not bool for v in bools.values()):
        raise RoutineReviewScopePolicyError("routine_package_review_policy_invalid")
    mode = raw.get("plan_cross_review_mode", base["plan_cross_review_mode"])
    plan_mode = raw.get("routine_plan_review_mode", base["routine_plan_review_mode"])
    code_mode = raw.get("routine_code_review_mode", base["routine_code_review_mode"])
    l1_tp = raw.get("l1_tier_policy", base["l1_tier_policy"])
    l2_tp = raw.get("l2_tier_policy", base["l2_tier_policy"])
    max_files = raw.get("max_write_set_files", base["max_write_set_files"])
    milestone_max = raw.get("milestone_max_write_set_files", base["milestone_max_write_set_files"])
    min_seats = raw.get("min_formal_seats", base["min_formal_seats"])
    milestone_min_seats = raw.get("milestone_min_formal_seats", base["milestone_min_formal_seats"])
    if (not isinstance(mode, str) or mode not in ROUTINE_ALLOWED_CROSS_MODES
            or not isinstance(plan_mode, str) or plan_mode not in ROUTINE_ALLOWED_PLAN_MODES
            or not isinstance(code_mode, str) or code_mode not in ROUTINE_ALLOWED_PLAN_MODES
            or not isinstance(l1_tp, str) or l1_tp not in SCOPED_TIER_POLICIES
            or not isinstance(l2_tp, str) or l2_tp not in SCOPED_TIER_POLICIES
            or type(max_files) is not int or not (1 <= max_files <= MAX_ROUTINE_WRITE_SET_LIMIT)
            or type(milestone_max) is not int or not (1 <= milestone_max <= MAX_ROUTINE_WRITE_SET_LIMIT)
            or type(min_seats) is not int or min_seats not in ROUTINE_ALLOWED_MIN_FORMAL_SEATS
            or type(milestone_min_seats) is not int or milestone_min_seats not in ROUTINE_ALLOWED_MIN_FORMAL_SEATS):
        raise RoutineReviewScopePolicyError("routine_package_review_policy_invalid")
    return {
        **bools, "plan_cross_review_mode": mode, "l1_tier_policy": l1_tp, "l2_tier_policy": l2_tp,
        "audit_role_min_tiers": _normalize_role_min_tiers(raw.get("audit_role_min_tiers"), taxonomy_version=ver),
        "max_write_set_files": max_files, "min_formal_seats": min_seats,
        "milestone_max_write_set_files": milestone_max, "milestone_min_formal_seats": milestone_min_seats,
        "routine_plan_review_mode": plan_mode, "routine_code_review_mode": code_mode,
    }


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
        "escalated_from_routine": bool(escalated and requested == "routine"),
        "escalated_to_major": bool(escalated), "escalation_reason": reason,
        "effective_cross_review_mode": "always",
        "effective_audit_role_min_tiers": dict(_MAJOR_ROLE_MIN_TIERS),
        "routine_plan_review_mode": "formal", "routine_code_review_mode": "formal",
        "min_formal_seats": 2, "plan_min_formal_seats": 2, "code_min_formal_seats": 2,
        "prevent_routine_s1_spillover": False,
        "review_depth": "deep", "normalized_write_set": list(normalized_ws or ()),
        "metric_sync_exempt_paths": [], "metric_sync_evidence": {},
    }


def resolve_effective_review_scope(
    effective_config: Mapping | None, *, requested_scope: str = "major",
    raw_write_set: object = None,
    core_gate_files: Sequence[str] | set[str] | frozenset[str] | None = None,
    project_root: str | Path | None = None,
    allow_working_tree_metric_sync: bool = False,
) -> dict:
    """Resolve effective review scope with deterministic fail-closed escalation."""
    if not isinstance(requested_scope, str) or requested_scope not in VALID_REVIEW_SCOPES:
        raise RoutineReviewScopePolicyError("invalid_review_scope")
    cfg = effective_config if isinstance(effective_config, Mapping) else {}
    norm_ws, ws_err = validate_raw_write_set(raw_write_set)
    if requested_scope == "major":
        return _major_result("major", normalized_ws=norm_ws if ws_err is None else [])
    policy = normalize_routine_package_review_policy(cfg.get("routine_package_review_policy"))
    if requested_scope == "milestone":
        if policy["enabled"] is not True or policy["milestone_enabled"] is not True:
            return _major_result("milestone", escalated=True, reason="milestone_policy_disabled", normalized_ws=norm_ws)
    elif policy["enabled"] is not True:
        return _major_result("routine", escalated=True, reason="routine_policy_disabled", normalized_ws=norm_ws)
    if ws_err is not None:
        return _major_result(requested_scope, escalated=True, reason=ws_err)
    core_union_cf = {_norm_pattern(p).casefold() for p in REVIEW_SCOPE_CORE_GATE_PATHS}
    for item in core_gate_files or ():
        if isinstance(item, str) and item.strip():
            core_union_cf.add(_norm_pattern(item).casefold())
    ev_map = (
        detect_pure_metric_sync_evidence(project_root, norm_ws, core_union_cf)
        if (allow_working_tree_metric_sync is True
            and policy["allow_working_tree_metric_sync_exemption"] is True
            and project_root is not None)
        else {}
    )
    effective_ws = [p for p in norm_ws if p not in ev_map]
    if requested_scope == "routine" and len(effective_ws) > int(policy["max_write_set_files"]):
        return _major_result("routine", escalated=True, reason="write_set_exceeds_routine_limit", normalized_ws=norm_ws)
    if requested_scope == "milestone" and len(effective_ws) > int(policy["milestone_max_write_set_files"]):
        return _major_result("milestone", escalated=True, reason="write_set_exceeds_milestone_limit", normalized_ws=norm_ws)
    protected = cfg.get("protected_paths") or ()
    if any(_matches_protected_path(path, protected) for path in effective_ws):
        return _major_result(requested_scope, escalated=True, reason="touches_protected_path", normalized_ws=norm_ws)
    if any(
        (p_cf := path.casefold()) in core_union_cf
        or any(cg.startswith(p_cf + "/") or p_cf.startswith(cg + "/") for cg in core_union_cf)
        for path in norm_ws
    ):
        return _major_result(requested_scope, escalated=True, reason="touches_core_gate_file", normalized_ws=norm_ws)
    if _is_directory_prefix_write_set(raw_write_set, norm_ws, project_root=project_root):
        return _major_result(requested_scope, escalated=True, reason="directory_write_set_requires_major", normalized_ws=norm_ws)
    eff_mode = policy["plan_cross_review_mode"]
    strategy = str(cfg.get("audit_quorum_shortage_strategy") or "strict_hold").strip()
    hold_lock = cfg.get("s1_review_mode") not in ("dual_s1", "dual_s1_or_mixed") and strategy in ("strict_hold", "hold")
    raw_min = int(policy["min_formal_seats"] if requested_scope == "routine" else policy["milestone_min_formal_seats"])
    min_seats = max(2, raw_min) if (eff_mode == "always" or hold_lock) else raw_min
    adv_cnt = cfg.get("advisory_seat_count", 1)
    adv_ok = (cfg.get("advisory_seats_enabled") is not False and (adv_cnt is None or (type(adv_cnt) is int and adv_cnt >= 1)))
    adv_eligible = (requested_scope == "routine" and eff_mode != "always" and not hold_lock and adv_ok)
    adv_mode = "advisory_only" if (adv_eligible and policy["routine_plan_review_mode"] == "advisory_only") else "formal"
    code_adv_mode = "advisory_only" if (adv_eligible and policy["routine_code_review_mode"] == "advisory_only") else "formal"
    eff_tp, allow_paid = resolve_scoped_tier_policy(policy, requested_scope)
    return {
        "requested_scope": requested_scope, "effective_scope": requested_scope,
        "escalated_from_routine": False, "escalated_to_major": False, "escalation_reason": None,
        "effective_cross_review_mode": eff_mode,
        "effective_audit_role_min_tiers": dict(policy["audit_role_min_tiers"]),
        "min_formal_seats": min_seats, "plan_min_formal_seats": 0 if adv_mode == "advisory_only" else min_seats,
        "code_min_formal_seats": 0 if code_adv_mode == "advisory_only" else min_seats,
        "routine_plan_review_mode": adv_mode, "routine_code_review_mode": code_adv_mode,
        "effective_tier_policy": eff_tp, "allow_paid": allow_paid,
        "prevent_routine_s1_spillover": bool(requested_scope == "routine" and eff_tp == "s2_only"),
        "review_depth": "lightweight" if requested_scope == "routine" else "deep",
        "normalized_write_set": norm_ws,
        "metric_sync_exempt_paths": sorted(ev_map), "metric_sync_evidence": ev_map,
    }


def resolve_minimum_required_review_scope(
    effective_config: Mapping | None,
    raw_write_set: object,
    *,
    requested_scope: str | None = None,
    core_gate_files: Sequence[str] | set[str] | frozenset[str] | None = None,
    project_root: str | Path | None = None,
    allow_working_tree_metric_sync: bool = False,
) -> dict:
    """Resolve the minimum authorized scope for raw_write_set (routine -> milestone -> major)."""
    kw = dict(core_gate_files=core_gate_files, project_root=project_root, allow_working_tree_metric_sync=allow_working_tree_metric_sync)
    if requested_scope is not None:
        return resolve_effective_review_scope(effective_config, requested_scope=requested_scope, raw_write_set=raw_write_set, **kw)
    routine_res = resolve_effective_review_scope(effective_config, requested_scope="routine", raw_write_set=raw_write_set, **kw)
    if routine_res["effective_scope"] == "routine":
        return routine_res
    if routine_res.get("escalation_reason") == "write_set_exceeds_routine_limit":
        cfg = effective_config if isinstance(effective_config, Mapping) else {}
        policy = normalize_routine_package_review_policy(cfg.get("routine_package_review_policy"))
        if policy["enabled"] is True and policy["milestone_enabled"] is True:
            return resolve_effective_review_scope(effective_config, requested_scope="milestone", raw_write_set=raw_write_set, **kw)
    return routine_res


def compute_review_scope_binding_digest(
    effective_config: Mapping, *, governance_digest: str | None = None,
    core_gate_files: Sequence[str] | set[str] | frozenset[str] | None = None,
) -> str:
    """Compute freeze-time scope-binding digest including protected_paths & core_gate_files."""
    if governance_digest is None:
        from synodx.policy.config.config_governance_digest import compute_effective_governance_policy_digest
        gov = compute_effective_governance_policy_digest(effective_config)
    else:
        gov = str(governance_digest)
    protected = sorted({_norm_pattern(str(p)) for p in (effective_config.get("protected_paths") or ()) if isinstance(p, str) and p.strip()})
    routine = dict(normalize_routine_package_review_policy(effective_config.get("routine_package_review_policy")))
    defaults = default_routine_package_review_policy()
    for k in ("l1_tier_policy", "l2_tier_policy", "l1_allow_paid", "l2_allow_paid"):
        if routine.get(k) == defaults[k]:
            routine.pop(k, None)
    core_union = sorted(set(DEFAULT_CORE_GATE_PATHS) | {_norm_pattern(str(p)) for p in (core_gate_files or ()) if isinstance(p, str) and p.strip()})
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
    if "s1_review_decision" in record:
        from synodx.policy.plan_review.plan_shortage import validate_shortage
        return validate_shortage(record)
    scope = record.get("review_scope")
    if scope not in ("routine", "milestone"):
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


def allowed_tiers_for_seat(
    seat: str, role_min_tiers: Mapping[str, str] | None, *,
    prevent_s1_spillover: bool = False, tier_policy: str | None = None,
) -> tuple[str, ...]:
    floor = min_tier_for_seat(seat, role_min_tiers)
    if floor == "tier_s2":
        if tier_policy == "free_s1_only":
            return ("tier_s1",)
        return ("tier_s2",) if (prevent_s1_spillover or tier_policy == "s2_only") else ("tier_s1", "tier_s2")
    return ("tier_s1",)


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
    if scope in ("routine", "milestone"):
        anchor = plan_rec.get("anchor") if isinstance(plan_rec.get("anchor"), Mapping) else {}
        resolved = resolve_effective_review_scope(
            effective,
            requested_scope=scope,
            raw_write_set=anchor.get("write_set"),
            core_gate_files=core_gate_files,
            project_root=project_root,
        )
        return resolved["effective_cross_review_mode"] == "always"
    return str(effective.get("plan_cross_review_mode") or "") == "always"
