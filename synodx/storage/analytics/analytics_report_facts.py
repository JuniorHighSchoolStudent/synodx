"""Observed pool/model/credit facts collection for execution-cost reports (Layer 3)."""

from __future__ import annotations

import math
from collections.abc import Mapping
from pathlib import Path

from synodx.runtime.evidence import capability_evidence_tiers as _tiers
from synodx.policy.routing.cost_routing_policy import resolve_config_credit
from synodx.policy.config.layered_config_manager import build_config_alignment_preview
from synodx.storage.ledgers.store_project_capability_matrix import load_project_capability_matrix
from synodx.policy.routing.user_selection_policy import evaluate_model_selection_block
from synodx.storage.analytics.analytics_pricing_catalog import _optional_str

_REPORT_PROFILE_FIELDS = (
    "origin_family", "observed_model_id", "model_source",
    "declared_family", "backend_pool_id", "model_id",
    "probed_capability_tier", "probed_tier",
)

def _is_audit_role(role) -> bool:
    text = str(role or "").strip().upper()
    return text.startswith(("REVIEW", "SUP", "ADVISORY", "AUDIT"))

def _record_credit(record: Mapping) -> float | None:
    value = record.get("credit_multiplier")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)

def _report_finite_credit(value) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
        return float(value)
    return None

def _report_add_credit(facts: dict, pool: str, value) -> None:
    if value is not None:
        facts["credits"].setdefault(pool, set()).add(float(value))

def _report_pool_enabled(pool: str, effective: Mapping) -> bool:
    gates = effective.get("pool_gates")
    if not isinstance(gates, dict) or effective.get("enforce_pool_gates") is False:
        return True
    configured = gates.get(pool)
    if configured is None:
        return effective.get("default_pool_enabled", True) is not False
    if isinstance(configured, bool):
        return configured
    if isinstance(configured, Mapping):
        return configured.get("enabled") is True
    return False

def _report_enabled_pools(effective: Mapping) -> list[str]:
    """List pools declared as enabled by the effective layered config."""
    gates = effective.get("pool_gates")
    weights = effective.get("pool_usage_weights")
    declared: set[str] = set()
    for source in (gates, weights):
        if isinstance(source, Mapping):
            declared.update(str(key) for key in source)
    return sorted(pool for pool in declared if _report_pool_enabled(pool, effective))

def _report_prior_entries(prior) -> Mapping:
    if not isinstance(prior, Mapping):
        return {}
    entries = prior.get("entries")
    if isinstance(entries, Mapping):
        return entries
    return prior

def _report_prior_credit(entry) -> float | None:
    if not isinstance(entry, Mapping):
        return None
    credit = _report_finite_credit(entry.get("credit_multiplier"))
    return credit if credit is not None else (0.0 if entry.get("free_tier") is True else None)

def _report_split_pool_key(key) -> tuple[str | None, str | None]:
    if not isinstance(key, str) or key.count(":") != 1:
        return None, None
    pool, model = (part.strip() for part in key.split(":", 1))
    if not pool or pool == "unknown":
        return None, None
    return pool, model or None

def _report_new_pool_facts() -> dict:
    return {
        "observed": set(), "observed_roles": {}, "members": {}, "credits": {},
        "raw_members": {}, "preview_credits": {},
        "config_wildcards": {}, "prior_wildcards": {}, "excluded": {},
        "audit_tiers": {}, "audit_model_tiers": {},
        "observed_audit": set(), "observed_audit_models": set(),
        "probed_tiers": {}, "profiles": {},
    }

def _report_add_raw_member(facts: dict, pool: str, model: str) -> None:
    if model and model != "unknown":
        facts["raw_members"].setdefault(pool, set()).add(model)
        facts["members"].setdefault(pool, set()).add(model)

def _report_profile_fields(source) -> dict:
    if not isinstance(source, Mapping):
        return {}
    profile: dict = {}
    for field in _REPORT_PROFILE_FIELDS:
        value = _optional_str(source.get(field))
        if value is not None:
            profile[field] = value
    return profile

