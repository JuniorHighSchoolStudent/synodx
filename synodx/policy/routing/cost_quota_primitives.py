"""Layer 2 成本配额纯原语：策略模型、定价条目与配额状态。

无同层依赖；仅复用 Layer 1 能力档位 SSOT 与标准库。
"""

from __future__ import annotations

import math
from collections.abc import Mapping

# Layer 1 tier taxonomy SSOT; relative import keeps this pure-policy module's
# static import graph stdlib-only while binding the canonical version/sets/normalizers.
from synodx.runtime.evidence import capability_evidence_tiers as _tier_ssot

ALL_TIERS = _tier_ssot.ALL_TIERS
CURRENT_TIER_TAXONOMY_VERSION = _tier_ssot.CURRENT_TIER_TAXONOMY_VERSION
normalize_capability_tier = _tier_ssot.normalize_capability_tier
parse_tier_taxonomy_version = _tier_ssot.parse_tier_taxonomy_version
resolve_item_taxonomy_version = _tier_ssot.resolve_item_taxonomy_version

COST_QUOTA_POLICY_SCHEMA = "cost-quota-policy/1"
COST_ESTIMATE_SCHEMA = "cost-estimate/1"
PUBLIC_PRIOR_SCHEMA = "public-benchmark-pricing-prior/1"
PRICING_CATALOG_SCHEMA = "pricing-catalog/1"
PRICING_CATALOG_FILENAME = "pricing-catalog.json"
VALID_COST_BALANCE_MODES = frozenset((
    "weighted_then_cost",
    "free_first_weighted",
    "cost_first",
))
DEFAULT_COST_BALANCE_MODE = "weighted_then_cost"
_PUBLIC_PRIOR_ENTRY_KEYS = frozenset((
    "prior_tier", "credit_multiplier", "free_tier", "pricing",
    "benchmark_scores", "notes",
))
_PRICING_CATALOG_TOP_KEYS = frozenset((
    "schema", "catalog_version", "currency", "updated_at", "entries", "notes",
))
_CATALOG_META_KEYS = frozenset((
    "schema", "catalog_version", "currency", "updated_at", "notes",
    "catalog_sha256", "resolved_path",
))

_PRICING_KEYS = frozenset((
    "input_per_1m_usd",
    "cached_input_per_1m_usd",
    "output_per_1m_usd",
    "reasoning_per_1m_usd",
))
_POOL_POLICY_KEYS = frozenset((
    "period_limit",
    "period_unit",
    "reserve_flagship_threshold",
    "account_id",
))
_VALID_PERIOD_UNITS = frozenset(("requests", "credits", "usd", "tokens"))
_STATUS_RANK = {
    "unknown": 1,
    "ok": 2,
    "low": 3,
    "exhausted": 4,
    "hard_exhausted": 5,
}


class CostQuotaPolicyError(ValueError):
    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


