"""Layer 2 纯计算：分层配置分池对齐预览，IO 通过回调注入。"""

from __future__ import annotations

import math
from collections.abc import Mapping

from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION, derive_tier, normalize_capability_tier, resolve_item_taxonomy_version
from synodx.policy.routing.cost_routing_policy import CostRoutingPolicyError, normalize_model_credit_multipliers, resolve_config_credit
from synodx.policy.routing.pool_gate_policy import evaluate_pool_gate
from synodx.policy.routing.user_selection_policy import SelectionPolicyError, evaluate_pool_role_allowed, normalize_cost_balance_mode, normalize_pool_allowed_roles
from synodx.policy.config.config_patch_validators import LayeredConfigError, _parse_layer_taxonomy_version

EFFECTIVE_CONFIG_VIEW_SCHEMA = "effective-layered-config/1"
_ALIGNMENT_PROBE_FIELDS = (
    "capability_tier", "probed_capability_tier", "probed_tier_rules",
    "origin_family", "declared_family", "observed_model_id",
    "model_source", "family", "tier_taxonomy_version",
)
_ALIGNMENT_IDENTITY_FIELDS = (
    "observed_model_id", "origin_family", "declared_family", "model_source",
)


def _alignment_config(effective) -> Mapping:
    if (isinstance(effective, Mapping)
            and effective.get("schema") == EFFECTIVE_CONFIG_VIEW_SCHEMA):
        nested = effective.get("effective")
        if isinstance(nested, Mapping):
            return nested
    return effective if isinstance(effective, Mapping) else {}


def _alignment_allowed_roles(config: Mapping) -> dict:
    try:
        return normalize_pool_allowed_roles(config.get("pool_allowed_roles"))
    except SelectionPolicyError as err:
        raise LayeredConfigError(err.code) from None


def _alignment_balance_mode(config: Mapping) -> str:
    try:
        return normalize_cost_balance_mode(config.get("cost_balance_mode"))
    except SelectionPolicyError as err:
        raise LayeredConfigError(err.code) from None


def _alignment_multipliers(config: Mapping) -> dict:
    ver = _parse_layer_taxonomy_version(
        config.get("tier_taxonomy_version"), default=1)
    try:
        return normalize_model_credit_multipliers(
            config.get("model_credit_multipliers") or {},
            taxonomy_version=ver)
    except CostRoutingPolicyError as err:
        raise LayeredConfigError(err.code) from None


def _alignment_add_model(bucket: dict, pool: str, row: dict) -> None:
    listing = bucket.setdefault(pool, [])
    for existing in listing:
        if existing["model_id"] != row["model_id"]:
            continue
        for key, value in row.items():
            if key == "model_id" or value is None or value == "":
                continue
            if existing.get(key) in (None, ""):
                existing[key] = value
        return
    listing.append(dict(row))


def _alignment_normalize_tier(value) -> str | None:
    if not isinstance(value, str):
        return None
    tier = value.strip()
    if not tier or tier.lower() == "unknown":
        return None
    return tier


def _alignment_parse_model_item(item, default_pool=None):
    if isinstance(item, str):
        model_id = item.strip()
        if not model_id:
            return None
        pool, probed, extra = default_pool, None, {}
    elif isinstance(item, Mapping):
        raw_model = item.get("model_id") or item.get("exact_model_id") or item.get("id")
        if not isinstance(raw_model, str) or not raw_model.strip():
            return None
        model_id = raw_model.strip()
        raw_pool = (item.get("pool") or item.get("backend_pool_id")
                    or item.get("account_group_id") or item.get("runtime")
                    or item.get("runtime_id"))
        pool = (raw_pool.strip() if isinstance(raw_pool, str) and raw_pool.strip()
                else default_pool)
        probed = None
        if "probed_capability_tier" in item or "probed_tier" in item:
            for field in ("probed_capability_tier", "probed_tier"):
                probed = _alignment_normalize_tier(item.get(field))
                if probed is not None:
                    break
        elif item.get("tier_source") != "public_prior":
            for field in ("capability_tier", "tier"):
                probed = _alignment_normalize_tier(item.get(field))
                if probed is not None:
                    break
        extra = {name: item[name] for name in _ALIGNMENT_PROBE_FIELDS
                 if name in item and item[name] not in (None, "")}
    else:
        return None
    pool_name = pool.strip() if isinstance(pool, str) and pool.strip() else ""
    row = {"model_id": model_id, "probed_tier": probed}
    row.update(extra)
    return pool_name, row


