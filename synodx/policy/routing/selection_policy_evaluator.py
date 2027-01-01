"""Selection policy validation, candidate partitioning, and result assembly."""
import hashlib
import json
import math
from collections.abc import Mapping, Sequence, Set

from synodx.runtime.evidence.capability_evidence_tiers import ALL_TIERS, AUDIT_RANK, CURRENT_TIER_TAXONOMY_VERSION, derive_tier
from synodx.policy.routing.cost_quota_policy import DEFAULT_COST_BALANCE_MODE
from synodx.policy.config.model_family_generation import annotate_family_generations
from synodx.policy.config.model_selection_config_helper import annotate_model_preferences, binding_explicitly_targets_pool, normalize_pool_model_controls, normalize_pool_model_lists, normalize_pool_preferred_models, normalize_role_model_bindings, resolve_effective_pool_model_controls
from synodx.policy.routing.pool_gate_policy import POOL_GATE_FIELDS, PoolGatePolicyError, disabled_pools_from_policy, evaluate_pool_gate, normalize_pool_gate_policy
from synodx.policy.routing.selection_audit_and_roles import default_audit_capability_policy, normalize_audit_capability_policy, normalize_pool_allowed_roles, resolve_audit_role_min_rank
from synodx.policy.routing.selection_cascade_policy import default_cascade_routing_policy, normalize_cascade_routing_policy
from synodx.policy.routing.selection_policy_primitives import RANKING_PREFERENCES, SELECTION_POLICY_SCHEMA, SELECTION_RESULT_SCHEMA, SelectionPolicyError, _FILTER_FIELDS, _POLICY_FLOAT_DEFAULTS, _POLICY_FLOAT_RANGES, _normalize_public_prior_path, _parse_policy_taxonomy_version, _strings, _tier_mapping, normalize_cost_balance_mode, resolve_effective_family
from synodx.policy.routing.selection_pool_deficits import normalize_pool_usage_weights

def _check_pool_controls_conflict(norm: Mapping) -> None:
    probe = {**norm, "exclude_models": sorted(norm["exclude_models"])}
    try:
        resolve_effective_pool_model_controls(probe)
    except ValueError as err:
        code = ("pool_model_controls_conflict"
                if str(err) == "pool_model_controls_conflict"
                else "pool_model_controls_invalid")
        raise SelectionPolicyError(code) from None
def validate_selection_policy(policy: Mapping | None) -> dict:
    norm = {key: frozenset() for key in _FILTER_FIELDS}
    norm.update(allowed_model_sources=None, model_tier_overrides={},
                audit_role_min_tiers={}, ranking_preference="capability_first",
                pool_usage_weights={}, enforce_pool_gates=True,
                default_pool_enabled=True, pool_gates={},
                pool_preferred_models={}, role_model_bindings={},
                pool_include_models={}, pool_exclude_models={},
                pool_allowed_roles={}, cost_balance_mode=DEFAULT_COST_BALANCE_MODE,
                public_prior_path=None, pool_model_controls={},
                cascade_routing_policy=default_cascade_routing_policy(),
                audit_capability_policy=default_audit_capability_policy(),
                **_POLICY_FLOAT_DEFAULTS)
    if policy is None:
        return norm
    if not isinstance(policy, Mapping):
        raise SelectionPolicyError("invalid_selection_policy")
    if set(policy) - (set(norm) | {"schema", "tier_taxonomy_version"}):
        raise SelectionPolicyError("unknown_selection_policy_field")
    if "schema" in policy and policy["schema"] != SELECTION_POLICY_SCHEMA:
        raise SelectionPolicyError("invalid_selection_policy")
    tax_ver = _parse_policy_taxonomy_version(
        policy.get("tier_taxonomy_version"), default=1)
    try:
        gates = normalize_pool_gate_policy(policy)
    except PoolGatePolicyError as err:
        raise SelectionPolicyError(err.code, str(err)) from None
    norm.update({key: gates[key] for key in POOL_GATE_FIELDS})
    for key in _FILTER_FIELDS:
        if key in policy:
            norm[key] = _strings(policy[key])
    sources = policy.get("allowed_model_sources")
    norm["allowed_model_sources"] = None if sources is None else _strings(sources)
    norm["model_tier_overrides"] = _tier_mapping(
        policy.get("model_tier_overrides", {}), ALL_TIERS,
        taxonomy_version=tax_ver)
    norm["audit_role_min_tiers"] = _tier_mapping(
        policy.get("audit_role_min_tiers", {}), AUDIT_RANK, audit=True,
        taxonomy_version=tax_ver)
    norm["pool_usage_weights"] = normalize_pool_usage_weights(policy.get("pool_usage_weights"))
    preference = policy.get("ranking_preference", "capability_first")
    if preference not in RANKING_PREFERENCES:
        raise SelectionPolicyError("invalid_selection_policy")
    norm["ranking_preference"] = preference
    norm["pool_preferred_models"], norm["role_model_bindings"], norm["pool_include_models"], norm["pool_exclude_models"] = _model_preferences(policy)
    norm["pool_allowed_roles"] = normalize_pool_allowed_roles(policy.get("pool_allowed_roles"))
    norm["cost_balance_mode"] = normalize_cost_balance_mode(policy.get("cost_balance_mode"))
    norm["public_prior_path"] = _normalize_public_prior_path(policy.get("public_prior_path"))
    norm["cascade_routing_policy"] = normalize_cascade_routing_policy(
        policy.get("cascade_routing_policy"))
    norm["audit_capability_policy"] = normalize_audit_capability_policy(
        policy.get("audit_capability_policy"))
    try:
        norm["pool_model_controls"] = normalize_pool_model_controls(
            policy.get("pool_model_controls", {}))
    except ValueError:
        raise SelectionPolicyError("pool_model_controls_invalid") from None
    _check_pool_controls_conflict(norm)
    for key, (low, high, code) in _POLICY_FLOAT_RANGES.items():
        value = policy.get(key, norm[key])
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SelectionPolicyError(code)
        try:
            number = float(value)
        except OverflowError:
            raise SelectionPolicyError(code) from None
        if not math.isfinite(number) or not low <= number <= high:
            raise SelectionPolicyError(code)
        norm[key] = number
    return norm
