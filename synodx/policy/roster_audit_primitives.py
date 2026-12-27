"""Layer 2 纯计算原语：dispatch roster 审计共享常量、异常与映射/文本基元。

唯一定义 ``DispatchRosterAuditError``、``SKIP_REASONS`` 与字段键元组，
由 ``dispatch_roster_audit`` 直接重导出以保持 ``is`` 同一性。仅依赖 stdlib。
"""

from __future__ import annotations

import math
from collections.abc import Mapping


_REASON_ORDER = (
    "tier_mismatch",
    "free_trial_circuit_open",
    "unprobed_or_expired",
    "cooldown_active",
    "pool_disabled",
    "overridden_by_prior_usage",
    "family_tainted",
    "quota_low",
    "role_binding",
    "pool_role_disallowed",
    "concurrency_limit",
    "max_credit_multiplier",
    "quota_exhausted",
    "unavailable",
    "no_catalog_candidate",
    "no_executor_profile",
    "probe_budget_deferred",
    "probe_failed",
    "evidence_ttl_unknown",
    "quota_evidence_missing",
    "cost_evidence_missing",
    "tool_access_incompatible",
    "audit_role_excluded",
)

SKIP_REASONS = frozenset(_REASON_ORDER)


_REASON_ALIASES = {
    "tier_mismatch": "tier_mismatch",
    "tier": "tier_mismatch",
    "tier_mismatches": "tier_mismatch",
    "free_trial_circuit_open": "free_trial_circuit_open",
    "unprobed_or_expired": "unprobed_or_expired",
    "unprobed": "unprobed_or_expired",
    "not_probed": "unprobed_or_expired",
    "expired": "unprobed_or_expired",
    "expired_probe": "unprobed_or_expired",
    "evidence_missing": "unprobed_or_expired",
    "evidence_stale": "unprobed_or_expired",
    "stale_evidence": "unprobed_or_expired",
    "probe_missing": "unprobed_or_expired",
    "probe_or_evidence": "unprobed_or_expired",
    "cooldown": "cooldown_active",
    "cooldowns": "cooldown_active",
    "in_cooldown": "cooldown_active",
    "model_cooldown": "cooldown_active",
    "pool_disabled": "pool_disabled",
    "disabled_pool": "pool_disabled",
    "disabled_pools": "pool_disabled",
    "pool_gate_disabled": "pool_disabled",
    "pool_disabled_by_gate": "pool_disabled",
    "disabled_by_pool_gate": "pool_disabled",
    "disabled_by_default_pool_policy": "pool_disabled",
    "blocked_by_pool_gate": "pool_disabled",
    "gate_disabled": "pool_disabled",
    "overridden_by_prior_usage": "overridden_by_prior_usage",
    "prior_usage": "overridden_by_prior_usage",
    "prior_usage_overridden": "overridden_by_prior_usage",
    "prior_usage_winner": "overridden_by_prior_usage",
    "family_tainted": "family_tainted",
    "tainted": "family_tainted",
    "tainted_family": "family_tainted",
    "origin_family_tainted": "family_tainted",
    "quota_low": "quota_low",
    "low_quota": "quota_low",
    "quota_near_limit": "quota_low",
    "role_binding": "role_binding",
    "role_bindings": "role_binding",
    "role_bound": "role_binding",
    "binding_mismatch": "role_binding",
    "role_binding_mismatch": "role_binding",
    "role_binding_ambiguous": "role_binding",
    "concurrency_limit": "concurrency_limit",
    "concurrency": "concurrency_limit",
    "pool_concurrency_limit": "concurrency_limit",
    "concurrency_capped": "concurrency_limit",
    "pool_full": "concurrency_limit",
    "max_credit_multiplier": "max_credit_multiplier",
    "credit_limit": "max_credit_multiplier",
    "over_max_credit": "max_credit_multiplier",
    "credit_too_high": "max_credit_multiplier",
    "max_credit_exceeded": "max_credit_multiplier",
    "quota_exhausted": "quota_exhausted",
    "quota_exhausted_model": "quota_exhausted",
    "exhausted": "quota_exhausted",
    "unavailable": "unavailable",
    "no_catalog_candidate": "no_catalog_candidate",
    "no_executor_profile": "no_executor_profile",
    "probe_budget_deferred": "probe_budget_deferred",
    "probe_failed": "probe_failed",
    "evidence_ttl_unknown": "evidence_ttl_unknown",
    "quota_evidence_missing": "quota_evidence_missing",
    "cost_evidence_missing": "cost_evidence_missing",
    "tool_access_incompatible": "tool_access_incompatible",
    "tool_access": "tool_access_incompatible",
    "readonly_repo_required": "tool_access_incompatible",
    "sri_required": "tool_access_incompatible",
    "audit_role_excluded": "audit_role_excluded",
    "role_excluded": "audit_role_excluded",
}

