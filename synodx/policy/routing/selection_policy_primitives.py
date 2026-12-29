"""Shared primitives and constants for user selection policy composition."""
import re
from collections.abc import Mapping, Sequence, Set

from synodx.runtime.evidence.capability_evidence_tiers import AUDIT_RANK, CURRENT_TIER_TAXONOMY_VERSION, normalize_capability_tier, parse_tier_taxonomy_version
from synodx.policy.routing.cost_quota_policy import DEFAULT_COST_BALANCE_MODE, VALID_COST_BALANCE_MODES

SELECTION_POLICY_SCHEMA = "user-model-selection-policy/1"
SELECTION_RESULT_SCHEMA = "user-model-selection-result/1"
from synodx.policy.config.model_family_generation import (
    UNKNOWN_GENERATION_FAMILIES as UNKNOWN_FAMILY_SENTINELS,
)
def resolve_effective_family(profile: Mapping | None) -> str:
    for key in ("origin_family", "declared_family"):
        value = profile.get(key) if isinstance(profile, Mapping) else None
        if isinstance(value, str) and value.strip() not in UNKNOWN_FAMILY_SENTINELS:
            return value.strip()
    return "unknown"
RANKING_PREFERENCES = ("capability_first", "cost_first")
_FILTER_FIELDS = (
    "include_pools", "exclude_pools", "include_families", "exclude_families",
    "include_models", "exclude_models", "exclude_model_prefixes",
)
class SelectionPolicyError(ValueError):
    def __init__(self, code, message=""):
        self.code = code
        super().__init__(message or code)
DEFAULT_TRAIT_MIN_EXEC_RANKS: dict[str, int] = {
    "core_architecture": 3,
    "high_risk_contract": 3,
    "domain_module": 2,
    "adapter_integration": 2,
    "test_scaffold": 1,
    "fixture_generation": 1,
}
VALID_TASK_TRAITS = frozenset(DEFAULT_TRAIT_MIN_EXEC_RANKS)
HARD_FLOOR_TRAITS = frozenset({"core_architecture", "high_risk_contract"})
_DEFAULT_COST_TOLERANCE_RATIO = 0.05
_DEFAULT_COST_TOLERANCE_ABS = 0.0
_DEFAULT_ADVISORY_PAID_COST_CAP_RATIO = 0.20
_DEFAULT_DEFICIT_DECAY_HALF_LIFE_SEC = 86400.0
_DEFAULT_DEFICIT_CLAMP_MAX = 2.0
_POLICY_FLOAT_DEFAULTS = {
    "cost_tolerance_ratio": _DEFAULT_COST_TOLERANCE_RATIO,
    "cost_tolerance_abs": _DEFAULT_COST_TOLERANCE_ABS,
    "advisory_paid_cost_cap_ratio": _DEFAULT_ADVISORY_PAID_COST_CAP_RATIO,
    "deficit_decay_half_life_sec": _DEFAULT_DEFICIT_DECAY_HALF_LIFE_SEC,
    "deficit_clamp_max": _DEFAULT_DEFICIT_CLAMP_MAX,
}
_POLICY_FLOAT_RANGES = {
    "cost_tolerance_ratio": (0.0, 0.5, "cost_tolerance_invalid"),
    "cost_tolerance_abs": (0.0, 10.0, "cost_tolerance_invalid"),
    "advisory_paid_cost_cap_ratio": (0.0, 1.0, "advisory_paid_cost_cap_invalid"),
    "deficit_decay_half_life_sec": (60.0, 2592000.0, "deficit_policy_invalid"),
    "deficit_clamp_max": (0.1, 20.0, "deficit_policy_invalid"),
}


def _is_nonbool_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_protected_audit_seat(seat: str) -> bool:
    return seat in ("SUP", "REVIEW") or seat.startswith(("SUP-", "REVIEW-"))
def _string(value):
    if not isinstance(value, str) or not value.strip() or value.strip() == "unknown":
        raise SelectionPolicyError("invalid_selection_policy")
    return value.strip()
def _strings(value):
    if isinstance(value, (str, bytes)) or not isinstance(value, (Sequence, Set)):
        raise SelectionPolicyError("invalid_selection_policy")
    return frozenset(_string(item) for item in value)
def _parse_policy_taxonomy_version(raw, *, default: int = 1) -> int:
    try:
        return parse_tier_taxonomy_version(raw, default=default)
    except ValueError:
        raise SelectionPolicyError("tier_taxonomy_version_invalid") from None
def _tier_mapping(value, tiers, *, audit=False,
                  taxonomy_version: int = CURRENT_TIER_TAXONOMY_VERSION):
    ver = _parse_policy_taxonomy_version(
        taxonomy_version, default=CURRENT_TIER_TAXONOMY_VERSION)
    if not isinstance(value, Mapping):
        raise SelectionPolicyError("invalid_selection_policy")
    result = {}
    for key, raw_tier in value.items():
        key = _string(key)
        if not isinstance(raw_tier, str):
            raise SelectionPolicyError("invalid_selection_policy")
        tier = normalize_capability_tier(raw_tier, taxonomy_version=ver)
        if tier is None or tier not in tiers:
            raise SelectionPolicyError("invalid_selection_policy")
        if audit and is_protected_audit_seat(key) and AUDIT_RANK[tier] < 2:
            raise SelectionPolicyError("auditor_capability_floor_violation")
        result[key] = tier
    return result
ADVISORY_ROLE_RE = re.compile(r"^ADVISORY-[1-9]\d*$")
_ADVISORY_ROLE_RE = ADVISORY_ROLE_RE


_FAMILY_TOKEN_RE = re.compile(r"[A-Za-z0-9._:/-]+")


def normalize_family_tokens(values, *, strict: bool = True) -> list[str]:
    """Split comma-separated family identifiers, trim, deduplicate, and sort."""
    if values is None:
        return []
    if isinstance(values, str):
        items = [values]
    elif isinstance(values, (list, tuple, set, frozenset)):
        items = list(values)
    elif strict:
        raise SelectionPolicyError("invalid_family_token")
    else:
        return []
    tokens = []
    for item in items:
        if not isinstance(item, str):
            if strict:
                raise SelectionPolicyError("invalid_family_token")
            continue
        for piece in item.split(","):
            token = piece.strip()
            if not token:
                if strict:
                    raise SelectionPolicyError("invalid_family_token")
                continue
            if strict and (token.lower() == "unknown"
                           or _FAMILY_TOKEN_RE.fullmatch(token) is None):
                raise SelectionPolicyError("invalid_family_token")
            tokens.append(token)
    return sorted(set(tokens))


def normalize_cost_balance_mode(value) -> str:
    if value is None:
        return DEFAULT_COST_BALANCE_MODE
    if not isinstance(value, str) or value not in VALID_COST_BALANCE_MODES:
        raise SelectionPolicyError("cost_balance_mode_invalid")
    return value
def _normalize_public_prior_path(value):
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise SelectionPolicyError("public_prior_path_invalid")
    return value.strip()
