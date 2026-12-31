"""Audit capability requirements and pool role allowlist evaluation."""
from collections.abc import Mapping

from synodx.runtime.evidence.capability_evidence_tiers import AUDIT_RANK, CURRENT_TIER_TAXONOMY_VERSION
from synodx.policy.routing.selection_policy_primitives import ADVISORY_ROLE_RE, SelectionPolicyError, _ADVISORY_ROLE_RE, _is_nonbool_int, _tier_mapping, is_protected_audit_seat

VALID_AUDIT_PURPOSES = frozenset({
    "general", "plan_review", "architecture_review", "spec_contract_audit",
    "diff_review", "repo_audit", "cross_family_second_opinion",
})
VALID_AUDIT_CONTEXT_MODES = frozenset({"auto", "inline", "packaged_repo", "readonly_repo"})
INLINE_FIRST_AUDIT_PURPOSES = frozenset({
    "plan_review", "architecture_review", "spec_contract_audit",
    "cross_family_second_opinion",
})
VALID_REQUIRED_TOOL_ACCESS = frozenset({"any", "readonly_repo"})
VALID_ADVISORY_SEAT_TOOL_ACCESS = frozenset({"inherit", "any", "readonly_repo"})
VALID_EFFORT_LEVELS = frozenset({"low", "medium", "high", "xhigh"})
DEFAULT_PACKAGED_CONTEXT_MAX_BYTES = 196608
_AUDIT_CAPABILITY_POLICY_CHOICES = {
    "default_context_mode": VALID_AUDIT_CONTEXT_MODES,
    "formal_seat_tool_access": VALID_REQUIRED_TOOL_ACCESS,
    "advisory_seat_tool_access": VALID_ADVISORY_SEAT_TOOL_ACCESS,
}
_AUDIT_CAPABILITY_POLICY_INT_RANGES = {
    "packaged_context_max_bytes": (4096, 10485760),
    "packaged_context_max_files": (1, 200),
    "max_wave_overflow_reroutes": (0, 16),
    "audit_max_failover_attempts": (0, 3),
}
_AUDIT_CAPABILITY_POLICY_BOOL_FIELDS = (
    "allow_attachment_offload", "audit_auto_failover_enabled",
    "audit_lazy_reprobe_on_config_changed",
    "allow_auto_overflow_to_readonly_repo",
    "allow_unmediated_readonly_overflow",
)
_AUDIT_CAPABILITY_POLICY_FIELDS = frozenset({
    *_AUDIT_CAPABILITY_POLICY_CHOICES,
    *_AUDIT_CAPABILITY_POLICY_INT_RANGES,
    *_AUDIT_CAPABILITY_POLICY_BOOL_FIELDS,
    "audit_purpose_effort_overrides",
})
def default_audit_capability_policy() -> dict:
    return {
        "default_context_mode": "auto",
        "formal_seat_tool_access": "any",
        "advisory_seat_tool_access": "inherit",
        "packaged_context_max_bytes": DEFAULT_PACKAGED_CONTEXT_MAX_BYTES,
        "packaged_context_max_files": 20,
        "allow_attachment_offload": True,
        "max_wave_overflow_reroutes": 4,
        "audit_auto_failover_enabled": True,
        "audit_max_failover_attempts": 1,
        "audit_lazy_reprobe_on_config_changed": False,
        "allow_auto_overflow_to_readonly_repo": True,
        "allow_unmediated_readonly_overflow": False,
        "audit_purpose_effort_overrides": {},
    }
def _audit_capability_invalid():
    raise SelectionPolicyError("audit_capability_policy_invalid")
def _normalize_purpose_effort_overrides(raw) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        _audit_capability_invalid()
    out: dict[str, str] = {}
    for key in sorted(raw, key=str):
        if not isinstance(key, str) or key not in VALID_AUDIT_PURPOSES:
            _audit_capability_invalid()
        value = raw[key]
        if not isinstance(value, str) or value not in VALID_EFFORT_LEVELS:
            _audit_capability_invalid()
        out[key] = value
    return out
def normalize_audit_capability_policy(raw) -> dict:
    if raw is None:
        return default_audit_capability_policy()
    if not isinstance(raw, Mapping):
        raise SelectionPolicyError("audit_capability_policy_invalid")
    if set(raw) - _AUDIT_CAPABILITY_POLICY_FIELDS:
        raise SelectionPolicyError("audit_capability_policy_unknown_field")
    result = default_audit_capability_policy()
    for key, choices in _AUDIT_CAPABILITY_POLICY_CHOICES.items():
        if key in raw:
            value = raw[key]
            if not isinstance(value, str) or value not in choices:
                _audit_capability_invalid()
            result[key] = value
    for key, (low, high) in _AUDIT_CAPABILITY_POLICY_INT_RANGES.items():
        if key in raw:
            value = raw[key]
            if not _is_nonbool_int(value) or not low <= value <= high:
                _audit_capability_invalid()
            result[key] = value
    for key in _AUDIT_CAPABILITY_POLICY_BOOL_FIELDS:
        if key in raw:
            if type(raw[key]) is not bool:
                _audit_capability_invalid()
            result[key] = raw[key]
    if "audit_purpose_effort_overrides" in raw:
        result["audit_purpose_effort_overrides"] = _normalize_purpose_effort_overrides(
            raw["audit_purpose_effort_overrides"]
        )
    return result