_POOL_KEYS = ("backend_pool_id", "pool", "pool_id", "account_group_id", "runtime_id")
_MODEL_KEYS = ("model_id", "exact_model_id", "model", "configured_model_id")
_FAMILY_KEYS = ("origin_family", "declared_family", "family")

_COST_KEYS = (
    "credit_multiplier",
    "credit_cost",
    "credit",
    "cost",
    "estimated_credit",
    "estimated_credit_multiplier",
    "price",
)
_LOW_FLAG_KEYS = ("low_cost", "zero_cost", "free", "is_low_cost")
_COST_TIER_KEYS = ("cost_tier", "credit_tier", "price_tier")


class DispatchRosterAuditError(ValueError):
    """Roster audit policy failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(message or code)


def _is_finite_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


def _text(value) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _first_text(row, keys) -> str | None:
    if not isinstance(row, Mapping):
        return None
    for key in keys:
        value = _text(row.get(key))
        if value is not None:
            return value
    return None


def _decode_pair_key(key) -> tuple[str, str] | None:
    text = _text(key)
    if text is None:
        return None
    for separator in (":", "/"):
        if text.count(separator) == 1:
            left, right = text.split(separator, 1)
            pool = _text(left)
            model = _text(right)
            if pool and model:
                return pool, model
    return None


def _row_pair(row, profile_map=None) -> tuple[str | None, str | None]:
    if not isinstance(row, Mapping):
        return None, None
    pool = _first_text(row, _POOL_KEYS)
    model = _first_text(row, _MODEL_KEYS)
    for nested_key in ("candidate", "profile", "row"):
        nested = row.get(nested_key)
        if isinstance(nested, Mapping):
            if pool is None:
                pool = _first_text(nested, _POOL_KEYS)
            if model is None:
                model = _first_text(nested, _MODEL_KEYS)
    profile_id = _text(row.get("profile_id"))
    if (pool is None or model is None) and profile_id and profile_map:
        mapped = profile_map.get(profile_id)
        if mapped is not None:
            pool = pool or mapped[0]
            model = model or mapped[1]
    if (pool is None or model is None) and profile_id:
        decoded = _decode_pair_key(profile_id)
        if decoded is not None:
            pool = pool or decoded[0]
            model = model or decoded[1]
    return pool, model


def _row_family(row) -> str | None:
    return _first_text(row, _FAMILY_KEYS)


def _walk_mappings(value, depth=0, seen=None):
    if depth > 4:
        return
    if seen is None:
        seen = set()
    if isinstance(value, Mapping):
        identity = id(value)
        if identity in seen:
            return
        seen.add(identity)
        yield value
        for sub in value.values():
            if isinstance(sub, (Mapping, list, tuple, set)):
                yield from _walk_mappings(sub, depth + 1, seen)
    elif isinstance(value, (list, tuple, set)):
        identity = id(value)
        if identity in seen:
            return
        seen.add(identity)
        for item in value:
            if isinstance(item, (Mapping, list, tuple, set)):
                yield from _walk_mappings(item, depth + 1, seen)


def _normalize_skip_reason(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if not text:
        return None
    if text in SKIP_REASONS:
        return text
    if text in _REASON_ALIASES:
        return _REASON_ALIASES[text]
    if ":" in text:
        head = text.split(":", 1)[0].strip()
        if head in SKIP_REASONS:
            return head
        return _REASON_ALIASES.get(head)
    return None


def _row_reasons(row, depth=0) -> set[str]:
    found: set[str] = set()
    if not isinstance(row, Mapping) or depth > 2:
        return found
    multi_fields = (
        "reasons", "skip_reasons", "filter_reasons", "reason_codes",
        "codes", "deselection_reasons",
    )
    for field in multi_fields:
        values = row.get(field)
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, (list, tuple, set)):
            continue
        for item in values:
            reason = _normalize_skip_reason(item)
            if reason is not None:
                found.add(reason)
    single_fields = (
        "reason", "skip_reason", "filter_reason", "deselection_reason",
        "code", "reason_code", "status", "disposition", "gate_status",
    )
    for field in single_fields:
        reason = _normalize_skip_reason(row.get(field))
        if reason is not None:
            found.add(reason)
    for reason in SKIP_REASONS:
        if row.get(reason) is True:
            found.add(reason)
    for key in ("diagnostics", "filter", "filter_result", "diagnostic"):
        nested = row.get(key)
        if isinstance(nested, Mapping):
            found |= _row_reasons(nested, depth + 1)
    return found


def _first_sequence_field(row):
    for key in ("models", "preferred_models", "model_ids", "exact_models", "items", "entries"):
        value = row.get(key)
        if isinstance(value, (list, tuple, set)):
            return value
    return None
