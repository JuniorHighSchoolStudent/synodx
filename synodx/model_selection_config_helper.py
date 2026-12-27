"""Layer 2 model allow, deny, preference, and role-binding controls."""

from collections.abc import Mapping

from .capability_evidence_tiers import (
    CURRENT_TIER_TAXONOMY_VERSION, normalize_capability_tier,
    parse_tier_taxonomy_version,
)
from .model_family_generation import annotate_family_generations
from .store_project_capability_matrix import encode_model_key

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


def resolve_effective_pool_model_controls(config: Mapping | None) -> dict[str, dict]:
    """Combine legacy model lists and ``pool_model_controls`` into effective controls."""
    cfg = config if isinstance(config, Mapping) else {}
    try:
        controls = normalize_pool_model_controls(cfg.get("pool_model_controls", {}))
        include = normalize_pool_model_lists(
            cfg.get("pool_include_models", {}), "pool_include_models")
        exclude = normalize_pool_model_lists(
            cfg.get("pool_exclude_models", {}), "pool_exclude_models")
        global_exclude = normalize_string_list(
            cfg.get("exclude_models", []), "exclude_models")
    except ValueError:
        raise ValueError("pool_model_controls_invalid") from None
    result: dict[str, dict] = {}
    for pool in sorted(set(controls) | set(include) | set(exclude)):
        ctrl = controls.get(pool, {})
        denied = _dedup_models(
            global_exclude, exclude.get(pool, []), ctrl.get("denied_models", []))
        ctrl_allowed = ctrl.get("allowed_models", [])
        legacy_allowed = include.get(pool, [])
        if ctrl_allowed and legacy_allowed:
            allowed = _intersect_ordered(ctrl_allowed, legacy_allowed)
            if not allowed:
                raise ValueError("pool_model_controls_conflict")
        else:
            allowed = list(ctrl_allowed or legacy_allowed)
        if pool in controls and set(denied) & set(allowed):
            raise ValueError("pool_model_controls_conflict")
        result[pool] = {
            "denied_models": denied,
            "allowed_models": allowed,
            "default_auto_call": ctrl.get("default_auto_call", True),
            "explicit_control": pool in controls,
        }
    return result


def pool_control_forbids_model(config: Mapping | None, pool: str, model: str) -> bool:
    """True when effective denies, global deny, or an allowlist excludes a model."""
    cfg = config if isinstance(config, Mapping) else {}
    row = resolve_effective_pool_model_controls(cfg).get(pool)
    if row is None:
        global_exclude = normalize_string_list(cfg.get("exclude_models") or [], "exclude_models")
        return model in global_exclude
    if model in row.get("denied_models", []):
        return True
    allowed = row.get("allowed_models", [])
    return bool(allowed) and model not in allowed


def _tier_overrides(
    value, all_tiers, *, taxonomy_version: int = CURRENT_TIER_TAXONOMY_VERSION
) -> dict[str, str]:
    ver = parse_tier_taxonomy_version(
        taxonomy_version, default=CURRENT_TIER_TAXONOMY_VERSION)
    if not isinstance(value, Mapping):
        raise ValueError("model_tier_overrides_invalid")
    result = {}
    for model, tier in value.items():
        key = _token(model, "model_tier_overrides")
        if key in result or not isinstance(tier, str):
            raise ValueError("model_tier_overrides_invalid")
        norm_tier = normalize_capability_tier(tier, taxonomy_version=ver)
        if norm_tier is None or norm_tier not in all_tiers:
            raise ValueError("model_tier_overrides_invalid")
        result[key] = norm_tier
    return result


def validate_model_control_config(
    config: dict, all_tiers: frozenset[str], *,
    taxonomy_version: int = CURRENT_TIER_TAXONOMY_VERSION,
) -> dict:
    if not isinstance(config, dict):
        raise ValueError("model_control_config_invalid")
    normalized = {field: normalize_string_list(config.get(field, []), field)
                  for field in MODEL_LIST_FIELDS}
    normalized["model_tier_overrides"] = _tier_overrides(
        config.get("model_tier_overrides", {}), all_tiers,
        taxonomy_version=taxonomy_version)
    for field in ("pool_include_models", "pool_exclude_models"):
        normalized[field] = normalize_pool_model_lists(config.get(field, {}), field)
    normalized["pool_preferred_models"] = normalize_pool_preferred_models(
        config.get("pool_preferred_models", {}))
    normalized["role_model_bindings"] = normalize_role_model_bindings(
        config.get("role_model_bindings", {}))
    normalized["pool_model_controls"] = normalize_pool_model_controls(
        config.get("pool_model_controls", {}))
    return normalized


def build_selection_policy_from_effective_config(effective: dict) -> dict:
    result = {}
    for field in _POLICY_FIELDS:
        if field in effective:
            result[field] = effective[field]
        elif field in _POLICY_FIELD_DEFAULTS:
            default = _POLICY_FIELD_DEFAULTS[field]
            result[field] = dict(default) if isinstance(default, dict) else default
        else:
            raise KeyError(field)
    return result


def _model_id(candidate: dict) -> str:
    return candidate.get("model_id") or candidate.get("exact_model_id") or ""


def _pool_id(candidate: dict) -> str:
    return candidate.get("backend_pool_id") or candidate.get("account_group_id") or ""