def resolve_honest_audit_effort(
    audit_purpose: str,
    *,
    supported_efforts=None,
    audit_policy: Mapping | None = None,
) -> tuple[str | None, str]:
    """Return `(effort, reason)` only when override is configured and model-supported."""
    if audit_purpose not in VALID_AUDIT_PURPOSES:
        raise SelectionPolicyError("audit_purpose_invalid")
    policy = normalize_audit_capability_policy(audit_policy)
    override = policy["audit_purpose_effort_overrides"].get(audit_purpose)
    if override is None:
        return None, "no_purpose_override"
    if isinstance(supported_efforts, (list, tuple, set, frozenset)):
        normalized = [
            item.strip().lower() for item in supported_efforts
            if isinstance(item, str) and item.strip().lower() in VALID_EFFORT_LEVELS
        ]
    else:
        normalized = []
    if not normalized:
        return None, "model_efforts_undeclared"
    if override in normalized:
        return override, "purpose_override_applied"
    return None, "purpose_override_unsupported_by_model"
def resolve_audit_capability_requirement(
    role: str,
    *,
    audit_purpose: str = "general",
    cli_context_mode: str | None = None,
    audit_policy: Mapping | None = None,
    legacy_require_readonly_repo: bool = False,
    cli_require_readonly_repo: bool = False,
    cli_require_sri: bool = False,
    config_require_sri: bool = False,
    is_wave_or_batch: bool = False,
) -> dict:
    if audit_purpose not in VALID_AUDIT_PURPOSES:
        raise SelectionPolicyError("audit_purpose_invalid")
    if cli_context_mode is not None and cli_context_mode not in VALID_AUDIT_CONTEXT_MODES:
        raise SelectionPolicyError("audit_context_mode_invalid")
    policy = normalize_audit_capability_policy(audit_policy)
    is_advisory = bool(isinstance(role, str) and ADVISORY_ROLE_RE.fullmatch(role.strip()))
    requested = cli_context_mode if cli_context_mode is not None else policy["default_context_mode"]
    result = {
        "role": role, "is_advisory": is_advisory, "audit_purpose": audit_purpose,
        "required_tool_access": "any", "require_sensitive_read_isolation": False,
        "requested_context_mode": requested,
        "effective_context_mode": "inline", "effective_source": None,
    }
    if cli_require_sri or config_require_sri:
        result.update(
            required_tool_access="readonly_repo",
            require_sensitive_read_isolation=True,
            effective_context_mode="readonly_repo",
            effective_source=("cli_sri" if cli_require_sri else "project_sri"),
        )
        return result
    formal_ro = bool(legacy_require_readonly_repo
                     or policy["formal_seat_tool_access"] == "readonly_repo")
    advisory_access = policy["advisory_seat_tool_access"]
    if not is_advisory or advisory_access == "inherit":
        ro_floor = "readonly_repo" if formal_ro else "any"
    else:
        ro_floor = advisory_access
    decoupled = False
    if cli_require_readonly_repo:
        if (not is_wave_or_batch or not is_advisory
                or advisory_access != "any"):
            result.update(
                required_tool_access="readonly_repo",
                effective_context_mode="readonly_repo",
                effective_source="cli_explicit_ro",
            )
            return result
        decoupled = True
        result["effective_source"] = "advisory_cli_ro_decoupled"
    ctx_source = ("cli_context_mode" if cli_context_mode is not None
                  else "policy_default_context_mode")
    if requested == "readonly_repo":
        result.update(required_tool_access="readonly_repo",
                      effective_context_mode="readonly_repo", effective_source=ctx_source)
    elif requested in ("inline", "packaged_repo"):
        result.update(effective_context_mode=requested,
                      required_tool_access=ro_floor, effective_source=ctx_source)
    elif audit_purpose == "repo_audit":
        result.update(required_tool_access="readonly_repo",
                      effective_context_mode="readonly_repo",
                      effective_source="purpose_repo_audit")
    elif audit_purpose == "diff_review":
        result.update(effective_context_mode="packaged_repo",
                      required_tool_access=ro_floor,
                      effective_source="purpose_diff_review")
    else:
        result.update(
            effective_context_mode=("readonly_repo" if ro_floor == "readonly_repo" else "inline"),
            required_tool_access=ro_floor,
            effective_source=("policy_ro_floor" if ro_floor == "readonly_repo"
                              else "purpose_inline_first"),
        )
    if decoupled and result["required_tool_access"] == "any":
        result["effective_source"] = "advisory_cli_ro_decoupled"
    return result


