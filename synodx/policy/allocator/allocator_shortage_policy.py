"""Layer 2 策略：能力档位排序、快照摘要与 Quorum 短缺决策的纯计算内核。

唯一定义 ``AllocationHoldError`` 与共享角色/档位常量；由
``capability_discovery_allocator`` 直接重导出以保持 ``is`` 同一性。
源模块的资格判定与基础分配通过显式回调注入，保持严格单向依赖。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping

from synodx.runtime.evidence.capability_evidence_tiers import ALLOWED_DEGRADED_AUDIT_TIERS, AUDIT_RANK, CURRENT_TIER_TAXONOMY_VERSION, EXEC_RANK, normalize_capability_tier, resolve_item_taxonomy_version

# Engineering mapping: S tiers with independent work evidence are comparable
# to E tiers for execution capability; the original tier and permissions stay unchanged.
EXECUTION_RANK = {**AUDIT_RANK, **EXEC_RANK}
ROLE_RANK = {"EXEC-E1": 3, "EXEC-E2": 2, "EXEC-E3": 1}
ADVISORY_ROLE_PREFIX = "ADVISORY-"
VALID_QUORUM_SHORTAGE_STRATEGIES = frozenset({
    "strict_hold", "advisory_plus_1r1s", "advisory_plus_2r1s_degraded",
})
ADVISORY_SHORTAGE_STRATEGIES = frozenset({
    "advisory_plus_1r1s", "advisory_plus_2r1s_degraded",
})

# P1 unified objective defaults (versioned public policy contract 1.0).
P1_OBJECTIVE_DEFAULTS = {
    "cost_tolerance_ratio": 0.05,
    "cost_tolerance_abs": 0.0,
    "advisory_paid_cost_cap_ratio": 0.20,
    "deficit_decay_half_life_sec": 86400.0,
    "deficit_clamp_max": 2.0,
}
P1_OBJECTIVE_POLICY_KEYS = tuple(P1_OBJECTIVE_DEFAULTS)
_P1_OBJECTIVE_KEYS = tuple(P1_OBJECTIVE_DEFAULTS) + (
    "prior_exec_deficits", "prior_audit_deficits", "explicit_cost_balance_mode",
)
_ALLOWED_DEGRADED_TIERS = ALLOWED_DEGRADED_AUDIT_TIERS
_CAPABILITY_CANDIDATE_FIELDS = (
    "tool_access", "sensitive_read_isolation", "execution_style",
    "recommended_roles", "excluded_roles",
)

class AllocationHoldError(RuntimeError):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code

def execution_rank(tier) -> int:
    """Comparable execution capability of a tier; unknown maps to zero."""
    return EXECUTION_RANK.get(tier, 0) if isinstance(tier, str) else 0

def _tier(candidate):
    value = candidate.get("tier") or candidate.get("capability_tier")
    if not isinstance(value, str):
        return None
    ver = resolve_item_taxonomy_version(candidate, default=1)
    return normalize_capability_tier(value, taxonomy_version=ver)

def _profile_id(candidate):
    return str(candidate.get("profile_id") or "")

def _stripped_set(items):
    return {item.strip() for item in (items or ()) if isinstance(item, str) and item.strip()}

def _is_audit(candidate, prior_tainted_families, req=2, *, requirement=None,
              required_tool_access="any", require_sensitive_read_isolation=False,
              audit_purpose=None, eligibility_kwargs_fn=None,
              is_audit_candidate_eligible_fn=None):
    caps = eligibility_kwargs_fn(requirement) if requirement is not None else {
        "required_tool_access": required_tool_access,
        "require_sensitive_read_isolation": require_sensitive_read_isolation,
        "audit_purpose": audit_purpose,
    }
    return (AUDIT_RANK.get(_tier(candidate), 0) >= req
            and candidate.get("permission_set_id") == "readonly_zero_shell_zero_write"
            and candidate.get("evidence_tier") == "verified_readonly_invocation"
            and candidate["origin_family"] not in prior_tainted_families
            and is_audit_candidate_eligible_fn(candidate, **caps)[0])

def _configured_quorum_pair(audit_roles) -> tuple[int, int] | None:
    reviews = [r for r in audit_roles if r == "REVIEW" or r.startswith("REVIEW-")]
    sups = [r for r in audit_roles if r == "SUP" or r.startswith("SUP-")]
    if len(reviews) + len(sups) != len(audit_roles):
        return None
    return len(reviews), len(sups)

def _has_capability_context(pool, *, audit_role_requirements=None,
                            required_tool_access="any", advisory_required_tool_access="any",
                            require_sensitive_read_isolation=False, audit_purpose=None) -> bool:
    if isinstance(audit_role_requirements, Mapping) and audit_role_requirements:
        return True
    if required_tool_access != "any" or advisory_required_tool_access != "any":
        return True
    if require_sensitive_read_isolation is True or audit_purpose is not None:
        return True
    return any(isinstance(c, Mapping) and any(field in c for field in _CAPABILITY_CANDIDATE_FIELDS)
               for c in (pool or ()))

def _normalized_role_requirements(audit_role_requirements, audit_roles,
                                  advisory_seat_count, required_tool_access,
                                  advisory_required_tool_access,
                                  require_sensitive_read_isolation, audit_purpose,
                                  *, role_audit_requirement_fn=None) -> dict:
    roles = list(audit_roles) + [
        f"{ADVISORY_ROLE_PREFIX}{index}" for index in range(1, advisory_seat_count + 1)]
    explicit = audit_role_requirements if isinstance(audit_role_requirements, Mapping) else {}
    for role in explicit:
        if isinstance(role, str) and role not in roles:
            roles.append(role)
    result = {}
    for role in roles:
        req = role_audit_requirement_fn(
            role, explicit, required_tool_access, advisory_required_tool_access,
            require_sensitive_read_isolation, audit_purpose)
        mode = req.get("effective_context_mode")
        if mode is None:
            mode = "readonly_repo" if req.get("required_tool_access") == "readonly_repo" else "auto"
        entry = {
            "effective_context_mode": mode,
            "required_tool_access": req.get("required_tool_access", "any"),
            "require_sensitive_read_isolation": req.get(
                "require_sensitive_read_isolation", False) is True,
            "audit_purpose": req.get("audit_purpose"),
        }
        if req.get("require_readonly_fs_exclusive") is True:
            entry["require_readonly_fs_exclusive"] = True
        for key in ("quota_excluded_pools", "quota_retry_limit"):
            if key in req:
                entry[key] = req[key]
        result[str(role)] = entry
    return result

def _capability_snapshot_context(pool, *, audit_role_requirements=None,
                                 required_tool_access="any", advisory_required_tool_access="any",
                                 require_sensitive_read_isolation=False, audit_purpose=None,
                                 audit_roles=(), advisory_seat_count=0,
                                 role_audit_requirement_fn=None) -> dict:
    has_capability = _has_capability_context(
        pool, audit_role_requirements=audit_role_requirements,
        required_tool_access=required_tool_access,
        advisory_required_tool_access=advisory_required_tool_access,
        require_sensitive_read_isolation=require_sensitive_read_isolation,
        audit_purpose=audit_purpose)
    if not has_capability:
        return {"schema_version": 1, "has_capability": False,
                "audit_role_requirements": {}}
    requirements = _normalized_role_requirements(
        audit_role_requirements, audit_roles, advisory_seat_count,
        required_tool_access, advisory_required_tool_access,
        require_sensitive_read_isolation, audit_purpose,
        role_audit_requirement_fn=role_audit_requirement_fn)
    return {"schema_version": 2, "has_capability": True,
            "audit_role_requirements": requirements}

def _snapshot_digest(pool, tainted, *, audit_role_requirements=None,
                     required_tool_access="any", advisory_required_tool_access="any",
                     require_sensitive_read_isolation=False, audit_purpose=None,
                     audit_roles=(), advisory_seat_count=0,
                     role_audit_requirement_fn=None) -> str:
    ctx = _capability_snapshot_context(
        pool, audit_role_requirements=audit_role_requirements,
        required_tool_access=required_tool_access,
        advisory_required_tool_access=advisory_required_tool_access,
        require_sensitive_read_isolation=require_sensitive_read_isolation,
        audit_purpose=audit_purpose, audit_roles=audit_roles,
        advisory_seat_count=advisory_seat_count,
        role_audit_requirement_fn=role_audit_requirement_fn)
    include_mediation = (
        ctx["has_capability"]
        and any(
            isinstance(req, Mapping) and req.get("require_readonly_fs_exclusive") is True
            for req in ctx["audit_role_requirements"].values()
        )
    )
    rows = []
    for c in pool:
        row = (
            _profile_id(c), c["backend_pool_id"], c["model_id"],
            c["origin_family"], _tier(c), c.get("permission_set_id"),
            c.get("evidence_tier"), bool(c.get("available")),
            bool(c.get("quota_exhausted")), c.get("expires_at"),
        )
        if ctx["has_capability"]:
            row += tuple(
                tuple(sorted(c.get(field) or ())) if field in ("recommended_roles", "excluded_roles")
                else c.get(field) for field in _CAPABILITY_CANDIDATE_FIELDS)
            if include_mediation:
                row += (c.get("readonly_fs_mediation"),)
        rows.append(row)
    rows.sort()
    payload_obj = {"pool": rows, "tainted": sorted(tainted)}
    if ctx["has_capability"]:
        payload_obj["schema_version"] = 2
        payload_obj["audit_role_requirements"] = ctx["audit_role_requirements"]
    payload = json.dumps(payload_obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()

def _decision_id(snapshot_digest: str, strategy: str, effective_quorum, profiles) -> str:
    material = json.dumps(
        {"snapshot": snapshot_digest, "strategy": strategy,
         "effective_quorum": list(effective_quorum), "profiles": list(profiles)},
        sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return "alloc-" + hashlib.sha256(material).hexdigest()[:16]

def _advisory_summary_rows(advisory_seats) -> list[dict]:
    return [
        {
            "role": seat["role"], "profile_id": seat["profile_id"],
            "pool": seat["backend_pool_id"], "model_id": seat["model_id"],
            "family": seat["origin_family"], "tier": "tier_s1",
            "voting_weight": 0, "advisory_only": True,
        }
        for seat in advisory_seats
    ]

def _validate_degraded_fallback_tiers(tiers) -> tuple[str, ...]:
    if not isinstance(tiers, (tuple, list)) or not tiers:
        raise ValueError("degraded_audit_fallback_tiers_invalid")
    out = []
    for item in tiers:
        if not isinstance(item, str):
            raise ValueError("degraded_audit_fallback_tiers_invalid")
        norm = normalize_capability_tier(
            item, taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION)
        if norm is None or norm not in _ALLOWED_DEGRADED_TIERS:
            raise ValueError("degraded_audit_fallback_tiers_invalid")
        if norm not in out:
            out.append(norm)
    return tuple(out)

def _validate_shortage_preconditions(
    strategy, audit_roles, advisory_seats_enabled, advisory_seat_count,
    shortage_min_r=1, shortage_min_s=1, fallback_tiers=("tier_s2",),
    shortage_advisory_allowed=None,
) -> tuple[int, int]:
    if not isinstance(strategy, str) or strategy not in VALID_QUORUM_SHORTAGE_STRATEGIES:
        raise ValueError("audit_quorum_shortage_strategy_invalid")
    quorum_pair = _configured_quorum_pair(audit_roles)
    if quorum_pair is None or quorum_pair[0] < 1 or quorum_pair[1] < 1:
        raise AllocationHoldError("insufficient_distinct_audit_families")
    conf_r, conf_s = quorum_pair
    if (isinstance(shortage_min_r, bool) or not isinstance(shortage_min_r, int)
            or not 1 <= shortage_min_r <= conf_r):
        raise ValueError("quorum_shortage_min_reviewers_invalid")
    if (isinstance(shortage_min_s, bool) or not isinstance(shortage_min_s, int)
            or not 1 <= shortage_min_s <= conf_s):
        raise ValueError("quorum_shortage_min_supervisors_invalid")
    _validate_degraded_fallback_tiers(fallback_tiers)
    eff_advisory_allowed = (
        advisory_seats_enabled if shortage_advisory_allowed is None
        else shortage_advisory_allowed)
    if (eff_advisory_allowed is not True
            or isinstance(advisory_seat_count, bool)
            or not isinstance(advisory_seat_count, int)
            or advisory_seat_count < 1):
        raise AllocationHoldError("insufficient_distinct_audit_families")
    if strategy == "strict_hold":
        raise AllocationHoldError("insufficient_distinct_audit_families")
    return conf_r, conf_s

def _digest_capability_kwargs(ctx):
    return {
        "audit_role_requirements": ctx.get("audit_role_requirements") or None,
        "required_tool_access": ctx.get("required_tool_access", "any"),
        "advisory_required_tool_access": ctx.get("advisory_required_tool_access", "any"),
        "require_sensitive_read_isolation": ctx.get("require_sensitive_read_isolation", False),
        "audit_purpose": ctx.get("audit_purpose"),
        "audit_roles": ctx.get("audit_roles", ()),
        "advisory_seat_count": ctx.get("advisory_seat_count", 0),
    }

def _build_shortage_result(
    base_result, audit_map, advisory, pool, effective_tainted, *,
    strategy, conf_quorum, eff_quorum, floor_quorum, fallback_tiers,
    qualified_s1, degraded_flag, degraded_seats, capability_context=None,
    role_audit_requirement_fn=None,
) -> dict:
    cap_ctx = capability_context or {"schema_version": 1, "has_capability": False,
                                     "audit_role_requirements": {}}
    snap_digest = _snapshot_digest(
        pool, effective_tainted, **_digest_capability_kwargs(cap_ctx),
        role_audit_requirement_fn=role_audit_requirement_fn)
    sel_profs = sorted(
        [_profile_id(c) for c in audit_map.values()]
        + [_profile_id(c) for c in advisory])
    result = dict(base_result)
    result["audit_assignments"] = audit_map
    result["distinct_family_count"] = len(
        {c["origin_family"] for c in base_result["exec_assignments"].values()}
        | {c["origin_family"] for c in audit_map.values()})
    result["advisory_assignments"] = advisory
    qsr = {
        "triggered": True,
        "strategy": strategy,
        "allocation_decision_id": _decision_id(
            snap_digest, strategy, eff_quorum, sel_profs),
        "capability_snapshot_digest": snap_digest,
        "configured_quorum": list(conf_quorum),
        "effective_quorum": list(eff_quorum),
        "shortage_floor_quorum": list(floor_quorum),
        "degraded_fallback_tiers": list(fallback_tiers),
        "available_untainted_s1_families": len(qualified_s1),
        "qualified_s1_families": qualified_s1,
        "tainted_families": sorted(effective_tainted),
        "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
        "degraded_audit_tier": degraded_flag,
        "degraded_seats": degraded_seats,
        "advisory_seats": _advisory_summary_rows(advisory),
    }
    if cap_ctx["has_capability"]:
        qsr["schema_version"] = 2
        qsr["audit_role_requirements"] = cap_ctx["audit_role_requirements"]
    result["quorum_shortage_resolution"] = qsr
    return result

def _shortage_effective_tainted(candidates, exec_roles, rev_roles, sup_roles, forward,
                                *, shortage_base_allocation_fn=None):
    """Derive exec-family taint via a minimal 1R+1S tier_s1 allocation probe."""
    floor_roles = tuple(rev_roles[:1]) + tuple(sup_roles[:1])
    floors = {role: 3 for role in floor_roles}
    base = shortage_base_allocation_fn(
        candidates, exec_roles=exec_roles, reduced_roles=floor_roles,
        s1_floors=floors, kwargs=forward)
    return set(base.get("tainted_families") or ())

def _qualified_s1_families(pool, effective_tainted, audit_roles, weights, params,
                           *, role_audit_requirement_fn=None,
                           eligibility_kwargs_fn=None,
                           is_audit_candidate_eligible_fn=None):
    """Distinct non-tainted tier_s1 families able to fill any formal role."""
    requirements = [
        role_audit_requirement_fn(
            role, params.get("audit_role_requirements"),
            params.get("required_tool_access", "any"),
            params.get("advisory_required_tool_access", "any"),
            params.get("require_sensitive_read_isolation", False),
            params.get("audit_purpose"))
        for role in audit_roles]
    return sorted({
        c["origin_family"] for c in pool
        if weights.get(c["backend_pool_id"], 1.0) != 0.0
        and any(_is_audit(
            c, effective_tainted, req=3, requirement=req,
            eligibility_kwargs_fn=eligibility_kwargs_fn,
            is_audit_candidate_eligible_fn=is_audit_candidate_eligible_fn)
            for req in requirements)
    })

def _shortage_forward_kwargs(kwargs, *, audit_role_requirements, required_tool_access,
                             advisory_required_tool_access,
                             require_sensitive_read_isolation, audit_purpose,
                             formal_audit_families) -> dict:
    excluded = ("audit_role_min_rank", "audit_quorum_shortage_strategy",
                "quorum_shortage_min_reviewers", "quorum_shortage_min_supervisors",
                "degraded_audit_fallback_tiers",
                "advisory_seats_enabled", "advisory_seat_count",
                "shortage_advisory_allowed")
    forward = {k: v for k, v in kwargs.items() if k not in excluded}
    forward.update({key: value for key, value in kwargs.items()
                    if key in _P1_OBJECTIVE_KEYS})
    forward.update({
        "audit_role_requirements": audit_role_requirements,
        "required_tool_access": required_tool_access,
        "advisory_required_tool_access": advisory_required_tool_access,
        "require_sensitive_read_isolation": require_sensitive_read_isolation,
        "audit_purpose": audit_purpose,
        "formal_audit_families": formal_audit_families,
    })
    return forward

def _shortage_effective_quorum(strategy, conf_r, conf_s, avail_s1,
                               min_r, min_s):
    if avail_s1 >= conf_r + conf_s:
        raise AllocationHoldError("insufficient_distinct_audit_families")
    if strategy == "advisory_plus_1r1s":
        if avail_s1 < min_r + min_s:
            raise AllocationHoldError("insufficient_distinct_audit_families")
        eff_s = min(conf_s, avail_s1 - min_r)
        return eff_s, min(conf_r, avail_s1 - eff_s)
    if avail_s1 < conf_s + 1:
        raise AllocationHoldError("insufficient_distinct_audit_families")
    return conf_s, avail_s1 - conf_s
