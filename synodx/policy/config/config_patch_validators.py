"""Layer 2 纯计算：分层配置补丁校验、档位归一化与冗余覆盖裁剪。"""

from __future__ import annotations

import math
from collections.abc import Mapping

from synodx.runtime.evidence.capability_evidence_tiers import AUDIT_RANK, ALLOWED_DEGRADED_AUDIT_TIERS, CURRENT_TIER_TAXONOMY_VERSION, normalize_capability_tier, parse_tier_taxonomy_version
from synodx.policy.routing.cost_routing_policy import normalize_model_credit_multipliers
from synodx.policy.config.model_selection_config_helper import MODEL_DICT_FIELDS, ambiguous_tier_edit
from synodx.policy.plan_review.routine_review_scope_policy import (
    normalize_routine_package_review_policy,
)
from synodx.policy.routing.user_selection_policy import ALL_TIERS

_DEGRADED_FALLBACK_TIERS = ALLOWED_DEGRADED_AUDIT_TIERS
_DICT_FIELDS = ("pool_gates", "pool_usage_weights", "pool_concurrency_limits",
               "audit_role_min_tiers", "capability_evidence_policy",
               "model_credit_multipliers", "pool_allowed_roles",
               "runtime_gc_policy", "scheduler_routing", "session_rotation_policy",
               "long_horizon_policy", "cascade_routing_policy", "audit_capability_policy",
               "online_calibration_policy", "routine_package_review_policy",
               "approved_verifiers", "plugin_configs", "pool_model_controls", *MODEL_DICT_FIELDS)
_PRUNE_DELTA_DICT_FIELDS = (
    "pool_gates", "pool_usage_weights", "pool_concurrency_limits",
    "model_credit_multipliers", "model_tier_overrides", "pool_preferred_models",
)


class LayeredConfigError(ValueError):
    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