def _model_preferences(policy):
    try:
        preferred = normalize_pool_preferred_models(policy.get("pool_preferred_models", {}))
        bindings = normalize_role_model_bindings(policy.get("role_model_bindings", {}))
        included = normalize_pool_model_lists(policy.get("pool_include_models", {}), "pool_include_models")
        excluded = normalize_pool_model_lists(policy.get("pool_exclude_models", {}), "pool_exclude_models")
    except ValueError as err:
        raise SelectionPolicyError(str(err)) from None
    return preferred, bindings, included, excluded


def _digest(norm):
    serializable = {key: sorted(value) if isinstance(value, frozenset) else value
                    for key, value in norm.items()}
    if ("audit_capability_policy" in serializable
            and serializable["audit_capability_policy"] == default_audit_capability_policy()):
        del serializable["audit_capability_policy"]
    if serializable.get("pool_model_controls") == {}:
        del serializable["pool_model_controls"]
    for key, default in _POLICY_FLOAT_DEFAULTS.items():
        if key in serializable and serializable[key] == default:
            del serializable[key]
    payload = json.dumps(serializable, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _explicit_pool_bound_roles(pool, model, norm) -> list[str]:
    bindings = norm["role_model_bindings"]
    return sorted(role for role in bindings
                  if binding_explicitly_targets_pool(role, pool, model, bindings))
def _filtered(value, norm, kind):
    included, excluded = norm[f"include_{kind}"], norm[f"exclude_{kind}"]
    return bool(included and value not in included) or value in excluded
def _reason(profile, model, pool, norm):
    if not evaluate_pool_gate(pool, norm)["allowed"]:
        return "disabled_by_pool_gate"
    sources = norm["allowed_model_sources"]
    if sources is not None and (profile.get("model_source") or "official") not in sources:
        return "excluded_by_model_source"
    if _filtered(pool, norm, "pools"):
        return "excluded_by_pool_filter"
    if pool in norm["pool_usage_weights"] and norm["pool_usage_weights"][pool] == 0.0:
        return "excluded_by_zero_pool_weight"
    fam = resolve_effective_family(profile)
    if _filtered("" if fam == "unknown" else fam, norm, "families"):
        return "excluded_by_family_filter"
    observed = str(profile.get("observed_model_id") or "")
    if any(model.startswith(prefix) or observed.startswith(prefix)
           for prefix in norm["exclude_model_prefixes"]):
        return "excluded_by_model_prefix"
    if _filtered(model, norm, "models"):
        return "excluded_by_model_filter"
    pool_inc = norm["pool_include_models"].get(pool)
    if pool_inc and model not in pool_inc:
        return "excluded_by_pool_model_allowlist"
    pool_exc = norm["pool_exclude_models"].get(pool)
    if pool_exc and model in pool_exc:
        return "excluded_by_pool_model_denylist"
    controls = norm["pool_model_controls"].get(pool, {})
    if model in controls.get("denied_models", ()):
        return "excluded_by_pool_model_denylist"
    allowed = controls.get("allowed_models", ())
    if allowed and model not in allowed:
        return "excluded_by_pool_model_allowlist"
    if (controls.get("default_auto_call") is False
            and not _explicit_pool_bound_roles(pool, model, norm)):
        return "excluded_by_pool_default_auto_call_disabled"
    return None
def _partition(profiles, norm):
    selected, deselected = [], []
    for profile in profiles:
        model = profile.get("model_id") or profile.get("exact_model_id") or ""
        pool = profile.get("backend_pool_id") or profile.get("account_group_id")
        reason = _reason(profile, model, pool, norm)
        if reason:
            deselected.append({
                "profile_id": profile.get("profile_id"),
                "model_id": profile.get("model_id") or profile.get("exact_model_id"),
                "backend_pool_id": pool,
                "model_source": profile.get("model_source", "official"),
                "deselection_reason": reason,
            })
            continue
        candidate = dict(profile)
        override_pool = (profile.get("backend_pool_id") or profile.get("account_group_id")
                         or profile.get("pool") or profile.get("runtime"))
        override_pool = override_pool.strip() if isinstance(override_pool, str) else ""
        raw = profile.get("capability_tier") or profile.get("tier")
        override = derive_tier(
            model, pool=override_pool, model_tier_overrides=norm["model_tier_overrides"],
            probed_tier=raw if raw == "tier_s1" and "@implicit_s1" in norm["model_tier_overrides"] else None,
        )
        if override is not None:
            candidate.update(
                tier=override, capability_tier=override,
                tier_taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION)
        controls = norm["pool_model_controls"].get(pool, {})
        if controls.get("default_auto_call") is False:
            candidate["explicit_pool_bound_roles"] = _explicit_pool_bound_roles(
                pool, model, norm)
            candidate["default_auto_call_disabled"] = True
        selected.append(candidate)
    return selected, deselected
def _with_preferences(selected, norm):
    preferred, bindings = norm["pool_preferred_models"], norm["role_model_bindings"]
    if preferred or bindings:
        return annotate_model_preferences(selected, preferred, bindings)
    annotated = annotate_family_generations(selected, group_by_pool=True)
    # A selection with no version signal has nothing to rank; leaving those profile
    # dicts untouched preserves their original keys and deterministic ordering.
    if any(row["generation_status"] != "unversioned" for row in annotated):
        return annotated
    return selected
def _selection_result(norm, selected, deselected, min_ranks, known,
                      explicit_fields=frozenset(),
                      explicit_cascade_routing_policy=False,
                      raw_audit_capability_policy=None):
    gates = {key: dict(norm[key]) if key == "pool_gates" else norm[key] for key in POOL_GATE_FIELDS}
    preferred = {key: list(value) for key, value in norm["pool_preferred_models"].items()}
    cascade = norm["cascade_routing_policy"]
    cascade_copy = {
        **cascade,
        "free_first_try_traits": list(cascade["free_first_try_traits"]),
        "trait_min_exec_ranks": dict(cascade["trait_min_exec_ranks"]),
    }
    return {
        "schema": SELECTION_RESULT_SCHEMA, "selection_policy_digest": _digest(norm),
        "selected_profiles": selected, "deselected_profiles": deselected,
        "audit_role_min_rank": min_ranks,
        "pool_usage_weights": dict(norm["pool_usage_weights"]), "pool_gate_policy": gates,
        "disabled_pools": sorted(disabled_pools_from_policy(norm, known)),
        "prefer_higher_capability": norm["ranking_preference"] == "capability_first",
        "pool_preferred_models": preferred,
        "pool_include_models": {key: list(value) for key, value in norm["pool_include_models"].items()},
        "pool_exclude_models": {key: list(value) for key, value in norm["pool_exclude_models"].items()},
        "role_model_bindings": dict(norm["role_model_bindings"]),
        "pool_allowed_roles": {key: list(value) for key, value in norm["pool_allowed_roles"].items()},
        "cost_balance_mode": norm["cost_balance_mode"],
        "explicit_cost_balance_mode": "cost_balance_mode" in explicit_fields,
        "explicit_pool_allowed_roles": "pool_allowed_roles" in explicit_fields,
        "cascade_routing_policy": cascade_copy,
        "explicit_cascade_routing_policy": bool(explicit_cascade_routing_policy),
        "audit_capability_policy": dict(norm["audit_capability_policy"]),
        "explicit_audit_capability_policy": bool(
            "audit_capability_policy" in explicit_fields
            and raw_audit_capability_policy is not None),
        "pool_model_controls": {key: dict(value)
                                for key, value in norm["pool_model_controls"].items()},
        **{key: norm[key] for key in _POLICY_FLOAT_DEFAULTS},
    }
def apply_user_selection_policy(
    profiles, policy: Mapping | None, *,
    audit_roles=("REVIEW-SPEC", "REVIEW-QUALITY", "SUP")
) -> dict:
    profiles = list(profiles)
    explicit_fields = frozenset(policy.keys()) if isinstance(policy, Mapping) else frozenset()
    raw_cascade = policy.get("cascade_routing_policy") if isinstance(policy, Mapping) else None
    explicit_cascade = bool("cascade_routing_policy" in explicit_fields and raw_cascade is not None)
    raw_audit_cap = (policy.get("audit_capability_policy")
                     if isinstance(policy, Mapping) else None)
    norm = validate_selection_policy(policy)
    min_ranks = resolve_audit_role_min_rank(audit_roles, norm["audit_role_min_tiers"])
    selected, deselected = _partition(profiles, norm)
    known = [item.get("backend_pool_id") or item.get("account_group_id") for item in profiles]
    return _selection_result(
        norm, _with_preferences(selected, norm), deselected, min_ranks, known,
        explicit_fields, explicit_cascade, raw_audit_cap)
def _str_set(value) -> set[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (Sequence, Set)):
        return set()
    return {item.strip() for item in value if isinstance(item, str) and item.strip()}
def _pool_lists(value, field):
    try:
        return normalize_pool_model_lists(value or {}, field)
    except (ValueError, TypeError):
        if not isinstance(value, Mapping):
            return {}
        result = {}
        for key, models in value.items():
            if isinstance(key, str) and key.strip():
                rows = models if isinstance(models, (list, tuple, set)) else ()
                result.setdefault(key.strip(), [m.strip() for m in rows if isinstance(m, str) and m.strip()])
        return result
def _pool_weight_blocked(pid, config):
    raw = config.get("pool_usage_weights")
    try:
        weights = normalize_pool_usage_weights(raw or None)
    except SelectionPolicyError:
        weights = ({str(key).strip(): value for key, value in raw.items()
                    if isinstance(key, str) and key.strip()} if isinstance(raw, Mapping) else {})
    weight = weights.get(pid, 1.0)
    return isinstance(weight, (int, float)) and not isinstance(weight, bool) and weight <= 0.0
def evaluate_model_selection_block(pool: str | None, model_id: str | None,
                                   config: Mapping | None, profile: Mapping | None = None,
                                   *, explicit_binding: bool = False) -> str | None:
    pid = pool.strip() if isinstance(pool, str) else ""
    mid = model_id.strip() if isinstance(model_id, str) else ""
    if not pid or not mid:
        return "invalid_model_identity"
    cfg = config if isinstance(config, Mapping) else {}
    row = profile if isinstance(profile, Mapping) else {}
    inc_p, exc_p = _str_set(cfg.get("include_pools")), _str_set(cfg.get("exclude_pools"))
    if (inc_p and pid not in inc_p) or pid in exc_p:
        return "excluded_by_pool_filter"
    if _pool_weight_blocked(pid, cfg):
        return "excluded_by_zero_pool_weight"
    sources = _str_set(cfg.get("allowed_model_sources"))
    row_src = str(row.get("model_source") or "official").strip() or "official"
    if sources and row_src not in sources:
        return "excluded_by_model_source"
    fam = "" if (rf := resolve_effective_family(row)) == "unknown" else rf
    inc_f, exc_f = _str_set(cfg.get("include_families")), _str_set(cfg.get("exclude_families"))
    if (inc_f and (not fam or fam not in inc_f)) or (fam and fam in exc_f):
        return "excluded_by_family_filter"
    obs = str(row.get("observed_model_id") or "").strip()
    if any(mid.startswith(p) or obs.startswith(p) for p in _str_set(cfg.get("exclude_model_prefixes"))):
        return "excluded_by_model_prefix"
    inc_m, exc_m = _str_set(cfg.get("include_models")), _str_set(cfg.get("exclude_models"))
    if (inc_m and mid not in inc_m) or mid in exc_m:
        return "excluded_by_model_filter"
    pim = _pool_lists(cfg.get("pool_include_models"), "pool_include_models")
    pem = _pool_lists(cfg.get("pool_exclude_models"), "pool_exclude_models")
    if pim.get(pid) and mid not in pim[pid]:
        return "excluded_by_pool_model_allowlist"
    if mid in pem.get(pid, ()):
        return "excluded_by_pool_model_denylist"
    raw_controls = cfg.get("pool_model_controls")
    try:
        controls = normalize_pool_model_controls(
            {} if raw_controls is None else raw_controls).get(pid, {})
    except ValueError:
        raise SelectionPolicyError("pool_model_controls_invalid") from None
    if mid in controls.get("denied_models", ()):
        return "excluded_by_pool_model_denylist"
    allowed = controls.get("allowed_models", ())
    if allowed and mid not in allowed:
        return "excluded_by_pool_model_allowlist"
    if controls.get("default_auto_call") is False and not explicit_binding:
        return "excluded_by_pool_default_auto_call_disabled"
    return None
