"""Layer 3: 成本配额策略文件加载与配额消费账本持久化。

只依赖 Layer 2 ``cost_quota_policy`` 与同层 ``paths`` / ``store_locked_json``；
写入经统一文件锁与原子替换，只读汇总绝不创建任何文件。
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from pathlib import Path

from .cost_quota_policy import (
    CostQuotaPolicyError,
    evaluate_pool_quota_status,
    normalize_cost_quota_policy,
)
from .paths import resolve_project_runtime_dir
from .store_locked_json import (
    atomic_write_bytes,
    canonical_digest,
    canonical_json,
    locked_file,
)

COST_QUOTA_LEDGER_SCHEMA = "cost-quota-ledger/1"
POLICY_FILENAME = "cost-quota-policy.json"
LEDGER_FILENAME = "cost-quota-ledger.json"


class CostQuotaLedgerCorruptError(ValueError):
    code = "cost_quota_ledger_corrupt"

    def __init__(self, message: str = "cost_quota_ledger_corrupt") -> None:
        super().__init__(message)


class CostQuotaLedgerLockError(OSError):
    code = "cost_quota_ledger_lock_failed"

    def __init__(self, message: str = "cost_quota_ledger_lock_failed") -> None:
        super().__init__(message)


def _lock_error() -> CostQuotaLedgerLockError:
    return CostQuotaLedgerLockError("cost_quota_ledger_lock_failed")


def _degraded_policy(source: str) -> dict:
    return {
        "loaded": False,
        "source": source,
        "policy": normalize_cost_quota_policy(None),
        "policy_digest": None,
        "path": None,
    }


def _load_policy_candidate(source: str, path: Path) -> dict:
    try:
        raw_text = path.read_text(encoding="utf-8")
        payload = json.loads(raw_text)
    except (OSError, UnicodeError, ValueError):
        return _degraded_policy("corrupt")
    if not isinstance(payload, Mapping):
        return _degraded_policy("corrupt")
    try:
        normalized = normalize_cost_quota_policy(payload)
    except CostQuotaPolicyError:
        return _degraded_policy("corrupt")
    return {
        "loaded": True,
        "source": source,
        "policy": normalized,
        "policy_digest": canonical_digest(normalized),
        "path": str(path),
    }


def load_cost_quota_policy_file(project_root: Path, *,
                                global_dir: Path | None = None) -> dict:
    """按项目运行时目录 -> 全局目录解析策略文件，缺失或损坏均安全降级。"""
    global_root = Path(global_dir) if global_dir is not None else Path.home() / ".synodx"
    try:
        project_path = resolve_project_runtime_dir(project_root) / POLICY_FILENAME
    except (OSError, ValueError):
        project_path = None
    candidates: list[tuple[str, Path]] = []
    if project_path is not None:
        candidates.append(("project_runtime", project_path))
    candidates.append(("global", global_root / POLICY_FILENAME))
    for source, path in candidates:
        try:
            exists = path.is_file()
        except OSError:
            exists = False
        if exists:
            return _load_policy_candidate(source, path)
    return _degraded_policy("missing")


def _empty_ledger() -> dict:
    return {"schema": COST_QUOTA_LEDGER_SCHEMA, "records": {}, "buckets": {}}


def _validate_ledger_payload(payload: object) -> dict:
    if not isinstance(payload, dict) or payload.get("schema") != COST_QUOTA_LEDGER_SCHEMA:
        raise CostQuotaLedgerCorruptError("cost_quota_ledger_invalid_schema")
    records = payload.get("records")
    buckets = payload.get("buckets")
    if not isinstance(records, dict) or not isinstance(buckets, dict):
        raise CostQuotaLedgerCorruptError("cost_quota_ledger_invalid_structure")
    return {
        "schema": COST_QUOTA_LEDGER_SCHEMA,
        "records": dict(records),
        "buckets": dict(buckets),
    }


def _load_ledger(path: Path) -> dict:
    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty_ledger()
    except (OSError, UnicodeError) as error:
        raise CostQuotaLedgerCorruptError("cost_quota_ledger_unreadable") from error
    try:
        payload = json.loads(raw_text)
    except ValueError as error:
        raise CostQuotaLedgerCorruptError("cost_quota_ledger_invalid_json") from error
    return _validate_ledger_payload(payload)


def _read_ledger_readonly(path: Path) -> tuple[bool, dict, bool]:
    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False, _empty_ledger(), False
    except (OSError, UnicodeError):
        return True, _empty_ledger(), True
    try:
        payload = json.loads(raw_text)
        ledger = _validate_ledger_payload(payload)
    except (ValueError, CostQuotaLedgerCorruptError):
        return True, _empty_ledger(), True
    return True, ledger, False


def _ledger_path(project_root: Path, ledger_path: Path | None) -> Path:
    if ledger_path is not None:
        return Path(ledger_path)
    return resolve_project_runtime_dir(project_root) / LEDGER_FILENAME


def _require_text(value: object, code: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CostQuotaPolicyError(code)
    return value


def _validate_record_inputs(*, pool: object, account_id: object, period_key: object,
                            dispatch_id: object, attempt_index: object,
                            delta: object, reset_at: object) -> tuple[str, str, str, str, int, float, int | None]:
    clean_pool = _require_text(pool, "quota_pool_invalid")
    clean_account = _require_text(account_id, "quota_account_invalid")
    clean_period = _require_text(period_key, "quota_period_key_invalid")
    clean_dispatch = _require_text(dispatch_id, "quota_dispatch_id_invalid")
    if isinstance(attempt_index, bool) or not isinstance(attempt_index, int) or attempt_index < 0:
        raise CostQuotaPolicyError("quota_attempt_index_invalid")
    if isinstance(delta, bool) or not isinstance(delta, (int, float)):
        raise CostQuotaPolicyError("quota_delta_invalid")
    if not math.isfinite(delta) or delta < 0:
        raise CostQuotaPolicyError("quota_delta_invalid")
    if reset_at is not None and (isinstance(reset_at, bool) or not isinstance(reset_at, int)):
        raise CostQuotaPolicyError("quota_reset_at_invalid")
    return clean_pool, clean_account, clean_period, clean_dispatch, attempt_index, float(delta), reset_at


def _bucket_entry(buckets: dict, pool: str, account_id: str,
                  period_key: str) -> dict | None:
    pool_map = buckets.get(pool)
    if pool_map is None:
        return None
    if not isinstance(pool_map, dict):
        raise CostQuotaLedgerCorruptError("cost_quota_ledger_invalid_buckets")
    account_map = pool_map.get(account_id)
    if account_map is None:
        return None
    if not isinstance(account_map, dict):
        raise CostQuotaLedgerCorruptError("cost_quota_ledger_invalid_buckets")
    bucket = account_map.get(period_key)
    if bucket is None:
        return None
    if not isinstance(bucket, dict):
        raise CostQuotaLedgerCorruptError("cost_quota_ledger_invalid_buckets")
    return bucket


def _ensure_bucket(buckets: dict, pool: str, account_id: str,
                   period_key: str) -> dict:
    pool_map = buckets.setdefault(pool, {})
    if not isinstance(pool_map, dict):
        raise CostQuotaLedgerCorruptError("cost_quota_ledger_invalid_buckets")
    account_map = pool_map.setdefault(account_id, {})
    if not isinstance(account_map, dict):
        raise CostQuotaLedgerCorruptError("cost_quota_ledger_invalid_buckets")
    bucket = account_map.setdefault(period_key, {"consumed": 0.0, "count": 0, "reset_at": None})
    if not isinstance(bucket, dict):
        raise CostQuotaLedgerCorruptError("cost_quota_ledger_invalid_buckets")
    return bucket


def _record_result(*, applied: bool, key: str, pool: str, account_id: str,
                   period_key: str, dispatch_id: str, attempt_index: int,
                   delta: float, consumed: float, reset_at: int | None) -> dict:
    return {
        "schema": COST_QUOTA_LEDGER_SCHEMA,
        "recorded": applied,
        "applied": applied,
        "duplicate": not applied,
        "key": key,
        "pool": pool,
        "account_id": account_id,
        "period_key": period_key,
        "dispatch_id": dispatch_id,
        "attempt_index": attempt_index,
        "delta": delta,
        "consumed": consumed,
        "reset_at": reset_at,
    }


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
