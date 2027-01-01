"""Layer 2 model allow, deny, preference, and role-binding controls."""

from collections.abc import Mapping
from synodx.runtime.evidence.capability_evidence_tiers import (
    CURRENT_TIER_TAXONOMY_VERSION,
    normalize_capability_tier,
    parse_tier_taxonomy_version,
)
from synodx.policy.config.model_family_generation import annotate_family_generations
from synodx.storage.ledgers.store_project_capability_matrix import encode_model_key

from synodx.policy.config.model_selection_config_normalize import (
    MODEL_LIST_FIELDS,
    RoleModelBindingAmbiguousError,
    _POLICY_FIELDS,
    _POLICY_FIELD_DEFAULTS,
    _dedup_models,
    _intersect_ordered,
    _token,
    binding_explicitly_targets_pool,
    normalize_pool_model_controls,
    normalize_pool_model_lists,
    normalize_pool_preferred_models,
    normalize_role_model_bindings,
    normalize_string_list,
    parse_role_binding_target,
    MODEL_DICT_FIELDS,
    MODEL_CONTROL_DEFAULTS,
)

from synodx.policy.config import (
    model_selection_config_normalize as _model_selection_config_normalize,
)
from synodx.runtime.facade_bridge import install_facade_bridge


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


def ambiguous_tier_edit(document: Mapping, patch: Mapping) -> bool:
    """Legacy imports keep v1 semantics. Never silently relabel new v2 assignments."""
    if document.get("tier_taxonomy_version") != 2 or patch.get("tier_taxonomy_version") is not None:
        return False
    overrides = patch.get("model_tier_overrides")
    costs = patch.get("model_credit_multipliers")
    ambiguous_tier = isinstance(overrides, Mapping) and any(
        isinstance(value, str) and value.strip() == "tier_s2" for value in overrides.values()
    )
    ambiguous_price = isinstance(costs, Mapping) and any(
        isinstance(key, str) and key.strip() == "tier_s2" and value is not None
        for key, value in costs.items()
    )
    return ambiguous_tier or ambiguous_price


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


install_facade_bridge(__name__, (_model_selection_config_normalize,))
