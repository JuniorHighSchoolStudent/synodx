"""Layer 2 纯计算：owner 声明的偏好名册条目解析与跳过原因排序。"""

from __future__ import annotations

from collections.abc import Mapping

from synodx.policy.quorum.roster_audit_primitives import _COST_KEYS, _COST_TIER_KEYS, _FAMILY_KEYS, _LOW_FLAG_KEYS, _MODEL_KEYS, _POOL_KEYS, _REASON_ORDER, _decode_pair_key, _first_sequence_field, _first_text, _row_family, _row_pair, _text


_META_KEYS = frozenset((*_COST_KEYS, *_LOW_FLAG_KEYS, *_COST_TIER_KEYS, *_FAMILY_KEYS, *_POOL_KEYS,
                        *_MODEL_KEYS, "declared_by", "source", "provenance", "profile_id",
                        "tier", "capability_tier", "models", "preferred_models", "model_ids",
                        "items", "entries", "enabled", "reason", "status"))


def _entry_declared_by(raw, default: str) -> str:
    if raw is None:
        return default
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text == "owner":
            return "owner"
        if text:
            return "unknown"
        return default
    if isinstance(raw, Mapping):
        nested = raw.get("declared_by")
        if nested is None:
            nested = raw.get("source")
        if nested is None:
            nested = raw.get("provenance")
        if nested is not None:
            return _entry_declared_by(nested, default)
        if raw.get("owner") is True:
            return "owner"
        return "unknown"
    return default


def _entry_declared_by_from_row(row, default: str) -> str:
    if not isinstance(row, Mapping):
        return default
    for key in ("declared_by", "source", "provenance", "declaredBy"):
        if row.get(key) is not None:
            return _entry_declared_by(row.get(key), default)
    if row.get("owner_declared") is True:
        return "owner"
    return default


def _entry_from_model_item(pool, item, default_declared_by: str):
    if isinstance(item, str):
        model = _text(item)
        if model is None:
            return None
        return {"pool": pool, "model": model,
                "declared_by": default_declared_by, "meta": {}}
    if isinstance(item, (list, tuple)) and len(item) == 2 and all(
            isinstance(value, str) for value in item):
        pool_candidate = _text(item[0]) or pool
        model = _text(item[1])
        if not pool_candidate or not model:
            return None
        return {"pool": pool_candidate, "model": model,
                "declared_by": default_declared_by, "meta": {}}
    if not isinstance(item, Mapping):
        return None
    entry_pool = _first_text(item, _POOL_KEYS) or pool
    entry_model = _first_text(item, _MODEL_KEYS)
    if entry_pool is None or entry_model is None:
        profile_id = _text(item.get("profile_id"))
        decoded = _decode_pair_key(profile_id) if profile_id else None
        if decoded is not None:
            entry_pool = entry_pool or decoded[0]
            entry_model = entry_model or decoded[1]
    if entry_pool is None or entry_model is None:
        return None
    declared = _entry_declared_by_from_row(item, default_declared_by)
    return {"pool": entry_pool, "model": entry_model,
            "declared_by": declared, "meta": dict(item)}


def _entry_from_pair_string(text: str, profile_map, default_declared_by: str):
    decoded = _decode_pair_key(text)
    if decoded is None and profile_map:
        key = _text(text)
        if key:
            decoded = profile_map.get(key)
    if decoded is None:
        return None
    return {"pool": decoded[0], "model": decoded[1],
            "declared_by": default_declared_by, "meta": {}}


