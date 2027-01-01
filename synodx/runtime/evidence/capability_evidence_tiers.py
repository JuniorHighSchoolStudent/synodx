"""Layer 1 pure-stdlib tier taxonomy SSOT and seat-tier derivation.

Zero top-level and zero runtime imports from Layer 2-6 modules.
"""

import re
from collections.abc import Mapping

CURRENT_TIER_TAXONOMY_VERSION = 2
CANONICAL_AUDIT_TIERS = ("tier_s1", "tier_s2", "tier_s3")
CANONICAL_EXEC_TIERS = ("tier_e1", "tier_e2", "tier_e3")
CANONICAL_ALL_TIERS = CANONICAL_AUDIT_TIERS + CANONICAL_EXEC_TIERS
V1_TO_V2_TIER_MAP = {"tier_s": "tier_s2", "tier_s2": "tier_s3"}
V2_TIER_ALIASES = {"tier_s": "tier_s2"}
EXEC_RANK = {
    tier: len(CANONICAL_EXEC_TIERS) - index
    for index, tier in enumerate(CANONICAL_EXEC_TIERS)
}
AUDIT_RANK = {
    tier: len(CANONICAL_AUDIT_TIERS) - index
    for index, tier in enumerate(CANONICAL_AUDIT_TIERS)
}
ALL_TIERS = frozenset(CANONICAL_ALL_TIERS)
ACCEPTED_V2_INPUT_TIERS = frozenset({*CANONICAL_ALL_TIERS, *V2_TIER_ALIASES})
ALLOWED_DEGRADED_AUDIT_TIERS = frozenset({"tier_s2", "tier_e1"})

_PRIOR_CONTAINER_META_KEYS = (
    "schema", "prior_version", "prior_sha256", "resolved_path",
    "tier_taxonomy_version",
)


def parse_tier_taxonomy_version(raw, *, default: int = 1) -> int:
    """Parse explicit tier taxonomy version (1 or 2); fail closed otherwise."""
    if raw is None:
        return default
    if type(raw) is int and raw in (1, 2):
        return raw
    raise ValueError("tier_taxonomy_version_invalid")


def normalize_capability_tier(
    value, *, taxonomy_version: int = CURRENT_TIER_TAXONOMY_VERSION
) -> str | None:
    """Normalize a capability tier under taxonomy v1 or v2; leave non-tiers intact."""
    ver = parse_tier_taxonomy_version(
        taxonomy_version, default=CURRENT_TIER_TAXONOMY_VERSION)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if ver == 1:
        return V1_TO_V2_TIER_MAP.get(text, text)
    return V2_TIER_ALIASES.get(text, text)


def resolve_item_taxonomy_version(
    item, container_version=None, *, default: int = 1
) -> int:
    """Precedence: item['tier_taxonomy_version'] > container_version > default."""
    if (isinstance(item, Mapping)
            and "tier_taxonomy_version" in item
            and item["tier_taxonomy_version"] is not None):
        return parse_tier_taxonomy_version(
            item["tier_taxonomy_version"], default=default)
    if container_version is not None:
        return parse_tier_taxonomy_version(container_version, default=default)
    return parse_tier_taxonomy_version(default, default=1)


def _validated_override(
    value, *, taxonomy_version: int = CURRENT_TIER_TAXONOMY_VERSION
) -> str | None:
    if isinstance(value, str) and value.strip():
        tier = normalize_capability_tier(
            value, taxonomy_version=taxonomy_version)
        if tier not in ALL_TIERS:
            raise ValueError("model_tier_overrides_invalid")
        return tier
    return None


def _prior_entries(prior: Mapping | None) -> Mapping | None:
    if not isinstance(prior, Mapping):
        return None
    if isinstance(prior.get("entries"), Mapping) and (
            any(key in prior for key in _PRIOR_CONTAINER_META_KEYS)
            or len(prior) == 1):
        return prior["entries"]
    return prior