def _is_finite_number(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def _normalize_price(value: object, *, required: bool) -> float | None:
    if value is None:
        if required:
            raise CostQuotaPolicyError("model_pricing_invalid")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CostQuotaPolicyError("model_pricing_invalid")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise CostQuotaPolicyError("model_pricing_invalid") from None
    if not math.isfinite(number) or number < 0:
        raise CostQuotaPolicyError("model_pricing_invalid")
    return number


def _normalize_pricing_entry(raw: object) -> dict:
    if not isinstance(raw, Mapping):
        raise CostQuotaPolicyError("model_pricing_invalid")
    if set(raw) - _PRICING_KEYS:
        raise CostQuotaPolicyError("model_pricing_invalid")
    input_rate = _normalize_price(raw.get("input_per_1m_usd"), required=True)
    cached_rate = _normalize_price(raw.get("cached_input_per_1m_usd"), required=False)
    output_rate = _normalize_price(raw.get("output_per_1m_usd"), required=True)
    reasoning_rate = _normalize_price(raw.get("reasoning_per_1m_usd"), required=False)
    return {
        "input_per_1m_usd": input_rate,
        "cached_input_per_1m_usd": cached_rate,
        "output_per_1m_usd": output_rate,
        "reasoning_per_1m_usd": reasoning_rate,
    }


def _normalize_pool_entry(raw: object) -> dict:
    if not isinstance(raw, Mapping):
        raise CostQuotaPolicyError("pool_quota_policy_invalid")
    if set(raw) - _POOL_POLICY_KEYS:
        raise CostQuotaPolicyError("pool_quota_policy_invalid")
    limit = raw.get("period_limit")
    if not _is_finite_number(limit) or limit <= 0:
        raise CostQuotaPolicyError("pool_quota_policy_invalid")
    unit = raw.get("period_unit")
    if unit not in _VALID_PERIOD_UNITS:
        raise CostQuotaPolicyError("pool_quota_policy_invalid")
    threshold = raw.get("reserve_flagship_threshold")
    if not _is_finite_number(threshold) or not (0 < threshold < 1):
        raise CostQuotaPolicyError("pool_quota_policy_invalid")
    account_id = raw.get("account_id", "default")
    if not isinstance(account_id, str) or not account_id.strip():
        raise CostQuotaPolicyError("pool_quota_policy_invalid")
    return {
        "period_limit": float(limit),
        "period_unit": unit,
        "reserve_flagship_threshold": float(threshold),
        "account_id": account_id.strip(),
    }


def _normalize_named_table(raw: object, entry_normalizer, code: str) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise CostQuotaPolicyError(code)
    result: dict = {}
    for raw_key, raw_entry in raw.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise CostQuotaPolicyError(code)
        key = raw_key.strip()
        if key in result:
            raise CostQuotaPolicyError(code)
        result[key] = entry_normalizer(raw_entry)
    return dict(sorted(result.items()))


def normalize_cost_quota_policy(raw: dict | None) -> dict:
    """校验并规范化策略；拒绝 bool、NaN/inf、负价与非法阈值。"""
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise CostQuotaPolicyError("cost_quota_policy_invalid")
    schema = raw.get("schema")
    if schema is not None and schema != COST_QUOTA_POLICY_SCHEMA:
        raise CostQuotaPolicyError("cost_quota_policy_schema_invalid")
    pricing = _normalize_named_table(
        raw.get("model_pricing_table"),
        _normalize_pricing_entry,
        "model_pricing_table_invalid",
    )
    pools = _normalize_named_table(
        raw.get("pool_quota_policies"),
        _normalize_pool_entry,
        "pool_quota_policies_invalid",
    )
    return {
        "schema": COST_QUOTA_POLICY_SCHEMA,
        "model_pricing_table": pricing,
        "pool_quota_policies": pools,
    }


def _quota_status_payload(pool: str, entry: dict | None, consumed: float,
                          reset_at: int | None, ratio: float | None,
                          quota_exhausted: bool, quota_low: bool, status: str) -> dict:
    return {
        "pool": pool,
        "account_id": entry.get("account_id") if entry is not None else None,
        "quota_exhausted": quota_exhausted,
        "quota_low": quota_low,
        "remaining_ratio": ratio,
        "status": status,
        "consumed": consumed,
        "period_limit": entry.get("period_limit") if entry is not None else None,
        "period_unit": entry.get("period_unit") if entry is not None else None,
        "reset_at": reset_at,
    }


def evaluate_pool_quota_status(
    pool: str,
    *,
    policy_entry: dict | None,
    consumed: float,
    reset_at: int | None = None,
    hard_quota_exhausted: bool = False,
) -> dict:
    """硬配额耗尽永远优先；软配额未知时不伪造低额度或耗尽结论。"""
    if not _is_finite_number(consumed) or consumed < 0:
        raise CostQuotaPolicyError("quota_consumption_invalid")
    consumed_value = float(consumed)
    entry = None
    if policy_entry is not None:
        entry = _normalize_pool_entry(policy_entry)
    ratio = None
    if entry is not None:
        remaining = entry["period_limit"] - consumed_value
        ratio = max(0.0, remaining / entry["period_limit"])
    if hard_quota_exhausted is True:
        return _quota_status_payload(
            pool, entry, consumed_value, reset_at, ratio,
            True, True, "hard_exhausted",
        )
    if entry is None:
        return _quota_status_payload(
            pool, None, consumed_value, reset_at, None,
            False, False, "unknown",
        )
    if consumed_value >= entry["period_limit"] or ratio <= 0.0:
        return _quota_status_payload(
            pool, entry, consumed_value, reset_at, ratio,
            True, True, "exhausted",
        )
    quota_low = ratio <= entry["reserve_flagship_threshold"]
    status = "low" if quota_low else "ok"
    return _quota_status_payload(
        pool, entry, consumed_value, reset_at, ratio,
        False, quota_low, status,
    )


def free_first_cost_bucket(cost) -> int:
    """0 for exact zero cost, 1 for positive finite cost, 2 for unknown/invalid."""
    if not _is_finite_number(cost):
        return 2
    value = float(cost)
    if value == 0.0:
        return 0
    if value > 0.0:
        return 1
    return 2


def _normalize_named_key(raw_key: object, error_code: str) -> str:
    if not isinstance(raw_key, str):
        raise CostQuotaPolicyError(error_code)
    key = raw_key.strip()
    if not key or key == "unknown":
        raise CostQuotaPolicyError(error_code)
    if ":" not in key:
        return key
    if key.count(":") != 1:
        raise CostQuotaPolicyError(error_code)
    pool, model = (part.strip() for part in key.split(":", 1))
    if (not pool or not model or pool == "unknown" or model == "unknown"):
        raise CostQuotaPolicyError(error_code)
    return f"{pool}:{model}"