def _report_merge_profile(facts: dict, pool: str, model: str, source) -> dict:
    profiles = facts.setdefault("profiles", {})
    key = (pool, model)
    merged = dict(profiles.get(key) or {})
    merged.update(_report_profile_fields(source))
    if merged:
        profiles[key] = merged
    return dict(merged)

def _report_record_profile(record: Mapping, facts: dict | None = None) -> dict:
    pool = str(record.get("pool") or "unknown")
    model = str(record.get("model") or "").strip()
    stored = None
    if isinstance(facts, Mapping):
        profiles = facts.get("profiles")
        if isinstance(profiles, Mapping):
            stored = profiles.get((pool, model))
    profile = _report_profile_fields(stored)
    for field, value in _report_profile_fields(record).items():
        if field == "observed_model_id" and profile.get(field):
            continue
        profile[field] = value
    return profile

def _report_model_list(value) -> set[str]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return set()
    return {item.strip() for item in value
            if isinstance(item, str) and item.strip()}

def _report_pool_model_list(effective: Mapping, field: str, pool: str) -> set[str]:
    mapping = effective.get(field)
    if not isinstance(mapping, Mapping):
        return set()
    return _report_model_list(mapping.get(pool))

def _report_pool_include_restricted(effective: Mapping, pool: str) -> bool:
    return bool(_report_pool_model_list(effective, "pool_include_models", pool))

def _report_model_allowed(pool: str, model: str, effective: Mapping, profile: Mapping | None = None) -> bool:
    model = model.strip() if isinstance(model, str) else ""
    if not model or model == "unknown":
        return False
    candidate = _report_profile_fields(profile)
    candidate.setdefault("backend_pool_id", pool)
    candidate.setdefault("model_id", model)
    return evaluate_model_selection_block(pool, model, effective, candidate) is None

def _report_collect_observed_profiles(records: list[dict], facts: dict) -> None:
    for record in records:
        pool = str(record.get("pool") or "unknown")
        model = str(record.get("model") or "").strip()
        _report_merge_profile(facts, pool, model, record)
        _report_add_raw_member(facts, pool, model)

def _report_collect_observed_facts(records: list[dict], effective: Mapping, facts: dict) -> None:
    for record in records:
        pool = str(record.get("pool") or "unknown")
        model = str(record.get("model") or "").strip()
        profile = _report_record_profile(record, facts)
        if model and model != "unknown" and not _report_model_allowed(pool, model, effective, profile):
            continue
        facts["observed"].add(pool)
        role = str(record.get("role") or "").strip()
        facts["observed_roles"].setdefault(pool, set()).add(role)
        if _is_audit_role(role):
            facts["observed_audit"].add(pool)
            if model and model != "unknown":
                facts["observed_audit_models"].add((pool, model))
        _report_add_credit(facts, pool, _record_credit(record))

def _report_normalize_tier(value, ver: int) -> str | None:
    if not isinstance(value, str):
        return None
    tier = value.strip()
    if not tier or tier.lower() == "unknown":
        return None
    return _tiers.normalize_capability_tier(tier, taxonomy_version=ver)

def _report_probed_tier_value(value, container=None, *, container_version=None) -> str | None:
    ver = _tiers.resolve_item_taxonomy_version(container, container_version, default=1)
    return _report_normalize_tier(value, ver)

def _report_preview_probed_tier(model_row: Mapping, container_version=None) -> str | None:
    ver = _tiers.resolve_item_taxonomy_version(model_row, container_version, default=1)
    for field in ("probed_tier", "probed_capability_tier"):
        probed = _report_normalize_tier(model_row.get(field), ver)
        if probed is not None:
            return probed
    if model_row.get("tier_source") == "public_prior":
        return None
    return _report_normalize_tier(model_row.get("effective_tier"), ver)