def _finite(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise LayeredConfigError("watchdog_timeout_invalid")
    return float(value)


def _merge_trait_min_ranks(current, overlay: Mapping) -> dict:
    merged = dict(current) if isinstance(current, Mapping) else {}
    for trait, rank in overlay.items():
        if rank is None:
            merged.pop(trait, None)
        else:
            merged[trait] = rank
    return merged


def _parse_layer_taxonomy_version(raw, *, default: int = 1) -> int:
    try:
        return parse_tier_taxonomy_version(raw, default=default)
    except ValueError:
        raise LayeredConfigError("tier_taxonomy_version_invalid") from None


def _resolve_patch_taxonomy_version(patch: Mapping) -> int:
    if not isinstance(patch, Mapping):
        return 1
    return _parse_layer_taxonomy_version(
        patch.get("tier_taxonomy_version"), default=1)


def _degraded_fallback_tiers(
    value, *, taxonomy_version: int = CURRENT_TIER_TAXONOMY_VERSION
) -> list[str]:
    ver = _parse_layer_taxonomy_version(
        taxonomy_version, default=CURRENT_TIER_TAXONOMY_VERSION)
    if isinstance(value, str) or not isinstance(value, list) or not value:
        raise LayeredConfigError("degraded_audit_fallback_tiers_invalid")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise LayeredConfigError("degraded_audit_fallback_tiers_invalid")
        norm = normalize_capability_tier(item, taxonomy_version=ver)
        if norm is None or norm not in _DEGRADED_FALLBACK_TIERS:
            raise LayeredConfigError("degraded_audit_fallback_tiers_invalid")
        if norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def _normalize_layer_tier_overrides(value, ver: int) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise LayeredConfigError("model_tier_overrides_invalid")
    result: dict[str, str] = {}
    for raw_k, raw_v in value.items():
        if not isinstance(raw_k, str) or not raw_k.strip() or raw_k.strip() == "unknown":
            raise LayeredConfigError("model_tier_overrides_invalid")
        key = raw_k.strip()
        if key in result or not isinstance(raw_v, str):
            raise LayeredConfigError("model_tier_overrides_invalid")
        tier = normalize_capability_tier(raw_v, taxonomy_version=ver)
        if tier not in ALL_TIERS or (key == "@implicit_s1" and tier not in AUDIT_RANK):
            raise LayeredConfigError("model_tier_overrides_invalid")
        result[key] = tier
    return result


def _normalize_layer_audit_min_tiers(value, ver: int) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise LayeredConfigError("invalid_selection_policy")
    result: dict[str, str] = {}
    for raw_k, raw_v in value.items():
        if not isinstance(raw_k, str) or not raw_k.strip() or raw_k.strip() == "unknown":
            raise LayeredConfigError("invalid_selection_policy")
        key = raw_k.strip()
        if key in result or not isinstance(raw_v, str):
            raise LayeredConfigError("invalid_selection_policy")
        tier = normalize_capability_tier(raw_v, taxonomy_version=ver)
        if tier is None:
            raise LayeredConfigError("invalid_selection_policy")
        result[key] = tier
    return result


def _normalize_layer_tier_fields(raw: Mapping, *, invoke_validator) -> dict:
    ver = _parse_layer_taxonomy_version(
        raw.get("tier_taxonomy_version"), default=1)
    normalized = dict(raw)
    if "model_tier_overrides" in normalized:
        normalized["model_tier_overrides"] = _normalize_layer_tier_overrides(
            normalized["model_tier_overrides"], ver)
    if "audit_role_min_tiers" in normalized:
        normalized["audit_role_min_tiers"] = _normalize_layer_audit_min_tiers(
            normalized["audit_role_min_tiers"], ver)
    if "degraded_audit_fallback_tiers" in normalized:
        normalized["degraded_audit_fallback_tiers"] = _degraded_fallback_tiers(
            normalized["degraded_audit_fallback_tiers"], taxonomy_version=ver)
    if "model_credit_multipliers" in normalized:
        normalized["model_credit_multipliers"] = invoke_validator(
            lambda v: normalize_model_credit_multipliers(v, taxonomy_version=ver),
            normalized["model_credit_multipliers"],
        )
    if "routine_package_review_policy" in normalized:
        normalized["routine_package_review_policy"] = invoke_validator(
            lambda v: normalize_routine_package_review_policy(v, taxonomy_version=ver),
            normalized["routine_package_review_policy"],
        )
    if "tier_taxonomy_version" in normalized:
        normalized["tier_taxonomy_version"] = CURRENT_TIER_TAXONOMY_VERSION
    return normalized


def _validate_pool_allowed_roles_patch(patch: Mapping) -> None:
    """Atomically pre-check normalized pool keys before any merge mutation."""
    seen_norm_keys: set[str] = set()
    for raw_k in patch:
        if not isinstance(raw_k, str):
            raise LayeredConfigError("pool_allowed_roles_invalid")
        norm_k = raw_k.strip()
        if not norm_k or norm_k == "unknown" or norm_k in seen_norm_keys:
            raise LayeredConfigError("pool_allowed_roles_invalid")
        seen_norm_keys.add(norm_k)


def _prepare_credit_multiplier_patch(
    patch: Mapping, patch_ver: int
) -> list[tuple[str, object]]:
    entries: list[tuple[str, object]] = []
    seen: set[str] = set()
    for raw_k, sub_val in patch.items():
        if not isinstance(raw_k, str):
            raise LayeredConfigError("model_credit_multipliers_invalid")
        stripped = raw_k.strip()
        if not stripped or stripped == "unknown":
            raise LayeredConfigError("model_credit_multipliers_invalid")
        norm_k = normalize_capability_tier(stripped, taxonomy_version=patch_ver)
        if norm_k is None or norm_k in seen:
            raise LayeredConfigError("model_credit_multipliers_invalid")
        seen.add(norm_k)
        entries.append((norm_k, sub_val))
    return entries


def _prepare_tier_value_patch(
    patch: Mapping, patch_ver: int, *, error_code: str, require_all_tiers: bool
) -> list[tuple[str, object]]:
    entries: list[tuple[str, object]] = []
    seen: set[str] = set()
    for raw_k, sub_val in patch.items():
        if not isinstance(raw_k, str):
            raise LayeredConfigError(error_code)
        norm_k = raw_k.strip()
        if not norm_k or norm_k == "unknown" or norm_k in seen:
            raise LayeredConfigError(error_code)
        seen.add(norm_k)
        if sub_val is None:
            entries.append((norm_k, None))
            continue
        if not isinstance(sub_val, str):
            raise LayeredConfigError(error_code)
        norm_v = normalize_capability_tier(sub_val, taxonomy_version=patch_ver)
        if norm_v is None or (require_all_tiers and norm_v not in ALL_TIERS):
            raise LayeredConfigError(error_code)
        entries.append((norm_k, norm_v))
    return entries


def _apply_credit_multiplier_mapping(
    merged: dict, patch: Mapping, patch_ver: int
) -> None:
    entries = _prepare_credit_multiplier_patch(patch, patch_ver)
    for norm_k, sub_val in entries:
        stale = [
            ek for ek in merged
            if isinstance(ek, str)
            and normalize_capability_tier(
                ek, taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION) == norm_k
        ]
        for ek in stale:
            merged.pop(ek, None)
        if sub_val is not None:
            merged[norm_k] = sub_val


def _apply_tier_value_mapping(
    merged: dict, patch: Mapping, patch_ver: int, *,
    error_code: str, require_all_tiers: bool,
) -> None:
    entries = _prepare_tier_value_patch(
        patch, patch_ver, error_code=error_code,
        require_all_tiers=require_all_tiers)
    for norm_k, norm_v in entries:
        stale = [ek for ek in merged if isinstance(ek, str) and ek.strip() == norm_k]
        for ek in stale:
            merged.pop(ek, None)
        if norm_v is not None:
            merged[norm_k] = norm_v


def _apply_mapping(
    updated: dict, key: str, value: Mapping, *,
    patch_ver: int = CURRENT_TIER_TAXONOMY_VERSION,
) -> None:
    if key == "pool_allowed_roles":
        _validate_pool_allowed_roles_patch(value)
    current = updated.get(key)
    merged = dict(current) if isinstance(current, Mapping) else {}
    if key == "model_credit_multipliers":
        _apply_credit_multiplier_mapping(merged, value, patch_ver)
    elif key == "model_tier_overrides":
        _apply_tier_value_mapping(
            merged, value, patch_ver,
            error_code="model_tier_overrides_invalid", require_all_tiers=True)
    elif key == "audit_role_min_tiers":
        _apply_tier_value_mapping(
            merged, value, patch_ver,
            error_code="invalid_selection_policy", require_all_tiers=False)
    else:
        for sub, sub_val in value.items():
            if key == "pool_allowed_roles":
                norm_k = sub.strip()
                stale = [ek for ek in merged
                         if isinstance(ek, str) and ek.strip() == norm_k]
                for ek in stale:
                    merged.pop(ek, None)
                if sub_val is not None:
                    merged[norm_k] = sub_val
            elif (key == "cascade_routing_policy" and sub == "trait_min_exec_ranks"
                    and isinstance(sub_val, Mapping)):
                ranks = _merge_trait_min_ranks(merged.get(sub), sub_val)
                if ranks:
                    merged[sub] = ranks
                else:
                    merged.pop(sub, None)
            elif (key == "routine_package_review_policy" and sub == "audit_role_min_tiers"
                    and isinstance(sub_val, Mapping)):
                nested = dict(merged.get(sub)) if isinstance(merged.get(sub), Mapping) else {}
                _apply_tier_value_mapping(
                    nested, sub_val, patch_ver,
                    error_code="routine_package_review_policy_invalid",
                    require_all_tiers=False,
                )
                if nested:
                    merged[sub] = nested
                else:
                    merged.pop(sub, None)
            elif sub_val is None:
                merged.pop(sub, None)
            else:
                merged[sub] = sub_val
    if merged:
        updated[key] = merged
    else:
        updated.pop(key, None)


def _apply_patch(document: Mapping, patch: Mapping, *,
                 allowed_fields, invoke_validator) -> dict:
    if ambiguous_tier_edit(document, patch):
        raise LayeredConfigError("tier_taxonomy_version_required")
    patch_ver = _resolve_patch_taxonomy_version(patch)
    base_doc = {key: value for key, value in document.items() if key != "schema"}
    updated = _normalize_layer_tier_fields(base_doc, invoke_validator=invoke_validator)
    for key, value in patch.items():
        if key == "schema":
            continue
        if key not in allowed_fields:
            raise LayeredConfigError("unknown_config_field")
        if key == "tier_taxonomy_version":
            continue
        if value is None:
            updated.pop(key, None)
        elif key == "degraded_audit_fallback_tiers":
            updated[key] = _degraded_fallback_tiers(
                value, taxonomy_version=patch_ver)
        elif key in _DICT_FIELDS and isinstance(value, Mapping):
            _apply_mapping(updated, key, value, patch_ver=patch_ver)
        else:
            updated[key] = value
    updated["tier_taxonomy_version"] = CURRENT_TIER_TAXONOMY_VERSION
    return updated


def _normalize_gate_entry(value) -> dict | None:
    if type(value) is bool:
        return {"enabled": value, "reason": None}
    if (isinstance(value, Mapping) and "enabled" in value
            and type(value["enabled"]) is bool
            and set(value.keys()) <= {"enabled", "reason"}):
        reason = value.get("reason")
        if "reason" not in value or reason is None or isinstance(reason, str):
            return {"enabled": value["enabled"], "reason": reason or None}
    return None


def _subvalue_matches_global(field: str, proj_val, glob_val) -> bool:
    if field == "pool_gates":
        norm_proj = _normalize_gate_entry(proj_val)
        norm_glob = _normalize_gate_entry(glob_val)
        return norm_proj is not None and norm_glob is not None and norm_proj == norm_glob
    if field in ("pool_usage_weights", "model_credit_multipliers"):
        if (not isinstance(proj_val, bool) and not isinstance(glob_val, bool)
                and isinstance(proj_val, (int, float)) and isinstance(glob_val, (int, float))):
            return float(proj_val) == float(glob_val)
        return False
    return type(proj_val) is type(glob_val) and proj_val == glob_val


def _prune_project_redundant_overrides(project_body: Mapping, global_body: Mapping, *,
                                       invoke_validator) -> dict:
    norm_global = _normalize_layer_tier_fields(
        global_body, invoke_validator=invoke_validator)
    pruned = dict(project_body)
    for field in _PRUNE_DELTA_DICT_FIELDS:
        proj_map = pruned.get(field)
        glob_map = norm_global.get(field)
        if not isinstance(proj_map, Mapping) or not isinstance(glob_map, Mapping):
            continue
        kept = {
            key: value for key, value in proj_map.items()
            if not (key in glob_map and _subvalue_matches_global(field, value, glob_map[key]))
        }
        if kept:
            pruned[field] = kept
        else:
            pruned.pop(field, None)
    return pruned


def _changed(old_eff, old_prov, new_eff, new_prov) -> list:
    rows = []
    for key in sorted(set(old_eff) | set(new_eff)):
        if old_eff.get(key) == new_eff.get(key) and old_prov.get(key) == new_prov.get(key):
            continue
        rows.append({
            "field": key, "old_value": old_eff.get(key), "new_value": new_eff.get(key),
            "old_source": old_prov.get(key), "new_source": new_prov.get(key),
        })
    return rows