def _profile_key(row: Mapping) -> str:
    return str(row.get("profile_id") or "").strip() or encode_model_key(_pool_id(row), _model_id(row))


def _role_binding_matches(kind, target, model, prof):
    if kind == "profile":
        return prof == target
    if kind == "model":
        return model == target
    if ":" in target:
        return prof == target
    return model == target or prof == target


def _preference_key(row: dict):
    rank = row.get("preferred_rank")
    return (rank is None, 0 if rank is None else rank,
            -int(row.get("generation_rank", 1)))


def _order_within_pool_tier(rows: list[dict]) -> list[dict]:
    grouped: dict[tuple, list[int]] = {}
    for index, row in enumerate(rows):
        tier = row.get("tier") or row.get("capability_tier") or ""
        grouped.setdefault((_pool_id(row), tier), []).append(index)
    ordered = list(rows)
    for indexes in grouped.values():
        bucket = sorted((rows[index] for index in indexes), key=_preference_key)
        for slot, row in zip(indexes, bucket):
            ordered[slot] = row
    return ordered


def row_matches_any_role_binding(row: Mapping,
                                 role_model_bindings: Mapping[str, str] | None) -> bool:
    model = _model_id(row)
    prof = _profile_key(row)
    for raw in (role_model_bindings or {}).values():
        tok = str(raw).strip()
        kind, target = parse_role_binding_target(tok)
        if prof == tok or _role_binding_matches(kind, target, model, prof):
            return True
    return False


def annotate_model_preferences(selected_candidates, pool_preferred_models, role_model_bindings):
    """Rank preferred models ahead only inside the same pool and tier."""
    preferred = pool_preferred_models or {}
    bindings = [(role, *parse_role_binding_target(str(raw).strip()))
                for role, raw in (role_model_bindings or {}).items()]
    legacy_model_pool = any(_pool_id(row) == "model" for row in selected_candidates)
    annotated = []
    for candidate in selected_candidates:
        row = dict(candidate)
        listing = preferred.get(_pool_id(row))
        model = _model_id(row)
        prof = str(row.get("profile_id") or "").strip()
        listed = isinstance(listing, list) and model in listing
        row["preferred_rank"] = listing.index(model) if listed else None
        row["bound_roles"] = sorted(
            role for role, kind, target in bindings
            if not (legacy_model_pool and kind == "model")
            and _role_binding_matches(kind, target, model, prof))
        annotated.append(row)
    annotated = annotate_family_generations(annotated, group_by_pool=True)
    return _order_within_pool_tier(annotated)


def _authorized_pool_candidate(row: Mapping, seat: str,
                               role_model_bindings: Mapping[str, str]) -> bool:
    """A ``default_auto_call: false`` row is visible only to its explicitly bound roles."""
    if row.get("default_auto_call_disabled") is not True:
        return True
    bound_roles = row.get("explicit_pool_bound_roles") or ()
    if (isinstance(bound_roles, (list, tuple, set, frozenset))
            and seat in bound_roles):
        return True
    return binding_explicitly_targets_pool(
        seat, _pool_id(row), _model_id(row), role_model_bindings)


def filter_role_bound_options(
        seat: str, options: list[dict], role_model_bindings: Mapping[str, str] | None,
        *, all_candidates: list[dict] | tuple[dict, ...] = ()) -> list[dict]:
    """Keep only the explicitly bound model; otherwise leave the seat's options."""
    bindings = role_model_bindings or {}
    options = [row for row in options if _authorized_pool_candidate(row, seat, bindings)]
    universe = ([row for row in all_candidates
                 if _authorized_pool_candidate(row, seat, bindings)]
                if all_candidates else list(options))
    if seat not in bindings:
        return options
    raw_tok = str(bindings[seat]).strip()
    kind, target = parse_role_binding_target(raw_tok)
    if kind == "model":
        if any(_pool_id(row) == "model" or _profile_key(row) == raw_tok for row in universe):
            raise RoleModelBindingAmbiguousError("role_model_binding_ambiguous")
        return [row for row in options if _model_id(row) == target]
    if kind == "profile":
        legacy = any(_pool_id(row) == "profile" and _profile_key(row) == raw_tok
                     for row in universe)
        if legacy and any(_profile_key(row) == target for row in universe):
            raise RoleModelBindingAmbiguousError("role_model_binding_ambiguous")
        return [row for row in options if _profile_key(row) == target]
    u_prof = [row for row in universe if _profile_key(row) == target]
    u_mod = [row for row in universe if _model_id(row) == target]
    by_prof = [row for row in options if _profile_key(row) == target]
    by_model = [row for row in options if _model_id(row) == target]
    if ((u_prof and any(row not in u_prof for row in u_mod))
            or (by_prof and any(row not in by_prof for row in by_model))):
        raise RoleModelBindingAmbiguousError("role_model_binding_ambiguous")
    if ":" in target and not by_prof and (by_model or u_mod):
        raise RoleModelBindingAmbiguousError("role_model_binding_ambiguous")
    return by_prof if ":" in target else by_model or by_prof


def preferred_model_bonus(assignment: dict[str, dict]) -> tuple[int, int]:
    """More preferred profiles, then earlier pool preference indexes, rank higher."""
    ranks = [row.get("preferred_rank") for row in assignment.values()
             if row.get("preferred_rank") is not None]
    return (len(ranks), -sum(ranks))