def _lookup_prior_entry(
    prior: Mapping | None, model_id: str, *, pool: str | None = None
) -> Mapping | None:
    """Pure-stdlib prior lookup matching pool:model -> pool:* -> model."""
    entries = _prior_entries(prior)
    if not isinstance(entries, Mapping):
        return None
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    model = model_id.strip()
    pool_name = pool.strip() if isinstance(pool, str) else ""
    candidates = [f"{pool_name}:{model}", f"{pool_name}:*"] if pool_name else []
    candidates.append(model)
    for key in candidates:
        entry = entries.get(key)
        if isinstance(entry, Mapping):
            return entry
    return None


def _implicit_tier(tier, overrides, version):
    """Only exact overrides can opt into S1 when an implicit ceiling is set."""
    if tier != "tier_s1" or "@implicit_s1" not in overrides:
        return tier
    cap = _validated_override(overrides["@implicit_s1"], taxonomy_version=version)
    if cap not in AUDIT_RANK:
        raise ValueError("model_tier_overrides_invalid")
    return cap


def derive_tier(
    model_id: str, *, model_tier_overrides: Mapping[str, str] | None = None,
    probed_tier: str | None = None, pool: str | None = None,
    prior: Mapping | None = None, allow_prior: bool = True,
    prior_resolver=None,
    taxonomy_version: int = CURRENT_TIER_TAXONOMY_VERSION,
    probed_taxonomy_version: int | None = None,
) -> str | None:
    """Candidate tier: pool/model override, probe result, then optional prior.

    Returns ``None`` (unknown) when no trusted source declares a tier. Audit
    qualification callers pass ``allow_prior=False`` to ignore public priors.
    """
    ver = parse_tier_taxonomy_version(
        taxonomy_version, default=CURRENT_TIER_TAXONOMY_VERSION)
    probed_ver = (
        parse_tier_taxonomy_version(probed_taxonomy_version, default=ver)
        if probed_taxonomy_version is not None else ver
    )
    overrides = model_tier_overrides or {}
    pool_name = pool.strip() if isinstance(pool, str) and pool.strip() else ""
    if pool_name and isinstance(model_id, str):
        override = _validated_override(
            overrides.get(f"{pool_name}:{model_id}"), taxonomy_version=ver)
        if override is not None:
            return override
    override = _validated_override(overrides.get(model_id), taxonomy_version=ver)
    if override is not None:
        return override
    if (isinstance(probed_tier, str) and probed_tier.strip()
            and probed_tier.strip().lower() != "unknown"):
        tier = normalize_capability_tier(probed_tier, taxonomy_version=probed_ver)
        return _implicit_tier(tier, overrides, ver)
    if allow_prior and prior is not None:
        container_ver = (
            prior.get("tier_taxonomy_version")
            if isinstance(prior, Mapping) else None
        )
        if callable(prior_resolver):
            entry = prior_resolver(prior, model_id, pool=pool_name or None)
        else:
            entry = _lookup_prior_entry(prior, model_id, pool=pool_name or None)
        prior_ver = resolve_item_taxonomy_version(
            entry, container_ver, default=1)
        if isinstance(entry, Mapping):
            prior_tier = normalize_capability_tier(
                entry.get("prior_tier"), taxonomy_version=prior_ver)
            if prior_tier in ALL_TIERS:
                return _implicit_tier(prior_tier, overrides, ver)
    return None


def pool_gate_allows(pool: str, *, pool_gates: Mapping | None = None,
                     default_pool_enabled: bool = True,
                     enforce_pool_gates: bool = True) -> bool:
    """Pure stdlib pool-gate check usable from Layer 1 callers."""
    if enforce_pool_gates is not True:
        return True
    gates = pool_gates if isinstance(pool_gates, Mapping) else {}
    if pool in gates:
        gate = gates.get(pool)
        enabled = (gate.get("enabled", True)
                   if isinstance(gate, Mapping) else bool(gate))
    else:
        enabled = bool(default_pool_enabled)
    return bool(enabled)


