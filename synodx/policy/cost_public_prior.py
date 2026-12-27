"""Layer 2 公开先验文档规范化、受约束加载与查找。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path

from .cost_quota_primitives import (
    ALL_TIERS,
    CURRENT_TIER_TAXONOMY_VERSION,
    PUBLIC_PRIOR_SCHEMA,
    CostQuotaPolicyError,
    _PUBLIC_PRIOR_ENTRY_KEYS,
    _is_finite_number,
    _normalize_named_key,
    _normalize_pricing_entry,
    normalize_capability_tier,
    parse_tier_taxonomy_version,
    resolve_item_taxonomy_version,
)


def _normalize_public_prior_key(raw_key: object) -> str:
    return _normalize_named_key(raw_key, "public_prior_invalid")


def _normalize_benchmark_scores(raw: object) -> dict:
    if not isinstance(raw, Mapping):
        raise CostQuotaPolicyError("public_prior_invalid")
    result: dict[str, float] = {}
    for raw_key, value in raw.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise CostQuotaPolicyError("public_prior_invalid")
        key = raw_key.strip()
        if key in result or not _is_finite_number(value) or value < 0:
            raise CostQuotaPolicyError("public_prior_invalid")
        result[key] = float(value)
    return dict(sorted(result.items()))


def _parse_prior_taxonomy_version(raw: object, *, default: int = 1) -> int:
    try:
        return parse_tier_taxonomy_version(raw, default=default)
    except ValueError as error:
        raise CostQuotaPolicyError(
            str(error) or "tier_taxonomy_version_invalid") from None


def _normalize_prior_tier(raw_tier: object, *, taxonomy_version: int) -> str:
    mapped = normalize_capability_tier(
        raw_tier, taxonomy_version=taxonomy_version)
    if mapped not in ALL_TIERS:
        raise CostQuotaPolicyError("public_prior_invalid")
    return mapped


def _normalize_public_prior_entry(raw: object, *, taxonomy_version: int = 1) -> dict:
    if not isinstance(raw, Mapping):
        raise CostQuotaPolicyError("public_prior_invalid")
    if set(raw) - _PUBLIC_PRIOR_ENTRY_KEYS:
        raise CostQuotaPolicyError("public_prior_invalid")
    result: dict = {}
    if "prior_tier" in raw:
        result["prior_tier"] = _normalize_prior_tier(
            raw["prior_tier"], taxonomy_version=taxonomy_version)
    if "credit_multiplier" in raw:
        credit = raw["credit_multiplier"]
        if not _is_finite_number(credit) or credit < 0:
            raise CostQuotaPolicyError("public_prior_invalid")
        result["credit_multiplier"] = float(credit)
    free_tier = None
    if "free_tier" in raw:
        free_tier = raw["free_tier"]
        if not isinstance(free_tier, bool):
            raise CostQuotaPolicyError("public_prior_invalid")
        result["free_tier"] = free_tier
    pricing = None
    if "pricing" in raw:
        pricing = _normalize_pricing_entry(raw["pricing"])
        result["pricing"] = pricing
    if "benchmark_scores" in raw:
        result["benchmark_scores"] = _normalize_benchmark_scores(raw["benchmark_scores"])
    if "notes" in raw:
        notes = raw["notes"]
        if not isinstance(notes, str):
            raise CostQuotaPolicyError("public_prior_invalid")
        result["notes"] = notes.strip()
    if free_tier is True:
        credit = result.get("credit_multiplier")
        positive_pricing = pricing is not None and any(
            rate is not None and rate > 0 for rate in pricing.values())
        if (credit is not None and credit > 0) or positive_pricing:
            raise CostQuotaPolicyError("public_prior_free_tier_conflict")
    return result


def normalize_public_prior(raw: Mapping) -> dict:
    """Fail-closed validation/normalization of a public prior document."""
    if not isinstance(raw, Mapping):
        raise CostQuotaPolicyError("public_prior_invalid")
    if raw.get("schema") != PUBLIC_PRIOR_SCHEMA:
        raise CostQuotaPolicyError("public_prior_invalid")
    taxonomy_version = _parse_prior_taxonomy_version(
        raw.get("tier_taxonomy_version"), default=1)
    meta = {}
    for field in ("prior_version", "published_at", "source_url"):
        value = raw.get(field)
        if not isinstance(value, str) or not value.strip():
            raise CostQuotaPolicyError("public_prior_invalid")
        meta[field] = value.strip()
    raw_entries = raw.get("entries")
    if not isinstance(raw_entries, Mapping) or not raw_entries:
        raise CostQuotaPolicyError("public_prior_invalid")
    entries = {}
    for raw_key, raw_entry in raw_entries.items():
        key = _normalize_public_prior_key(raw_key)
        if key in entries:
            raise CostQuotaPolicyError("public_prior_invalid")
        entries[key] = _normalize_public_prior_entry(
            raw_entry, taxonomy_version=taxonomy_version)
    return {
        "schema": PUBLIC_PRIOR_SCHEMA,
        "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
        "prior_version": meta["prior_version"],
        "published_at": meta["published_at"],
        "source_url": meta["source_url"],
        "entries": dict(sorted(entries.items())),
    }


def _path_within(path: Path, root: Path) -> bool:
    try:
        return path.is_relative_to(root)
    except (OSError, ValueError):
        return False


def _allowed_prior_roots(project_root: Path, allowed_import_roots) -> list[Path]:
    roots = [project_root]
    items = ()
    if allowed_import_roots and not isinstance(allowed_import_roots, (str, bytes)):
        try:
            items = tuple(allowed_import_roots)
        except TypeError:
            items = ()
    for item in items:
        if not isinstance(item, (str, Path)) or not str(item).strip():
            continue
        try:
            roots.append(Path(item).resolve())
        except (OSError, ValueError):
            continue
    return roots


def _reject_duplicate_json_keys(pairs, error_code: str = "public_prior_invalid") -> dict:
    """object_pairs_hook: reject duplicate keys at any object level, also after strip."""
    result: dict = {}
    seen: set = set()
    for key, value in pairs:
        probe = key.strip() if isinstance(key, str) else key
        if probe in seen:
            raise CostQuotaPolicyError(error_code)
        seen.add(probe)
        result[key] = value
    return result


def load_public_prior(project_root: str | Path, prior_path: str | Path | None,
                      *, allowed_import_roots=()) -> dict | None:
    """Load a public prior from a path confined to project_root/allowed roots."""
    if prior_path is None:
        return None
    if not isinstance(prior_path, (str, Path)) or not str(prior_path).strip():
        raise CostQuotaPolicyError("public_prior_path_invalid")
    try:
        root = Path(project_root).resolve()
    except (TypeError, OSError, ValueError):
        raise CostQuotaPolicyError("public_prior_path_invalid") from None
    raw_candidate = Path(prior_path)
    candidate = raw_candidate if raw_candidate.is_absolute() else root / raw_candidate
    try:
        resolved = candidate.resolve()
    except (OSError, ValueError):
        raise CostQuotaPolicyError("public_prior_path_invalid") from None
    roots = _allowed_prior_roots(root, allowed_import_roots)
    if not any(_path_within(resolved, allowed_root) for allowed_root in roots):
        raise CostQuotaPolicyError("public_prior_path_forbidden")
    try:
        raw_bytes = resolved.read_bytes()
    except OSError:
        raise CostQuotaPolicyError("public_prior_unreadable") from None
    try:
        data = json.loads(
            raw_bytes.decode("utf-8-sig"), object_pairs_hook=_reject_duplicate_json_keys)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise CostQuotaPolicyError("public_prior_invalid") from None
    normalized = normalize_public_prior(data)
    normalized["prior_sha256"] = hashlib.sha256(raw_bytes).hexdigest()
    normalized["resolved_path"] = str(resolved)
    return normalized


def _public_prior_entries(prior: Mapping | None) -> Mapping | None:
    if not isinstance(prior, Mapping):
        return None
    metadata_keys = (
        "schema", "prior_version", "prior_sha256", "resolved_path",
        "tier_taxonomy_version",
    )
    if isinstance(prior.get("entries"), Mapping) and (
            any(key in prior for key in metadata_keys) or len(prior) == 1):
        return prior["entries"]
    return prior


def _resolved_entry_with_canonical_tier(
    entry: Mapping, prior_ver: int
) -> dict | Mapping:
    raw_tier = entry.get("prior_tier")
    if not isinstance(raw_tier, str) or not raw_tier.strip():
        return entry
    try:
        entry_ver = resolve_item_taxonomy_version(entry, default=prior_ver)
        mapped = normalize_capability_tier(raw_tier, taxonomy_version=entry_ver)
    except ValueError as error:
        raise CostQuotaPolicyError(
            str(error) or "tier_taxonomy_version_invalid") from None
    if mapped is not None:
        return {
            **entry,
            "prior_tier": mapped,
            "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
        }
    return entry


def resolve_public_prior_entry(prior: Mapping | None, model_id: str,
                               *, pool: str | None = None) -> dict | None:
    """Lookup pool:model_id -> pool:* -> model_id; return None when absent."""
    entries = _public_prior_entries(prior)
    if not isinstance(entries, Mapping):
        return None
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    prior_ver = _parse_prior_taxonomy_version(
        prior.get("tier_taxonomy_version") if isinstance(prior, Mapping) else None,
        default=1,
    )
    model = model_id.strip()
    pool_name = pool.strip() if isinstance(pool, str) else ""
    candidates = []
    if pool_name:
        candidates.extend((f"{pool_name}:{model}", f"{pool_name}:*"))
    candidates.append(model)
    for key in candidates:
        entry = entries.get(key)
        if isinstance(entry, Mapping):
            return _resolved_entry_with_canonical_tier(entry, prior_ver)
    return None