def _alignment_pool_names(config: Mapping, extra=()) -> set[str]:
    names = set(extra)
    for field in ("pool_gates", "pool_usage_weights", "pool_concurrency_limits",
                  "pool_allowed_roles", "pool_include_models", "pool_exclude_models",
                  "pool_preferred_models"):
        mapping = config.get(field)
        if isinstance(mapping, Mapping):
            names.update(item.strip() for item in mapping
                         if isinstance(item, str) and item.strip()
                         and item.strip() != "unknown")
    for field in ("model_credit_multipliers", "model_tier_overrides"):
        mapping = config.get(field)
        if isinstance(mapping, Mapping):
            for key in mapping:
                if isinstance(key, str) and key.count(":") == 1:
                    pool = key.split(":", 1)[0].strip()
                    if pool and pool != "unknown":
                        names.add(pool)
    return names


def _alignment_config_models(config: Mapping) -> dict:
    bucket: dict = {}
    for field in ("pool_include_models", "pool_exclude_models", "pool_preferred_models"):
        mapping = config.get(field)
        if not isinstance(mapping, Mapping):
            continue
        for pool, models in mapping.items():
            if (not isinstance(pool, str) or not pool.strip()
                    or not isinstance(models, list)):
                continue
            for model in models:
                if isinstance(model, str) and model.strip():
                    _alignment_add_model(
                        bucket, pool.strip(),
                        {"model_id": model.strip(), "probed_tier": None})
    for field in ("model_credit_multipliers", "model_tier_overrides"):
        mapping = config.get(field)
        if not isinstance(mapping, Mapping):
            continue
        for key in mapping:
            if isinstance(key, str) and key.count(":") == 1:
                pool, model = (part.strip() for part in key.split(":", 1))
                if pool and pool != "unknown" and model and model != "*":
                    _alignment_add_model(
                        bucket, pool, {"model_id": model, "probed_tier": None})
    return bucket


def _alignment_models_by_pool(models, config: Mapping, root, *,
                              discovered_rows_loader=None) -> dict:
    bucket = _alignment_config_models(config)
    if models is None:
        source_items = (discovered_rows_loader(root)
                        if discovered_rows_loader is not None else [])
    elif isinstance(models, str):
        source_items = [models]
    else:
        source_items = models
    if isinstance(source_items, Mapping):
        for pool, entries in source_items.items():
            pool_name = pool.strip() if isinstance(pool, str) else ""
            if not pool_name:
                continue
            items = (entries if isinstance(entries, (list, tuple, set, frozenset))
                     else [entries])
            for item in items:
                parsed = _alignment_parse_model_item(item, default_pool=pool_name)
                if parsed:
                    _alignment_add_model(bucket, parsed[0] or pool_name, parsed[1])
    elif isinstance(source_items, (list, tuple, set, frozenset)):
        for item in source_items:
            parsed = _alignment_parse_model_item(item)
            if parsed is None:
                continue
            pool, row = parsed
            if not pool:
                continue
            _alignment_add_model(bucket, pool, row)
    return bucket


def _alignment_model_list(config: Mapping, field: str, pool: str) -> list[str]:
    mapping = config.get(field)
    if not isinstance(mapping, Mapping):
        return []
    rows = mapping.get(pool)
    if not isinstance(rows, list):
        return []
    return [item.strip() for item in rows if isinstance(item, str) and item.strip()]


def _alignment_model_entries(pool: str, rows: list, overrides: Mapping,
                             multipliers: Mapping, prior, *,
                             config_ver: int = CURRENT_TIER_TAXONOMY_VERSION) -> list[dict]:
    entries = []
    for row in rows:
        model_id = row["model_id"]
        row_ver = resolve_item_taxonomy_version(row, default=1)
        raw_probed = _alignment_normalize_tier(row.get("probed_tier"))
        probed_tier = (
            normalize_capability_tier(raw_probed, taxonomy_version=row_ver)
            if raw_probed is not None else None
        )
        try:
            tier = derive_tier(
                model_id, model_tier_overrides=overrides,
                probed_tier=probed_tier, pool=pool,
                prior=prior, allow_prior=True,
                taxonomy_version=config_ver,
                probed_taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION)
        except ValueError:
            raise LayeredConfigError("model_tier_overrides_invalid") from None
        if (isinstance(overrides, Mapping)
                and (f"{pool}:{model_id}" in overrides or model_id in overrides)):
            tier_source = "override"
        elif probed_tier is not None:
            tier_source = "probed"
        elif tier is not None:
            official = derive_tier(
                model_id, model_tier_overrides=overrides,
                probed_tier=None, pool=pool, prior=None, allow_prior=False,
                taxonomy_version=config_ver)
            tier_source = "official" if official is not None else "public_prior"
        else:
            tier_source = None
        credit, source = resolve_config_credit(
            multipliers, model_id, tier, pool=pool, prior=prior)
        entry = {
            "model_id": model_id,
            "tier": tier,
            "probed_tier": probed_tier,
            "tier_source": tier_source,
            "effective_credit": credit,
            "cost_source": source,
            "cost_source_label": source if source is not None else "unknown",
        }
        for key in _ALIGNMENT_IDENTITY_FIELDS:
            value = row.get(key)
            if value not in (None, ""):
                entry[key] = value
        entries.append(entry)
    return entries