def _normalize_model_stem(model_id: str) -> str:
    if not isinstance(model_id, str):
        return ""
    stem = model_id.rsplit("/", 1)[-1].strip().lower()
    return re.sub(r"[-_\s]+", "-", stem)


def _override_model_part(key) -> str:
    if not isinstance(key, str):
        return ""
    text = key.strip()
    if ":" in text:
        head, tail = text.split(":", 1)
        if head and tail:
            return tail.strip()
    return text


def _model_name_set(value) -> set[str]:
    if isinstance(value, str):
        return {value.strip()} if value.strip() else set()
    if isinstance(value, (list, tuple, set, frozenset)):
        return {item.strip() for item in value
                if isinstance(item, str) and item.strip()}
    return set()


def _downgraded_stem_map(overrides: Mapping) -> dict[str, list[str]]:
    stems: dict[str, set[str]] = {}
    for key, raw_tier in overrides.items():
        tier = _validated_override(raw_tier)
        if tier is None or tier == "tier_s1":
            continue
        stem = _normalize_model_stem(_override_model_part(key))
        if stem:
            stems.setdefault(stem, set()).add(key)
    return {stem: sorted(keys) for stem, keys in stems.items()}


def _inventory_model_identity(row):
    if not isinstance(row, Mapping):
        return "", "", None, None
    pool = row.get("pool") or row.get("backend_pool_id") or row.get("runtime")
    model_id = row.get("model_id") or row.get("exact_model_id")
    pool = pool.strip() if isinstance(pool, str) else ""
    model_id = model_id.strip() if isinstance(model_id, str) else ""
    if not pool or not model_id:
        return "", "", None, None
    family = row.get("origin_family") or row.get("family")
    family = family.strip() if isinstance(family, str) and family.strip() else None
    probed = None
    for key in ("capability_tier", "probed_capability_tier", "probed_tier"):
        value = row.get(key)
        if (isinstance(value, str) and value.strip()
                and value.strip().lower() != "unknown"):
            probed = value.strip()
            break
    return pool, model_id, family, probed


def inspect_tier_s1_inventory(models, *, model_tier_overrides=None,
                              exclude_models=(), pool_exclude_models=None,
                              pool_gates=None, default_pool_enabled=True,
                              enforce_pool_gates=True) -> dict:
    """Read-only tier_s1 inventory plus alias-drift warnings (no propagation)."""
    overrides = model_tier_overrides if isinstance(model_tier_overrides, Mapping) else {}
    stem_map = _downgraded_stem_map(overrides)
    global_excluded = _model_name_set(exclude_models)
    pool_excluded = (pool_exclude_models
                     if isinstance(pool_exclude_models, Mapping) else {})
    if isinstance(models, Mapping):
        models = (models.get("models") if isinstance(models.get("models"), list)
                  else list(models.values()))
    tier_s1_models, warnings = [], []
    for row in models or ():
        pool, model_id, family, probed = _inventory_model_identity(row)
        if not pool or not model_id:
            continue
        if not pool_gate_allows(
                pool, pool_gates=pool_gates,
                default_pool_enabled=default_pool_enabled,
                enforce_pool_gates=enforce_pool_gates):
            continue
        if model_id in global_excluded:
            continue
        if model_id in _model_name_set(pool_excluded.get(pool)):
            continue
        tier = derive_tier(
            model_id, model_tier_overrides=overrides, probed_tier=probed,
            pool=pool, allow_prior=False)
        if tier != "tier_s1":
            continue
        tier_s1_models.append({
            "pool": pool, "model_id": model_id,
            "origin_family": family, "tier": tier,
        })
        stem = _normalize_model_stem(model_id)
        aliases = stem_map.get(stem)
        if aliases:
            warnings.append({
                "pool": pool, "model_id": model_id,
                "normalized_stem": stem,
                "overridden_aliases": list(aliases),
            })
    return {
        "tier_s1_models": tier_s1_models,
        "uncalibrated_alias_warnings": warnings,
    }
