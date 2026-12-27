"""Extracted submodule ``model_selection_config_normalize`` from ``model_selection_config_helper.py``."""

from collections.abc import Mapping
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION


MODEL_LIST_FIELDS = (
    "include_models", "exclude_models", "exclude_model_prefixes",
    "include_families", "exclude_families",
)


MODEL_DICT_FIELDS = (
    "model_tier_overrides", "pool_include_models", "pool_exclude_models",
    "pool_preferred_models", "role_model_bindings",
)


MODEL_CONTROL_DEFAULTS = {
    **{field: [] for field in MODEL_LIST_FIELDS},
    **{field: {} for field in MODEL_DICT_FIELDS},
    "pool_model_controls": {},
}


_POLICY_FIELDS = (
    "enforce_pool_gates", "default_pool_enabled", "pool_gates", "pool_usage_weights",
    "allowed_model_sources", "audit_role_min_tiers", "ranking_preference",
    *MODEL_LIST_FIELDS, *MODEL_DICT_FIELDS, "pool_model_controls",
    "pool_allowed_roles", "cost_balance_mode", "public_prior_path",
    "cascade_routing_policy", "audit_capability_policy",
    "cost_tolerance_ratio", "cost_tolerance_abs", "advisory_paid_cost_cap_ratio",
    "deficit_decay_half_life_sec", "deficit_clamp_max",
    "tier_taxonomy_version",
)


_POLICY_FIELD_DEFAULTS = {
    "pool_allowed_roles": {},
    "cost_balance_mode": "weighted_then_cost",
    "public_prior_path": None,
    "cascade_routing_policy": None,
    "audit_capability_policy": None,
    "pool_model_controls": {},
    "cost_tolerance_ratio": 0.05,
    "cost_tolerance_abs": 0.0,
    "advisory_paid_cost_cap_ratio": 0.20,
    "deficit_decay_half_life_sec": 86400.0,
    "deficit_clamp_max": 2.0,
    "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
}


_POOL_CONTROL_FIELDS = frozenset({"denied_models", "allowed_models", "default_auto_call"})


class RoleModelBindingAmbiguousError(ValueError):
    def __init__(self, message="role_model_binding_ambiguous"):
        super().__init__(message)


def _token(value, field_name) -> str:
    if not isinstance(value, str) or not value.strip() or value.strip() == "unknown":
        raise ValueError(f"{field_name}_invalid")
    return value.strip()


def parse_role_binding_target(raw: str) -> tuple[str, str]:
    if raw.startswith("profile:"):
        target = raw[len("profile:"):].strip()
        if not target or target == "unknown" or ":" not in target:
            raise ValueError("role_model_bindings_invalid")
        return "profile", target
    if raw.startswith("model:"):
        target = raw[len("model:"):].strip()
        if not target or target == "unknown":
            raise ValueError("role_model_bindings_invalid")
        return "model", target
    return "auto", raw


def normalize_string_list(value, field_name) -> list[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple, set)):
        raise ValueError(f"{field_name}_invalid")
    result, seen = [], set()
    for item in value:
        text = _token(item, field_name)
        if text not in seen:
            seen.add(text)
            result.append(text)
    return result


def normalize_pool_model_lists(value, field_name) -> dict[str, list[str]]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{field_name}_invalid")
    result = {}
    for pool, models in value.items():
        if not isinstance(models, list):
            raise ValueError(f"{field_name}_invalid")
        key = _token(pool, field_name)
        if key in result:
            raise ValueError(f"{field_name}_invalid")
        result[key] = normalize_string_list(models, field_name)
    return result


def normalize_pool_preferred_models(value) -> dict[str, list[str]]:
    return normalize_pool_model_lists(value, "pool_preferred_models")


def normalize_role_model_bindings(value) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise ValueError("role_model_bindings_invalid")
    result = {}
    for role, model in value.items():
        key = _token(role, "role_model_bindings")
        if key in result:
            raise ValueError("role_model_bindings_invalid")
        tok = _token(model, "role_model_bindings")
        kind, target = parse_role_binding_target(tok)
        result[key] = tok if kind == "auto" else f"{kind}:{target}"
    return result