def _parse_preferred_pool_value(pool: str, raw, default_declared_by: str,
                                profile_map) -> list[dict]:
    entries: list[dict] = []
    row_pool, row_model = _row_pair(raw, profile_map)
    if row_pool is not None and row_model is not None:
        declared = _entry_declared_by_from_row(raw, default_declared_by)
        entry = _entry_from_model_item(row_pool or pool, raw, declared)
        if entry is not None:
            entries.append(entry)
        return entries
    nested = _first_sequence_field(raw)
    base_default = _entry_declared_by_from_row(raw, default_declared_by)
    base_meta = dict(raw)
    if nested is not None:
        for item in nested:
            entry = _entry_from_model_item(pool, item, base_default)
            if entry is None:
                continue
            merged_meta = dict(base_meta)
            merged_meta.update(entry.get("meta") or {})
            entry["meta"] = merged_meta
            entries.append(entry)
        return entries
    for subkey, subval in raw.items():
        model = _text(subkey)
        if not model or subkey in _META_KEYS:
            continue
        if isinstance(subval, Mapping):
            declared = _entry_declared_by_from_row(subval, base_default)
            entries.append({"pool": pool, "model": model,
                            "declared_by": declared, "meta": dict(subval)})
        elif subval is False or subval is None:
            continue
        else:
            entries.append({"pool": pool, "model": model,
                            "declared_by": base_default, "meta": {}})
    return entries


def _parse_preferred_container(container, default_declared_by: str,
                               profile_map=None) -> list[dict]:
    entries: list[dict] = []
    if container is None:
        return entries
    if isinstance(container, str):
        entry = _entry_from_pair_string(container, profile_map, default_declared_by)
        if entry is not None:
            entries.append(entry)
        return entries
    if isinstance(container, (list, tuple, set)):
        for item in container:
            if isinstance(item, str):
                entry = _entry_from_pair_string(item, profile_map, default_declared_by)
                if entry is not None:
                    entries.append(entry)
            elif isinstance(item, Mapping):
                entry = _entry_from_model_item(None, item, default_declared_by)
                if entry is not None:
                    entries.append(entry)
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                entry = _entry_from_model_item(None, item, default_declared_by)
                if entry is not None:
                    entries.append(entry)
        return entries
    if not isinstance(container, Mapping):
        return entries
    row_pool, row_model = _row_pair(container, profile_map)
    container_sequence = _first_sequence_field(container)
    if row_pool is not None and row_model is None and container_sequence is not None:
        return _parse_preferred_pool_value(
            row_pool, container, default_declared_by, profile_map)
    if row_pool is not None and row_model is not None:
        entry = _entry_from_model_item(row_pool, container, default_declared_by)
        if entry is not None:
            entries.append(entry)
        return entries
    for key, raw in container.items():
        key_text = _text(key)
        if not key_text:
            continue
        decoded = _decode_pair_key(key_text)
        if (decoded is not None
                and not isinstance(raw, (list, tuple, set, str))):
            if raw is False or raw is None:
                continue
            meta = raw if isinstance(raw, Mapping) else {}
            declared = _entry_declared_by_from_row(meta, default_declared_by)
            entries.append({"pool": decoded[0], "model": decoded[1],
                            "declared_by": declared, "meta": dict(meta)})
            continue
        if isinstance(raw, str):
            entry = _entry_from_model_item(key_text, raw, default_declared_by)
            if entry is not None:
                entries.append(entry)
        elif isinstance(raw, (list, tuple, set)):
            for item in raw:
                entry = _entry_from_model_item(key_text, item, default_declared_by)
                if entry is not None:
                    entries.append(entry)
        elif isinstance(raw, Mapping):
            entries.extend(_parse_preferred_pool_value(
                key_text, raw, default_declared_by, profile_map))
    return entries


def _is_owner_marker(value) -> bool:
    if isinstance(value, str):
        text = value.strip().lower()
        return text == "owner" or text.startswith("owner_") or text.startswith("owner:")
    if isinstance(value, Mapping):
        for key in ("declared_by", "source", "provenance", "origin", "owner"):
            if key in value and _is_owner_marker(value.get(key)):
                return True
        if value.get("owner") is True:
            return True
    return False


def _config_provenance_is_owner(config) -> bool:
    if not isinstance(config, Mapping):
        return False
    direct_keys = (
        "pool_preferred_models_declared_by",
        "pool_preferred_models_source",
        "pool_preferred_models_provenance",
        "preferred_models_declared_by",
        "preferred_models_source",
        "preferred_models_provenance",
        "declared_by",
        "owner_declared",
    )
    for key in direct_keys:
        if key in config and _is_owner_marker(config.get(key)):
            return True
    for key in ("provenance", "sources", "source", "field_provenance", "field_sources"):
        if key not in config:
            continue
        container = config.get(key)
        if isinstance(container, Mapping):
            for nested_key in ("pool_preferred_models", "preferred_models",
                               "declared_by", "source"):
                if (nested_key in container
                        and _is_owner_marker(container.get(nested_key))):
                    return True
        elif _is_owner_marker(container):
            return True
    nested = config.get("effective")
    if isinstance(nested, Mapping) and _config_provenance_is_owner(nested):
        return True
    return False