def _report_collect_matrix_probed_tiers(project_root, facts: dict) -> None:
    try:
        document = load_project_capability_matrix(project_root)
    except Exception:
        return
    models = document.get("models") if isinstance(document, Mapping) else None
    if not isinstance(models, Mapping):
        return
    doc_ver = document.get("tier_taxonomy_version")
    for key, row in models.items():
        if not isinstance(row, Mapping):
            continue
        pool, model = row.get("pool"), row.get("model_id")
        pool = pool.strip() if isinstance(pool, str) and pool.strip() else None
        model = model.strip() if isinstance(model, str) and model.strip() else None
        if pool is None or model is None:
            pool, model = _report_split_pool_key(key)
        if not pool or not model:
            continue
        _report_merge_profile(facts, pool, model, row)
        probed = _report_probed_tier_value(row.get("probed_capability_tier"), row, container_version=doc_ver)
        if probed is not None:
            facts["probed_tiers"][(pool, model)] = probed
        _report_add_raw_member(facts, pool, model)

def _report_collect_preview_facts(project_root, effective: Mapping, facts: dict) -> None:
    if project_root is None:
        return
    _report_collect_matrix_probed_tiers(project_root, facts)
    try:
        preview = build_config_alignment_preview(Path(project_root), effective)
    except Exception:
        return
    pools = preview.get("pools") if isinstance(preview, Mapping) else None
    if not isinstance(pools, Mapping):
        return
    preview_ver = preview.get("tier_taxonomy_version")
    for raw_pool, row in pools.items():
        if not isinstance(raw_pool, str) or not raw_pool.strip() or not isinstance(row, Mapping):
            continue
        pool = raw_pool.strip()
        pool_ver = _tiers.resolve_item_taxonomy_version(row, preview_ver, default=1)
        for model_row in row.get("models") or ():
            if not isinstance(model_row, Mapping):
                continue
            model = str(model_row.get("model_id") or "").strip()
            if not model:
                continue
            _report_merge_profile(facts, pool, model, model_row)
            _report_add_raw_member(facts, pool, model)
            probed = _report_preview_probed_tier(model_row, pool_ver)
            if probed is not None:
                facts["probed_tiers"][(pool, model)] = probed
            credit = _report_finite_credit(model_row.get("effective_credit"))
            if credit is not None:
                facts["preview_credits"][(pool, model)] = credit

def _report_collect_config_facts(effective: Mapping, facts: dict) -> None:
    excluded = effective.get("pool_exclude_models")
    if isinstance(excluded, Mapping):
        for raw_pool, models in excluded.items():
            if isinstance(raw_pool, str) and raw_pool.strip() and isinstance(models, list):
                facts["excluded"][raw_pool.strip()] = _report_model_list(models)
    multipliers = effective.get("model_credit_multipliers")
    if isinstance(multipliers, Mapping):
        for key, value in multipliers.items():
            pool, model = _report_split_pool_key(key)
            credit = _report_finite_credit(value) if pool is not None and model == "*" else None
            if credit is not None:
                facts["config_wildcards"][pool] = credit
    included = effective.get("pool_include_models")
    if isinstance(included, Mapping):
        for raw_pool, models in included.items():
            if not isinstance(raw_pool, str) or not raw_pool.strip():
                continue
            pool = raw_pool.strip()
            for model in _report_model_list(models) - facts["excluded"].get(pool, set()):
                _report_add_raw_member(facts, pool, model)

def _report_collect_prior_facts(prior, facts: dict) -> None:
    entries = _report_prior_entries(prior)
    if not isinstance(entries, Mapping):
        return
    for key, entry in entries.items():
        pool, model = _report_split_pool_key(key)
        if pool is None:
            continue
        if model == "*":
            facts["prior_wildcards"][pool] = _report_prior_credit(entry)
        elif model:
            _report_add_raw_member(facts, pool, model)

def _report_filter_members(facts: dict, effective: Mapping) -> None:
    profiles = facts["profiles"]
    for pool, models in list(facts["members"].items()):
        facts["members"][pool] = {m for m in models if _report_model_allowed(
            pool, m, effective, profiles.get((pool, m)))}

