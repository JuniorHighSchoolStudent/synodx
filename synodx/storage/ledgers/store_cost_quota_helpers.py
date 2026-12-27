"""Extracted submodule ``store_cost_quota_helpers`` from ``store_cost_quota_ledger.py``."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from pathlib import Path
from synodx.policy.routing.cost_quota_policy import (
    CostQuotaPolicyError,
    normalize_cost_quota_policy,
)
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import canonical_digest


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
