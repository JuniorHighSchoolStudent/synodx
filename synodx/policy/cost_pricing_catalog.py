"""Layer 2 定价目录加载、合并与模型定价解析。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path

from .cost_public_prior import (
    _allowed_prior_roots,
    _path_within,
    _reject_duplicate_json_keys,
    resolve_public_prior_entry,
)
from .cost_quota_primitives import (
    COST_QUOTA_POLICY_SCHEMA,
    PRICING_CATALOG_SCHEMA,
    CostQuotaPolicyError,
    _CATALOG_META_KEYS,
    _PRICING_CATALOG_TOP_KEYS,
    _is_finite_number,
    _normalize_named_key,
    _normalize_pricing_entry,
    normalize_cost_quota_policy,
)


def normalize_pricing_catalog(raw: Mapping) -> dict:
    """Fail-closed validation/normalization of a pricing-catalog/1 document."""
    if not isinstance(raw, Mapping):
        raise CostQuotaPolicyError("pricing_catalog_invalid")
    if raw.get("schema") != PRICING_CATALOG_SCHEMA:
        raise CostQuotaPolicyError("pricing_catalog_invalid")
    if set(raw) - _PRICING_CATALOG_TOP_KEYS:
        raise CostQuotaPolicyError("pricing_catalog_invalid")
    version = raw.get("catalog_version")
    if not isinstance(version, str) or not version.strip():
        raise CostQuotaPolicyError("pricing_catalog_invalid")
    currency = raw.get("currency", "USD")
    if not isinstance(currency, str) or currency != "USD":
        raise CostQuotaPolicyError("pricing_catalog_currency_unsupported")
    result = {
        "schema": PRICING_CATALOG_SCHEMA,
        "catalog_version": version.strip(),
        "currency": currency,
    }
    if "updated_at" in raw:
        updated_at = raw["updated_at"]
        if not isinstance(updated_at, str) or not updated_at.strip():
            raise CostQuotaPolicyError("pricing_catalog_invalid")
        result["updated_at"] = updated_at.strip()
    if "notes" in raw:
        notes = raw["notes"]
        if not isinstance(notes, str):
            raise CostQuotaPolicyError("pricing_catalog_invalid")
        result["notes"] = notes.strip()
    raw_entries = raw.get("entries")
    if not isinstance(raw_entries, Mapping) or not raw_entries:
        raise CostQuotaPolicyError("pricing_catalog_invalid")
    entries: dict = {}
    for raw_key, raw_entry in raw_entries.items():
        key = _normalize_named_key(raw_key, "pricing_catalog_invalid")
        if key in entries:
            raise CostQuotaPolicyError("pricing_catalog_invalid")
        entries[key] = _normalize_pricing_entry(raw_entry)
    result["entries"] = dict(sorted(entries.items()))
    return result


def _catalog_core(source: Mapping) -> dict:
    return {
        key: value for key, value in source.items()
        if key not in ("catalog_sha256", "resolved_path")
    }


def _looks_like_pricing_catalog(source: Mapping) -> bool:
    return (
        source.get("schema") == PRICING_CATALOG_SCHEMA
        or ("entries" in source
            and any(key in source for key in _CATALOG_META_KEYS))
    )


def _looks_like_policy(source: Mapping) -> bool:
    return (
        source.get("schema") == COST_QUOTA_POLICY_SCHEMA
        or ("model_pricing_table" in source
            and any(key in source for key in ("schema", "pool_quota_policies")))
    )


def load_pricing_catalog(project_root: str | Path, catalog_path: str | Path | None,
                         *, allowed_import_roots=()) -> dict | None:
    """Load a pricing-catalog/1 document confined to project/allowed roots."""
    if catalog_path is None:
        return None
    if not isinstance(catalog_path, (str, Path)) or not str(catalog_path).strip():
        raise CostQuotaPolicyError("pricing_catalog_path_invalid")
    try:
        root = Path(project_root).resolve()
    except (TypeError, OSError, ValueError):
        raise CostQuotaPolicyError("pricing_catalog_path_invalid") from None
    raw_candidate = Path(catalog_path)
    candidate = raw_candidate if raw_candidate.is_absolute() else root / raw_candidate
    try:
        resolved = candidate.resolve()
    except (OSError, ValueError):
        raise CostQuotaPolicyError("pricing_catalog_path_invalid") from None
    roots = _allowed_prior_roots(root, allowed_import_roots)
    if not any(_path_within(resolved, allowed_root) for allowed_root in roots):
        raise CostQuotaPolicyError("pricing_catalog_path_forbidden")
    try:
        raw_bytes = resolved.read_bytes()
    except OSError:
        raise CostQuotaPolicyError("pricing_catalog_unreadable") from None
    try:
        data = json.loads(
            raw_bytes.decode("utf-8-sig"),
            object_pairs_hook=lambda pairs: _reject_duplicate_json_keys(
                pairs, "pricing_catalog_invalid"),
        )
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise CostQuotaPolicyError("pricing_catalog_invalid") from None
    normalized = normalize_pricing_catalog(data)
    normalized["catalog_sha256"] = hashlib.sha256(raw_bytes).hexdigest()
    normalized["resolved_path"] = str(resolved)
    return normalized


def _bare_pricing_table(source: Mapping) -> dict:
    entries: dict = {}
    for raw_key, raw_entry in source.items():
        key = _normalize_named_key(raw_key, "pricing_catalog_invalid")
        if key in entries:
            raise CostQuotaPolicyError("pricing_catalog_invalid")
        entries[key] = _normalize_pricing_entry(raw_entry)
    return entries


def _table_from_source(source: object) -> dict | None:
    if source is None:
        return None
    if not isinstance(source, Mapping):
        raise CostQuotaPolicyError("pricing_catalog_invalid")
    if _looks_like_pricing_catalog(source):
        return normalize_pricing_catalog(_catalog_core(source))["entries"]
    if _looks_like_policy(source):
        return normalize_cost_quota_policy(source)["model_pricing_table"]
    return _bare_pricing_table(source)


def merge_pricing_tables(*tables: Mapping | None) -> dict:
    """逐源独立 fail-closed 校验，按参数顺序高优先级覆盖低优先级合并。"""
    merged: dict = {}
    for table in reversed(tables):
        entries = _table_from_source(table)
        if entries:
            merged.update(entries)
    return dict(sorted(merged.items()))


def _prior_entry_has_free_tier_conflict(entry: Mapping) -> bool:
    if entry.get("free_tier") is not True:
        return False
    credit = entry.get("credit_multiplier")
    if _is_finite_number(credit) and credit > 0:
        return True
    pricing = entry.get("pricing")
    if isinstance(pricing, Mapping):
        for rate in pricing.values():
            if _is_finite_number(rate) and rate > 0:
                return True
    return False


def _resolve_prior_pricing(prior: Mapping | None, model: str,
                           pool_name: str) -> tuple[dict | None, str]:
    prior_entry = resolve_public_prior_entry(prior, model, pool=pool_name or None)
    if isinstance(prior_entry, Mapping):
        if _prior_entry_has_free_tier_conflict(prior_entry):
            return None, "unknown"
        pricing = prior_entry.get("pricing")
        if isinstance(pricing, Mapping) and pricing:
            return pricing, "public_prior_pricing"
        if prior_entry.get("free_tier") is True:
            return {
                "input_per_1m_usd": 0.0,
                "cached_input_per_1m_usd": 0.0,
                "output_per_1m_usd": 0.0,
                "reasoning_per_1m_usd": 0.0,
            }, "public_prior_pricing"
    return None, "unknown"


def _lookup_pricing_candidates(table: Mapping, model: str,
                               pool_name: str) -> tuple[dict | None, str]:
    candidates = []
    if pool_name:
        candidates.extend((f"{pool_name}:{model}", f"{pool_name}:*"))
    candidates.append(model)
    for key in candidates:
        if key in table:
            return _normalize_pricing_entry(table[key]), "pricing_table"
    return None, "unknown"


def resolve_model_pricing(pricing_table: Mapping | None, model_id: str, *,
                          pool: str | None = None,
                          prior: Mapping | None = None,
                          allow_prior_fallback: bool = True) -> tuple[dict | None, str]:
    """Resolve USD pricing: catalog pool:model > pool:* > model > prior > unknown."""
    table = pricing_table if isinstance(pricing_table, Mapping) else {}
    model = model_id.strip() if isinstance(model_id, str) else ""
    pool_name = pool.strip() if isinstance(pool, str) else ""
    if _looks_like_pricing_catalog(table):
        try:
            table = normalize_pricing_catalog(_catalog_core(table))["entries"]
        except CostQuotaPolicyError:
            return None, "unknown"
    if model:
        try:
            entry, source = _lookup_pricing_candidates(table, model, pool_name)
        except CostQuotaPolicyError:
            return None, "unknown"
        if entry is not None:
            return entry, source
        if allow_prior_fallback is True:
            return _resolve_prior_pricing(prior, model, pool_name)
    return None, "unknown"