def normalize_pool_model_controls(value) -> dict[str, dict]:
    """Normalize per-pool ``{denied_models, allowed_models, default_auto_call}``."""
    if not isinstance(value, Mapping):
        raise ValueError("pool_model_controls_invalid")
    result: dict[str, dict] = {}
    for raw_pool, raw_control in value.items():
        pool = _token(raw_pool, "pool_model_controls")
        if (pool in result or not isinstance(raw_control, Mapping)
                or set(raw_control) - _POOL_CONTROL_FIELDS):
            raise ValueError("pool_model_controls_invalid")
        auto = raw_control.get("default_auto_call", True)
        if type(auto) is not bool:
            raise ValueError("pool_model_controls_invalid")
        result[pool] = {
            "denied_models": normalize_string_list(
                raw_control.get("denied_models", []), "pool_model_controls"),
            "allowed_models": normalize_string_list(
                raw_control.get("allowed_models", []), "pool_model_controls"),
            "default_auto_call": auto,
        }
    return result


def _explicit_pool_override_matches(explicit_pool, pool_id: str) -> bool:
    return (isinstance(explicit_pool, str)
            and bool(explicit_pool.strip())
            and explicit_pool.strip() == pool_id)


def _profile_string_targets_pool(raw, pool_id: str, expected_model=None) -> bool:
    """Frozen grammar: only ``profile:<pool>:<model>`` proves pool identity.

    Bare ``<pool>:<model>``, ``model:<m>`` and bare model names never match.
    In role-map mode ``expected_model`` additionally pins the requested model.
    """
    if not isinstance(raw, str):
        return False
    text = raw.strip()
    if not text.startswith("profile:"):
        return False
    target = text[len("profile:"):].strip()
    if ":" not in target:
        return False
    bound_pool, bound_model = (part.strip() for part in target.split(":", 1))
    if bound_pool != pool_id or not bound_model:
        return False
    if expected_model is not None and bound_model != expected_model:
        return False
    return True


def _mapping_binding_targets_pool(data: Mapping, pool_id: str) -> bool:
    for key in ("pool", "backend_pool_id"):
        value = data.get(key)
        if isinstance(value, str) and value.strip() == pool_id:
            return True
    profile = data.get("profile")
    if isinstance(profile, str) and _profile_string_targets_pool(profile, pool_id):
        return True
    return False


def _binding_value_targets_pool(value, pool_id: str, expected_model=None) -> bool:
    if isinstance(value, Mapping):
        return _mapping_binding_targets_pool(value, pool_id)
    if isinstance(value, str):
        return _profile_string_targets_pool(value, pool_id, expected_model)
    return False


def binding_explicitly_targets_pool(binding, pool, model=None,
                                    role_model_bindings=None, *,
                                    explicit_pool=None) -> bool:
    """True only for a frozen explicit pool identity.

    Supports the frozen direct form
    ``binding_explicitly_targets_pool(binding, pool, *, explicit_pool=None)``
    and the legacy role-map form
    ``binding_explicitly_targets_pool(role, pool, model, role_model_bindings)``.
    A matching ``explicit_pool`` (verified CLI ``--pool`` / single-pool lock)
    short-circuits. Otherwise only a ``profile:<pool>:<model>`` string or a
    Mapping carrying a scalar ``pool``/``backend_pool_id`` targets the pool;
    bare ``<pool>:<model>`` and ``model:<m>`` return ``False`` so they cannot
    bypass ``default_auto_call=False``.
    """
    pool_id = pool.strip() if isinstance(pool, str) else ""
    if not pool_id:
        return False
    if _explicit_pool_override_matches(explicit_pool, pool_id):
        return True
    role_map_mode = role_model_bindings is not None or model is not None
    if not role_map_mode:
        return _binding_value_targets_pool(binding, pool_id)
    if not isinstance(binding, str) or not binding.strip():
        return False
    role = binding.strip()
    if not isinstance(role_model_bindings, Mapping) or role not in role_model_bindings:
        return False
    expected_model = model.strip() if isinstance(model, str) else ""
    if not expected_model:
        return False
    return _binding_value_targets_pool(
        role_model_bindings[role], pool_id, expected_model)


def _dedup_models(*groups) -> list[str]:
    result, seen = [], set()
    for group in groups:
        for item in group or ():
            if isinstance(item, str) and item.strip() and item not in seen:
                seen.add(item)
                result.append(item)
    return result


def _intersect_ordered(first: list[str], second: list[str]) -> list[str]:
    allowed = set(second)
    return [item for item in first if item in allowed]