def evaluate_overflow_readonly_promotion(
    audit_policy: Mapping | None,
    *,
    seat_requirement: Mapping | None,
    has_mediated_readonly_executor: bool | None = None,
) -> dict:
    """Evaluate whether a packaged-context overflow may escalate to readonly_repo."""
    policy = normalize_audit_capability_policy(audit_policy)
    req = seat_requirement if isinstance(seat_requirement, Mapping) else {}
    if (req.get("requested_context_mode") != "auto"
            or req.get("effective_context_mode") != "packaged_repo"):
        return {
            "applicable": False,
            "is_auto_escalation": False,
            "allowed": True,
            "reason": None,
        }
    if req.get("required_tool_access") == "readonly_repo":
        return {
            "applicable": True,
            "is_auto_escalation": False,
            "allowed": True,
            "reason": None,
        }
    if not policy["allow_auto_overflow_to_readonly_repo"]:
        return {
            "applicable": True,
            "is_auto_escalation": True,
            "allowed": False,
            "reason": "overflow_to_readonly_repo_blocked",
        }
    if (not policy["allow_unmediated_readonly_overflow"]
            and has_mediated_readonly_executor is not True):
        return {
            "applicable": True,
            "is_auto_escalation": True,
            "allowed": False,
            "reason": "overflow_unmediated_readonly_blocked",
        }
    return {
        "applicable": True,
        "is_auto_escalation": True,
        "allowed": True,
        "reason": None,
    }
def _valid_role_rule(token: str) -> bool:
    if token in ("EXEC-E1", "EXEC-E2", "EXEC-E3", "REVIEW", "SUP", "EXEC", "AUDIT", "ADVISORY"):
        return True
    if token.startswith("REVIEW-") and len(token) > len("REVIEW-"):
        return True
    if token.startswith("SUP-") and len(token) > len("SUP-"):
        return True
    if _ADVISORY_ROLE_RE.fullmatch(token):
        return True
    return False
def normalize_pool_allowed_roles(value) -> dict[str, list[str]]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise SelectionPolicyError("pool_allowed_roles_invalid")
    result: dict[str, list[str]] = {}
    for raw_pool, raw_roles in value.items():
        if (not isinstance(raw_pool, str) or not raw_pool.strip()
                or raw_pool.strip() == "unknown"):
            raise SelectionPolicyError("pool_allowed_roles_invalid")
        pool = raw_pool.strip()
        if pool in result or not isinstance(raw_roles, list):
            raise SelectionPolicyError("pool_allowed_roles_invalid")
        roles: list[str] = []
        seen: set[str] = set()
        for raw_role in raw_roles:
            if not isinstance(raw_role, str) or not raw_role.strip():
                raise SelectionPolicyError("pool_allowed_roles_invalid")
            role = raw_role.strip()
            if not _valid_role_rule(role):
                raise SelectionPolicyError("pool_allowed_roles_invalid")
            if role not in seen:
                seen.add(role)
                roles.append(role)
        result[pool] = roles
    return result
def _role_rule_matches(rule: str, role: str) -> bool:
    if rule == "EXEC":
        return role.startswith("EXEC-") and len(role) > len("EXEC-")
    if rule == "REVIEW":
        return role == "REVIEW" or (
            role.startswith("REVIEW-") and len(role) > len("REVIEW-"))
    if rule == "SUP":
        return role == "SUP" or (
            role.startswith("SUP-") and len(role) > len("SUP-"))
    if rule == "AUDIT":
        return (role in ("REVIEW", "SUP")
                or (role.startswith("REVIEW-") and bool(role[len("REVIEW-"):].strip()))
                or (role.startswith("SUP-") and bool(role[len("SUP-"):].strip())))
    if rule == "ADVISORY":
        return bool(_ADVISORY_ROLE_RE.fullmatch(role))
    return rule == role
def evaluate_pool_role_allowed(pool: str, role: str | None,
                               policy: Mapping | None) -> bool:
    if not isinstance(policy, Mapping):
        return True
    allowed_map = (policy.get("pool_allowed_roles")
                   if "pool_allowed_roles" in policy else policy)
    if not isinstance(allowed_map, Mapping):
        return True
    pool_name = pool.strip() if isinstance(pool, str) else ""
    if not pool_name:
        return True
    raw_rules = allowed_map.get(pool_name)
    if not raw_rules:
        return True
    if not isinstance(raw_rules, (list, tuple, set, frozenset)):
        return False
    if not isinstance(role, str) or not role.strip():
        return False
    role_name = role.strip()
    return any(isinstance(rule, str) and _role_rule_matches(rule.strip(), role_name)
               for rule in raw_rules)


def resolve_audit_role_min_rank(
    audit_roles, role_min_tiers: Mapping[str, str] | None = None, *,
    taxonomy_version: int = CURRENT_TIER_TAXONOMY_VERSION,
) -> dict[str, int]:
    tiers = _tier_mapping(
        {} if role_min_tiers is None else role_min_tiers,
        AUDIT_RANK, audit=True, taxonomy_version=taxonomy_version)
    result = {}
    for seat in audit_roles:
        key = seat if seat in tiers else max(
            (key for key in tiers if seat.startswith(key)), key=len, default=None)
        rank = AUDIT_RANK[tiers[key]] if key is not None else (
            2 if is_protected_audit_seat(seat) else 1)
        if is_protected_audit_seat(seat) and rank < 2:
            raise SelectionPolicyError("auditor_capability_floor_violation")
        result[seat] = rank
    return result