def _report_find_prior_entry(prior, model: str, pool: str):
    entries = _report_prior_entries(prior)
    if not isinstance(entries, Mapping) or not model:
        return None
    keys = ([f"{pool}:{model}", f"{pool}:*"] if pool else []) + [model]
    return next((entries[k] for k in keys if isinstance(entries.get(k), Mapping)), None)

def _report_model_tier(pool: str, model: str, effective: Mapping, prior, probed_tier: str | None = None) -> str | None:
    ver = _tiers.resolve_item_taxonomy_version(effective, default=1)
    overrides = effective.get("model_tier_overrides")
    if isinstance(overrides, Mapping):
        for key in (f"{pool}:{model}", model):
            value = _report_normalize_tier(overrides.get(key), ver)
            if value is not None:
                return value
    probed = _report_normalize_tier(probed_tier, _tiers.CURRENT_TIER_TAXONOMY_VERSION)
    if probed is not None:
        return probed
    entry = _report_find_prior_entry(prior, model, pool)
    if isinstance(entry, Mapping):
        prior_ver = _tiers.resolve_item_taxonomy_version(
            entry, _tiers.resolve_item_taxonomy_version(prior, default=1), default=1)
        value = _report_normalize_tier(entry.get("prior_tier"), prior_ver)
        if value is not None:
            return value
    return None

def _report_official_tier(model: str, effective: Mapping, pool: str, probed_tier: str | None = None) -> str | None:
    """Derive a model's tier from trusted sources only (no public prior)."""
    overrides = effective.get("model_tier_overrides")
    overrides = overrides if isinstance(overrides, Mapping) else None
    ver = _tiers.resolve_item_taxonomy_version(effective, default=1)
    try:
        return _tiers.derive_tier(
            model, model_tier_overrides=overrides, probed_tier=probed_tier, pool=pool,
            prior=None, allow_prior=False, taxonomy_version=ver,
            probed_taxonomy_version=_tiers.CURRENT_TIER_TAXONOMY_VERSION)
    except ValueError:
        return None

def _report_wildcard_pool_active(pool: str, effective: Mapping, facts: dict) -> bool:
    # A pool:* wildcard is an effective rate only for unrestricted pools with
    # no known models; known models must pass the selection filter individually.
    if facts["raw_members"].get(pool) or _report_pool_include_restricted(effective, pool):
        return False
    return not (effective.get("include_models") or effective.get("include_families"))

def _report_resolve_pool_facts(records: list[dict], effective: Mapping, prior, project_root=None) -> dict:
    facts = _report_new_pool_facts()
    _report_collect_observed_profiles(records, facts)
    _report_collect_preview_facts(project_root, effective, facts)
    _report_collect_config_facts(effective, facts)
    _report_collect_prior_facts(prior, facts)
    _report_filter_members(facts, effective)
    _report_collect_observed_facts(records, effective, facts)
    multipliers = effective.get("model_credit_multipliers")
    for pool, models in list(facts["members"].items()):
        for model in sorted(models):
            probed_tier = facts["probed_tiers"].get((pool, model))
            tier = _report_model_tier(pool, model, effective, prior, probed_tier=probed_tier)
            _report_add_credit(facts, pool, facts["preview_credits"].get((pool, model)))
            credit, _source = resolve_config_credit(multipliers, model, tier, pool=pool, prior=prior)
            _report_add_credit(facts, pool, credit)
            official = _report_official_tier(model, effective, pool, probed_tier=probed_tier)
            if official is not None:
                facts["audit_tiers"].setdefault(pool, set()).add(official)
                facts["audit_model_tiers"][(pool, model)] = official
    wildcards = {**facts["prior_wildcards"], **facts["config_wildcards"]}
    for pool, value in wildcards.items():
        if _report_wildcard_pool_active(pool, effective, facts):
            _report_add_credit(facts, pool, value)
    active_members = {pool for pool, models in facts["members"].items() if models}
    wildcard_pools = {p for p in wildcards if _report_wildcard_pool_active(p, effective, facts)}
    facts["pools"] = set(facts["observed"]) | active_members | wildcard_pools
    return facts
