"""Layer 2 ?????????????????????????????"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from synodx.runtime.evidence.capability_evidence_tiers import ALL_TIERS, CURRENT_TIER_TAXONOMY_VERSION
from synodx.policy.routing.user_selection_policy import ADVISORY_ROLE_RE, UNKNOWN_FAMILY_SENTINELS, resolve_effective_family
from synodx.policy.allocator.allocator_shortage_policy import ROLE_RANK, _profile_id, _tier, execution_rank

TIERS = ALL_TIERS
_DEGRADED_REVIEW_TIERS = ("tier_s2", "tier_e1")
_P1_CAP_EPS = 1e-9
HANDSHAKE_EVIDENCE = frozenset({
    "observed_catalog", "verified_readonly_invocation", "verified_isolated_write",
})


@dataclass(frozen=True)
class _AllocatorHooks:
    candidate_trait_stats: Callable[..., object]
    allocate_diverse_topology: Callable[..., object]
    evaluate_free_trial_circuit: Callable[..., object]
    select_advisory_seats: Callable[..., object]
    is_audit: Callable[..., object]
    capability_snapshot_context: Callable[..., object]
    build_shortage_result: Callable[..., object]
    shortage_effective_tainted: Callable[..., object]
    qualified_s1_families: Callable[..., object]
    work_score: Callable[..., object]
    package_work_tier_mismatches: Callable[..., object]
    filter_work_combos: Callable[..., object]


def _encode_model_key(pool: str, model_id: str) -> str:
    return f"{pool.strip().replace('%', '%25').replace(':', '%3A')}:{model_id.strip()}"


def _valid_string(value):
    return isinstance(value, str) and bool(value.strip()) and value.strip() != "unknown"


def _required_string(value, field):
    if not _valid_string(value):
        raise ValueError(f"{field}_invalid")
    return value.strip()


def _catalog_universe(catalog_candidates, candidates):
    sectors = {}
    for row in (item for item in [*(catalog_candidates or ()), *candidates] if isinstance(item, Mapping)):
        pool, model = (str(row.get("backend_pool_id") or row.get("account_group_id") or row.get("runtime_id") or "").strip(), str(row.get("model_id") or row.get("exact_model_id") or "").strip())
        if pool and model and (pool, model) not in sectors:
            sectors[(pool, model)] = {**row, "backend_pool_id": pool, "model_id": model, "profile_id": str(row.get("profile_id") or "").strip() or _encode_model_key(pool, model)}
    return list(sectors.values())


def _pool_of(candidate: dict) -> str:
    value = (candidate.get("backend_pool_id") or candidate.get("account_group_id")
             or candidate.get("runtime_id"))
    if not _valid_string(value):
        raise ValueError("backend_pool_unknown")
    return value.strip()


def _normalize_entry(entry, family_map):
    candidate = dict(entry)
    runtime = _required_string(entry.get("runtime_id"), "runtime_id")
    model = _required_string(entry.get("model_id") or entry.get("exact_model_id"), "model_id")
    permission = _required_string(entry.get("permission_set_id"), "permission_set_id")
    family = family_map.get(model)
    if family is None:
        family = resolve_effective_family(entry)
    if not isinstance(family, str) or family.strip() in UNKNOWN_FAMILY_SENTINELS:
        raise ValueError("origin_family_unknown")
    tier = _tier(entry)
    if tier not in TIERS:
        raise ValueError("capability_tier_invalid")
    efforts = tuple(entry.get("supported_efforts") or ())
    profile = entry.get("profile_id")
    if profile is None:
        profile = f"{runtime}:{model}:{permission}:{tier}:{efforts!r}"
    candidate.update(runtime_id=runtime, model_id=model, exact_model_id=model,
                     permission_set_id=permission, origin_family=family.strip(),
                     backend_pool_id=_pool_of({**entry, "runtime_id": runtime}),
                     tier=tier, capability_tier=tier,
                     tier_taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION,
                     supported_efforts=efforts,
                     profile_id=_required_string(profile, "profile_id"))
    for field in ("available", "quota_exhausted", "expires_at", "credit_multiplier"):
        candidate[field] = entry.get(field)
    candidate["handshake_passed"] = (
        entry["handshake_passed"] is True if "handshake_passed" in entry
        else entry.get("evidence_tier") in HANDSHAKE_EVIDENCE)
    return candidate


def normalize_discovered_catalog(raw_entries: list[dict], *, family_map: dict[str, str]) -> list[dict]:
    normalized, profiles = [], set()
    for entry in raw_entries:
        candidate = _normalize_entry(entry, family_map)
        profile = candidate["profile_id"]
        if profile in profiles:
            raise ValueError("duplicate_profile_id")
        profiles.add(profile)
        normalized.append(candidate)
    return sorted(normalized, key=_profile_id)


def _eligible(candidate, now_ts, max_credit_multiplier, denylisted_models,
              denylisted_profiles=frozenset()):
    family = candidate.get("origin_family")
    model = candidate.get("model_id") or candidate.get("exact_model_id")
    if (not isinstance(family, str) or family.strip() in UNKNOWN_FAMILY_SENTINELS
            or not _valid_string(model)):
        return False
    try:
        _pool_of(candidate)
    except ValueError:
        return False
    if candidate.get("available") is not True or candidate.get("quota_exhausted") is not False:
        return False
    if candidate.get("handshake_passed") is not True:
        return False
    expiry = candidate.get("expires_at")
    if type(expiry) is not int or expiry <= now_ts:
        return False
    cost = candidate.get("credit_multiplier")
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        return False
    if not math.isfinite(cost) or not 0 <= cost <= max_credit_multiplier:
        return False
    return (model.strip() not in denylisted_models
            and candidate.get("profile_id", "").strip() not in denylisted_profiles)


def _canonical(candidate):
    result = dict(candidate)
    result["origin_family"] = candidate["origin_family"].strip()
    result["model_id"] = (candidate.get("model_id") or candidate.get("exact_model_id")).strip()
    result["backend_pool_id"] = _pool_of(candidate)
    return result


def is_audit_candidate_eligible(
    cand: Mapping,
    *,
    required_tool_access: str = "any",
    require_sensitive_read_isolation: bool = False,
    require_readonly_fs_exclusive: bool = False,
    audit_purpose: str | None = None,
    quota_excluded_pools=(),
    quota_retry_limit=None,
) -> tuple[bool, str | None]:
    """Shared versioned eligibility contract for formal and advisory audit seats."""
    if (cand.get("backend_pool_id") or cand.get("pool")) in quota_excluded_pools:
        return False, "quota_pool_excluded"
    cost = cand.get("credit_multiplier")
    if quota_retry_limit is not None and not (type(cost) in (int, float) and 0 <= cost <= quota_retry_limit):
        return False, "quota_retry_price_unverified"
    if (required_tool_access == "readonly_repo"
            and cand.get("tool_access") != "readonly_repo"):
        return False, "tool_access_incompatible"
    if (require_sensitive_read_isolation is True
            and cand.get("sensitive_read_isolation") != "enforced"):
        return False, "tool_access_incompatible"
    if (require_readonly_fs_exclusive is True
            and cand.get("readonly_fs_mediation") != "readonly_fs_exclusive"):
        return False, "tool_access_incompatible"
    excluded = set(cand.get("excluded_roles") or ())
    if ((audit_purpose and audit_purpose in excluded)
            or (audit_purpose == "repo_audit"
                and "autonomous_multi_file_repo_crawl" in excluded)):
        return False, "audit_role_excluded"
    return True, None


def _eligibility_kwargs(requirement):
    """Extract the pure eligibility arguments from a normalized per-role requirement."""
    if not isinstance(requirement, Mapping):
        return {}
    return {
        "required_tool_access": requirement.get("required_tool_access", "any"),
        "require_sensitive_read_isolation": requirement.get(
            "require_sensitive_read_isolation", False) is True,
        "require_readonly_fs_exclusive": requirement.get(
            "require_readonly_fs_exclusive", False) is True,
        "audit_purpose": requirement.get("audit_purpose"),
        **{k: requirement[k] for k in ("quota_excluded_pools", "quota_retry_limit") if k in requirement},
    }


def _role_audit_requirement(
    role, audit_role_requirements, required_tool_access,
    advisory_required_tool_access, require_sensitive_read_isolation, audit_purpose,
) -> dict:
    """Normalize the capability requirement for one formal or advisory audit role."""
    is_advisory = isinstance(role, str) and bool(ADVISORY_ROLE_RE.fullmatch(role.strip()))
    base = {
        "required_tool_access": (
            advisory_required_tool_access if is_advisory else required_tool_access),
        "require_sensitive_read_isolation": require_sensitive_read_isolation is True,
        "require_readonly_fs_exclusive": False,
        "audit_purpose": audit_purpose,
        "effective_context_mode": None,
    }
    if isinstance(audit_role_requirements, Mapping):
        spec = audit_role_requirements.get(role)
        if isinstance(spec, Mapping):
            for key in ("required_tool_access", "audit_purpose",
                        "effective_context_mode", "quota_excluded_pools", "quota_retry_limit"):
                if key in spec:
                    base[key] = spec[key]
            if "require_sensitive_read_isolation" in spec:
                base["require_sensitive_read_isolation"] = (
                    spec["require_sensitive_read_isolation"] is True)
            if "require_readonly_fs_exclusive" in spec:
                base["require_readonly_fs_exclusive"] = (
                    spec["require_readonly_fs_exclusive"] is True)
    return base


def _capability_kwargs(params=None, *, audit_roles=(), advisory_seat_count=0) -> dict:
    """Collect capability context for snapshot digests and allocator forwarding."""
    params = params if isinstance(params, Mapping) else {}
    return {
        "audit_role_requirements": params.get("audit_role_requirements"),
        "required_tool_access": params.get("required_tool_access", "any"),
        "advisory_required_tool_access": params.get("advisory_required_tool_access", "any"),
        "require_sensitive_read_isolation": params.get(
            "require_sensitive_read_isolation", False) is True,
        "audit_purpose": params.get("audit_purpose"),
        "audit_roles": tuple(audit_roles),
        "advisory_seat_count": advisory_seat_count,
    }


def _execution_options(pool, role):
    return [candidate for candidate in pool if (
        execution_rank(_tier(candidate)) >= ROLE_RANK[role]
        and candidate.get("permission_set_id") == "verified_isolated_worktree_write"
        and candidate.get("evidence_tier") == "verified_isolated_write")]


def _pressure_usage(selected, credit_weighted_pressure=False,
                    cost_balance_mode="weighted_then_cost"):
    """Per-pool usage metric: seat count, or credit sum when weighted."""
    if not credit_weighted_pressure:
        return dict(Counter(candidate["backend_pool_id"] for candidate in selected))
    totals: dict[str, float] = {}
    for candidate in selected:
        pool = candidate["backend_pool_id"]
        credit = candidate["credit_multiplier"]
        if cost_balance_mode == "weighted_then_cost":
            totals[pool] = totals.get(pool, 0.0) + credit
        else:
            step = credit if credit > 0 else 1.0
            totals[pool] = totals.get(pool, 0.0) + step
    return totals


def _audit_rec_bonus(audits, audit_roles=(), audit_role_requirements=None,
                     audit_purpose=None) -> int:
    """Count formal audit seats matching each role's effective audit_purpose."""
    bonus = 0
    reqs = audit_role_requirements if isinstance(audit_role_requirements, Mapping) else {}
    for idx, candidate in enumerate(audits):
        role = audit_roles[idx] if idx < len(audit_roles) else None
        purpose = audit_purpose
        if role is not None and isinstance(reqs.get(role), Mapping):
            spec = reqs[role]
            if "audit_purpose" in spec:
                purpose = spec.get("audit_purpose")
        if purpose and purpose in (candidate.get("recommended_roles") or ()):
            bonus += 1
    return bonus


def _p1_number(value, name, low, high, code):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(code)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(code) from None
    if not math.isfinite(number) or not low <= number <= high:
        raise ValueError(code)
    return number


def _p1_formal_cost(selected):
    return sum(float(cand["credit_multiplier"]) for cand in selected)


def _p1_inherited_formal_cost(selected, exec_count, fwd):
    values = {}
    for key in ("inherited_exec_cost", "formal_expected_cost"):
        value = fwd.get(key)
        if value is not None:
            values[key] = _p1_number(value, key, 0.0, math.inf, key + "_invalid")
    cost = _p1_formal_cost(selected)
    if exec_count == 0:
        return values.get("formal_expected_cost", cost + values.get("inherited_exec_cost", 0.0))
    return cost


def _required_advisory(fwd, default):
    value = fwd.get("require_advisory")
    if value is not None and not isinstance(value, bool):
        raise ValueError("require_advisory_invalid")
    return default if value is None else value