def _collect_preferred_entries(effective_config, anchor_intent,
                               profile_map) -> list[dict]:
    entries: list[dict] = []
    anchor_owner = (isinstance(anchor_intent, Mapping)
                    and anchor_intent.get("declared_by") == "owner")
    if anchor_owner:
        for field in ("pool_preferred_models", "preferred_models",
                      "preferred_profiles", "models"):
            if field in anchor_intent:
                entries.extend(_parse_preferred_container(
                    anchor_intent.get(field), "owner", profile_map))
        anchor_pool = _first_text(anchor_intent, _POOL_KEYS)
        if anchor_pool:
            for field in ("preferred_model", "model"):
                model = _text(anchor_intent.get(field))
                if model:
                    entries.append({
                        "pool": anchor_pool,
                        "model": model,
                        "declared_by": "owner",
                        "meta": dict(anchor_intent),
                    })
                    break
    config = effective_config if isinstance(effective_config, Mapping) else {}
    source_config = config
    nested_effective = config.get("effective")
    if ("pool_preferred_models" not in source_config
            and isinstance(nested_effective, Mapping)):
        source_config = nested_effective
    config_owner = (_config_provenance_is_owner(config)
                    or anchor_owner)
    default_declared_by = "owner" if config_owner else "unknown"
    if "pool_preferred_models" in source_config:
        entries.extend(_parse_preferred_container(
            source_config.get("pool_preferred_models"),
            default_declared_by, profile_map))
    merged: dict[tuple[str, str], dict] = {}
    for entry in entries:
        key = (entry["pool"], entry["model"])
        existing = merged.get(key)
        if existing is None:
            merged[key] = {
                "pool": entry["pool"],
                "model": entry["model"],
                "declared_by": entry["declared_by"],
                "meta": dict(entry.get("meta") or {}),
            }
            continue
        if entry["declared_by"] == "owner":
            existing["declared_by"] = "owner"
        for meta_key, meta_value in (entry.get("meta") or {}).items():
            if meta_value is not None and meta_key not in existing["meta"]:
                existing["meta"][meta_key] = meta_value
    return list(merged.values())


def _selected_pairs(selected_profiles, profile_map) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    if selected_profiles is None:
        return pairs
    if isinstance(selected_profiles, Mapping):
        rows = [selected_profiles]
    elif isinstance(selected_profiles, (str, bytes)):
        rows = [selected_profiles]
    else:
        try:
            rows = list(selected_profiles)
        except TypeError:
            return pairs
    for row in rows:
        if isinstance(row, Mapping):
            pool, model = _row_pair(row, profile_map)
        elif isinstance(row, str):
            decoded = _decode_pair_key(row)
            if decoded is None:
                continue
            pool, model = decoded
        else:
            continue
        if pool and model:
            pairs.add((pool, model))
    return pairs


def _ordered_reasons(found: set[str]) -> list[str]:
    return [reason for reason in _REASON_ORDER if reason in found]


def _reasons_for_preferred(pool: str, model: str, entry: Mapping,
                           state) -> list[str]:
    found: set[str] = set()
    found |= state["pair_reasons"].get((pool, model), set())
    found |= state["pool_reasons"].get(pool, set())
    found |= state["model_reasons"].get(model, set())
    if (pool, model) in state["tainted_pairs"]:
        found.add("family_tainted")
    family = None
    meta = entry.get("meta")
    if isinstance(meta, Mapping):
        family = _row_family(meta)
    if family is None:
        family = state["pair_family"].get((pool, model))
    if family is None:
        family = state["model_family"].get(model)
    if family and family in state["tainted_families"]:
        found.add("family_tainted")
    if (state.get("default_pool_enabled") is False
            and pool not in state.get("gate_enabled_pools", set())):
        found.add("pool_disabled")
    return _ordered_reasons(found)