def _alignment_pool_row(pool: str, config: Mapping, allowed_roles_map: Mapping,
                        all_roles: list[str], models_by_pool: Mapping,
                        multipliers: Mapping, overrides: Mapping, prior) -> dict:
    gate = evaluate_pool_gate(pool, config)
    weights = config.get("pool_usage_weights")
    weights = weights if isinstance(weights, Mapping) else {}
    weight = weights.get(pool, 1.0)
    if (isinstance(weight, bool) or not isinstance(weight, (int, float))
            or not math.isfinite(weight) or weight < 0):
        weight = 1.0
    allowed = list(allowed_roles_map.get(pool, []))
    role_policy = {"pool_allowed_roles": allowed_roles_map}
    eligibility = {
        role: evaluate_pool_role_allowed(pool, role, role_policy)
        for role in all_roles
    }
    config_ver = _parse_layer_taxonomy_version(
        config.get("tier_taxonomy_version"), default=1)
    return {
        "pool": pool,
        "enabled": bool(gate["allowed"]),
        "usage_weight": float(weight),
        "allowed_roles": allowed,
        "role_eligibility": eligibility,
        "include_models": _alignment_model_list(config, "pool_include_models", pool),
        "exclude_models": _alignment_model_list(config, "pool_exclude_models", pool),
        "models": _alignment_model_entries(
            pool, models_by_pool.get(pool, []), overrides, multipliers, prior,
            config_ver=config_ver),
    }


def _alignment_public_prior_meta(prior) -> dict:
    if not isinstance(prior, Mapping):
        return {
            "loaded": False,
            "prior_version": None,
            "prior_sha256": None,
            "published_at": None,
            "source_url": None,
        }
    return {
        "loaded": True,
        "prior_version": prior.get("prior_version"),
        "prior_sha256": prior.get("prior_sha256"),
        "published_at": prior.get("published_at"),
        "source_url": prior.get("source_url"),
    }


def _alignment_roles(audit_roles) -> tuple[list[str], list[str]]:
    audit: list[str] = []
    for role in audit_roles or ():
        if isinstance(role, str) and role.strip() and role.strip() not in audit:
            audit.append(role.strip())
    exec_roles = ["EXEC-E1", "EXEC-E2", "EXEC-E3"]
    all_roles = list(exec_roles)
    for role in audit:
        if role not in all_roles:
            all_roles.append(role)
    return audit, all_roles


def build_config_alignment_preview_from_inputs(
    project_root, effective, *,
    audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
    models=None, discovered_rows_loader=None, public_prior_loader=None,
) -> dict:
    """Per-pool alignment preview with injected IO callbacks (pure L2)."""
    config = _alignment_config(effective)
    audit, all_roles = _alignment_roles(audit_roles)
    allowed_roles_map = _alignment_allowed_roles(config)
    balance_mode = _alignment_balance_mode(config)
    multipliers = _alignment_multipliers(config)
    prior = public_prior_loader(project_root, config)
    models_by_pool = _alignment_models_by_pool(
        models, config, project_root,
        discovered_rows_loader=discovered_rows_loader)
    overrides = config.get("model_tier_overrides")
    overrides = overrides if isinstance(overrides, Mapping) else {}
    pool_names = sorted(_alignment_pool_names(config, set(models_by_pool)))
    pools = {
        pool: _alignment_pool_row(
            pool, config, allowed_roles_map, all_roles, models_by_pool,
            multipliers, overrides, prior)
        for pool in pool_names
    }
    return {
        "schema": "config-alignment-preview/1",
        "cost_balance_mode": balance_mode,
        "public_prior": _alignment_public_prior_meta(prior),
        "audit_roles": audit,
        "roles": all_roles,
        "pools": pools,
    }
