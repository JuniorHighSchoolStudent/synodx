"""Layer 3: 成本配额策略文件加载与配额消费账本持久化。

只依赖 Layer 2 ``cost_quota_policy`` 与同层 ``paths`` / ``store_locked_json``；
写入经统一文件锁与原子替换，只读汇总绝不创建任何文件。
"""

from __future__ import annotations

import math
from pathlib import Path
from synodx.policy.routing.cost_quota_policy import (
    evaluate_pool_quota_status,
    normalize_cost_quota_policy,
)
from synodx.storage.ledgers.store_locked_json import atomic_write_bytes, canonical_json, locked_file

from synodx.storage.ledgers.store_cost_quota_helpers import (
    COST_QUOTA_LEDGER_SCHEMA,
    CostQuotaLedgerCorruptError,
    _bucket_entry,
    _ensure_bucket,
    _ledger_path,
    _load_ledger,
    _lock_error,
    _read_ledger_readonly,
    _record_result,
    _validate_record_inputs,
    POLICY_FILENAME,
    LEDGER_FILENAME,
    CostQuotaLedgerLockError,
    load_cost_quota_policy_file,
)

from synodx.storage.ledgers import (
    store_cost_quota_helpers as _store_cost_quota_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def record_quota_consumption(
    project_root: Path,
    *,
    pool: str,
    account_id: str = "default",
    period_key: str,
    dispatch_id: str,
    attempt_index: int,
    delta: float,
    reset_at: int | None = None,
    ledger_path: Path | None = None,
) -> dict:
    """按幂等键记录消费；重复键不重复累计，聚合粒度为 (pool, account, period)。"""
    clean = _validate_record_inputs(
        pool=pool,
        account_id=account_id,
        period_key=period_key,
        dispatch_id=dispatch_id,
        attempt_index=attempt_index,
        delta=delta,
        reset_at=reset_at,
    )
    clean_pool, clean_account, clean_period, clean_dispatch, attempt, delta_value, clean_reset = clean
    key = f"{clean_pool}|{clean_account}|{clean_period}|{clean_dispatch}|{attempt}"
    target = _ledger_path(project_root, ledger_path)
    with locked_file(target, lock_error_factory=_lock_error):
        ledger = _load_ledger(target)
        records = ledger["records"]
        buckets = ledger["buckets"]
        if key in records:
            bucket = _bucket_entry(buckets, clean_pool, clean_account, clean_period) or {}
            consumed = float(bucket.get("consumed", 0.0))
            existing_reset = bucket.get("reset_at")
            return _record_result(
                applied=False,
                key=key,
                pool=clean_pool,
                account_id=clean_account,
                period_key=clean_period,
                dispatch_id=clean_dispatch,
                attempt_index=attempt,
                delta=delta_value,
                consumed=consumed,
                reset_at=existing_reset,
            )
        records[key] = {
            "pool": clean_pool,
            "account_id": clean_account,
            "period_key": clean_period,
            "dispatch_id": clean_dispatch,
            "attempt_index": attempt,
            "delta": delta_value,
            "reset_at": clean_reset,
        }
        bucket = _ensure_bucket(buckets, clean_pool, clean_account, clean_period)
        previous = bucket.get("consumed", 0.0)
        if isinstance(previous, bool) or not isinstance(previous, (int, float)):
            raise CostQuotaLedgerCorruptError("cost_quota_ledger_invalid_bucket")
        consumed = round(float(previous) + delta_value, 12)
        bucket["consumed"] = consumed
        bucket["count"] = int(bucket.get("count", 0)) + 1
        if clean_reset is not None or bucket.get("reset_at") is None:
            bucket["reset_at"] = clean_reset
        blob = canonical_json(ledger).encode("utf-8")
        atomic_write_bytes(target, blob, prefix=".cost-quota-")
        return _record_result(
            applied=True,
            key=key,
            pool=clean_pool,
            account_id=clean_account,
            period_key=clean_period,
            dispatch_id=clean_dispatch,
            attempt_index=attempt,
            delta=delta_value,
            consumed=consumed,
            reset_at=bucket.get("reset_at"),
        )


def _collect_ledger_rows(buckets: dict, period_key: str | None) -> dict[tuple[str, str], dict]:
    grouped: dict[tuple[str, str], dict] = {}
    if not isinstance(buckets, dict):
        return grouped
    for pool, pool_map in sorted(buckets.items()):
        if not isinstance(pool, str) or not isinstance(pool_map, dict):
            continue
        for account_id, account_map in sorted(pool_map.items()):
            if not isinstance(account_id, str) or not isinstance(account_map, dict):
                continue
            for bucket_period, bucket in sorted(account_map.items()):
                if not isinstance(bucket_period, str) or not isinstance(bucket, dict):
                    continue
                if period_key is not None and bucket_period != period_key:
                    continue
                consumed = bucket.get("consumed")
                if isinstance(consumed, bool) or not isinstance(consumed, (int, float)):
                    continue
                if not math.isfinite(consumed) or consumed < 0:
                    continue
                reset_at = bucket.get("reset_at")
                if isinstance(reset_at, bool) or (reset_at is not None and not isinstance(reset_at, int)):
                    reset_at = None
                row = grouped.setdefault(
                    (pool, account_id),
                    {"consumed": 0.0, "reset_at": None},
                )
                row["consumed"] = round(row["consumed"] + float(consumed), 12)
                if reset_at is not None and (
                    row["reset_at"] is None or reset_at > row["reset_at"]
                ):
                    row["reset_at"] = reset_at
    return grouped


def _summarize_pool(pool: str, policy_entry: dict | None,
                    account_rows: dict[str, dict],
                    hard_exhausted: bool) -> dict:
    account_ids = set(account_rows)
    if policy_entry is not None:
        account_ids.add(policy_entry["account_id"])
    if not account_ids and hard_exhausted:
        account_ids.add("default")
    accounts: dict[str, dict] = {}
    for account_id in sorted(account_ids):
        row = account_rows.get(account_id, {"consumed": 0.0, "reset_at": None})
        applicable = None
        if policy_entry is not None and policy_entry["account_id"] == account_id:
            applicable = policy_entry
        status = evaluate_pool_quota_status(
            pool,
            policy_entry=applicable,
            consumed=row["consumed"],
            reset_at=row["reset_at"],
            hard_quota_exhausted=hard_exhausted,
        )
        accounts[account_id] = status
    statuses = list(accounts.values())
    if not statuses:
        fallback = evaluate_pool_quota_status(
            pool,
            policy_entry=None,
            consumed=0.0,
            reset_at=None,
            hard_quota_exhausted=hard_exhausted,
        )
        statuses.append(fallback)
    quota_exhausted = any(item["quota_exhausted"] for item in statuses)
    quota_low = any(item["quota_low"] for item in statuses)
    ratios = [item["remaining_ratio"] for item in statuses if item["remaining_ratio"] is not None]
    remaining_ratio = min(ratios) if ratios else None
    worst = max(statuses, key=lambda item: _STATUS_RANK_VALUE.get(item["status"], 0))
    resets = [item["reset_at"] for item in statuses if item["reset_at"] is not None]
    pooled_consumed = round(sum(float(item["consumed"]) for item in statuses), 12)
    return {
        "pool": pool,
        "account_id": policy_entry.get("account_id") if policy_entry is not None else None,
        "status": worst["status"],
        "quota_exhausted": quota_exhausted,
        "quota_low": quota_low,
        "remaining_ratio": remaining_ratio,
        "consumed": pooled_consumed,
        "period_limit": policy_entry.get("period_limit") if policy_entry is not None else None,
        "period_unit": policy_entry.get("period_unit") if policy_entry is not None else None,
        "reset_at": max(resets) if resets else None,
        "accounts": accounts,
    }


_STATUS_RANK_VALUE = {
    "unknown": 1,
    "ok": 2,
    "low": 3,
    "exhausted": 4,
    "hard_exhausted": 5,
}


def read_quota_ledger_summary(
    project_root: Path,
    *,
    policy: dict | None = None,
    hard_exhausted_pools: set[str] | frozenset[str] = frozenset(),
    period_key: str | None = None,
    ledger_path: Path | None = None,
) -> dict:
    """纯只读汇总每池/账户配额状态；账本缺失时不创建任何文件或目录。"""
    target = _ledger_path(project_root, ledger_path)
    present, ledger, corrupt = _read_ledger_readonly(target)
    normalized = normalize_cost_quota_policy(policy)
    pool_policies = normalized["pool_quota_policies"]
    hard_pools = {str(pool) for pool in hard_exhausted_pools}
    grouped = _collect_ledger_rows(ledger["buckets"], period_key)
    grouped_by_pool: dict[str, dict[str, dict]] = {}
    for (pool, account_id), row in grouped.items():
        grouped_by_pool.setdefault(pool, {})[account_id] = row
    all_pools = set(grouped_by_pool) | set(pool_policies) | hard_pools
    pools_summary: dict[str, dict] = {}
    quota_low_pools: list[str] = []
    quota_exhausted_pools: list[str] = []
    for pool in sorted(all_pools):
        pool_summary = _summarize_pool(
            pool,
            pool_policies.get(pool),
            grouped_by_pool.get(pool, {}),
            pool in hard_pools,
        )
        pools_summary[pool] = pool_summary
        if pool_summary["quota_low"]:
            quota_low_pools.append(pool)
        if pool_summary["quota_exhausted"]:
            quota_exhausted_pools.append(pool)
    return {
        "schema": COST_QUOTA_LEDGER_SCHEMA,
        "ledger_present": present,
        "ledger_corrupt": corrupt,
        "period_key": period_key,
        "pools": pools_summary,
        "quota_low_pools": quota_low_pools,
        "quota_exhausted_pools": quota_exhausted_pools,
    }


install_facade_bridge(__name__, (_store_cost_quota_helpers,))
