"""Layer 3: 自举经验账本 I/O、锁单例与形状校验（fail-closed）。

进程内锁 :data:`_WRITE_GUARD` 与跨进程文件锁 :func:`_ledger_lock` 的唯一权威定义；
只读接口零创建，损坏账本 fail-closed。
"""

from __future__ import annotations

import contextlib
import copy
import json
import math
import re
import threading
import time
from decimal import Decimal
from pathlib import Path

from synodx.policy.lifecycle.bootstrap_eval_policy import LEDGER_SCHEMA, TRIAL_STATUSES, BootstrapPolicyError
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import atomic_write_json, locked_file

BOOTSTRAP_LESSON_STORE_SCHEMA = "bootstrap-lesson-store/1"
_LEDGER_FILENAME = "bootstrap-eval-ledger.json"


class BootstrapLedgerCorruptError(ValueError):
    """账本文件不可解析或结构非法（fail-closed）。"""

    code = "bootstrap_ledger_corrupt"

    def __init__(self, message: str = "bootstrap_ledger_corrupt"):
        super().__init__(message or self.code)


class BootstrapLedgerLockError(OSError):
    """账本目录锁打开或加锁失败。"""

    code = "bootstrap_ledger_lock_failed"

    def __init__(self, message: str = "bootstrap_ledger_lock_failed"):
        super().__init__(message or self.code)


def bootstrap_ledger_path(project_root) -> Path:
    return resolve_project_runtime_dir(project_root) / _LEDGER_FILENAME


def _empty_ledger() -> dict:
    return {
        "schema": LEDGER_SCHEMA,
        "seen_event_ids": [],
        "observations": [],
        "lessons": {},
        "holdout_evals": [],
        "used_improver_receipts": {},
        "trials": {},
        "active_trial_id": None,
        "ingested_evidence_digest": None,
        "consumed_evidence_digest": None,
    }


from synodx.runtime.io_primitives import HEX64_ANY_RE as _HEX64_RE
_WRITE_GUARD = threading.RLock()
_BUDGET_EPSILON = Decimal("1e-12")
_EVAL_DIGEST_FIELDS = (
    "improver_receipt_sha256", "improver_output_sha256", "candidate_digest",
    "evaluator_receipt_sha256", "evaluator_output_sha256", "result_digest",
    "holdout_digest",
)
_REQUIRED_TRIAL_FIELDS = (
    "trial_id", "status", "budget_cap", "max_cost_per_sample",
    "max_tokens_per_sample", "max_samples", "ttl_seconds", "started_at",
    "samples_used", "reserved_samples", "budget_used", "reserved_budget",
    "regressions", "stop_on_regression", "active_reservations",
    "baseline_snapshot",
)


def _coerce_ledger(payload: object) -> dict:
    if not isinstance(payload, dict) or payload.get("schema") != LEDGER_SCHEMA:
        raise BootstrapLedgerCorruptError("bootstrap_ledger_invalid_schema")
    _validate_ledger_shape(payload)
    return {key: copy.deepcopy(payload[key]) for key in _empty_ledger()}


def _require_ledger_number(value: object, field: str, *,
                          positive: bool = False,
                          non_negative: bool = False) -> float:
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not math.isfinite(float(value))):
        raise BootstrapLedgerCorruptError(f"bootstrap_ledger_invalid_{field}")
    number = float(value)
    if positive and number <= 0:
        raise BootstrapLedgerCorruptError(f"bootstrap_ledger_invalid_{field}")
    if non_negative and number < 0:
        raise BootstrapLedgerCorruptError(f"bootstrap_ledger_invalid_{field}")
    return number


def _require_ledger_int(value: object, field: str, *, minimum: int = 0) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise BootstrapLedgerCorruptError(f"bootstrap_ledger_invalid_{field}")
    return value


def _validate_trial_shape(trial_key: str, trial: dict) -> None:
    for field in _REQUIRED_TRIAL_FIELDS:
        if field not in trial:
            raise BootstrapLedgerCorruptError(
                f"bootstrap_ledger_trial_missing_{field}")
    trial_id = trial["trial_id"]
    if not isinstance(trial_id, str) or not trial_id.strip() or trial_id != trial_key:
        raise BootstrapLedgerCorruptError("bootstrap_ledger_invalid_trial_id")
    if trial["status"] not in TRIAL_STATUSES:
        raise BootstrapLedgerCorruptError("bootstrap_ledger_invalid_trial_status")
    budget_cap = _require_ledger_number(
        trial["budget_cap"], "budget_cap", positive=True)
    max_cost = _require_ledger_number(
        trial["max_cost_per_sample"], "max_cost_per_sample", positive=True)
    if Decimal(str(max_cost)) > Decimal(str(budget_cap)):
        raise BootstrapLedgerCorruptError("bootstrap_ledger_invalid_max_cost_per_sample")
    _require_ledger_int(trial["max_tokens_per_sample"],
                        "max_tokens_per_sample", minimum=1)
    _require_ledger_int(trial["max_samples"], "max_samples", minimum=1)
    _require_ledger_number(trial["ttl_seconds"], "ttl_seconds", positive=True)
    _require_ledger_number(trial["started_at"], "started_at")
    reserved_samples = _require_ledger_int(
        trial["reserved_samples"], "reserved_samples", minimum=0)
    _require_ledger_int(trial["samples_used"], "samples_used", minimum=0)
    _require_ledger_number(trial["budget_used"], "budget_used", non_negative=True)
    reserved_budget = _require_ledger_number(
        trial["reserved_budget"], "reserved_budget", non_negative=True)
    _require_ledger_int(trial["regressions"], "regressions", minimum=0)
    if trial["stop_on_regression"] is not True:
        raise BootstrapLedgerCorruptError(
            "bootstrap_ledger_invalid_stop_on_regression")
    reservations = trial["active_reservations"]
    if not isinstance(reservations, dict):
        raise BootstrapLedgerCorruptError(
            "bootstrap_ledger_invalid_active_reservations")
    if len(reservations) != reserved_samples:
        raise BootstrapLedgerCorruptError("bootstrap_ledger_reservations_mismatch")
    if not isinstance(trial["baseline_snapshot"], dict):
        raise BootstrapLedgerCorruptError("bootstrap_ledger_invalid_baseline_snapshot")
    reserved_total = Decimal(0)
    for reservation_id, entry in reservations.items():
        if not isinstance(reservation_id, str) or not reservation_id:
            raise BootstrapLedgerCorruptError(
                "bootstrap_ledger_invalid_active_reservations")
        if not isinstance(entry, dict) or "reserved_cost" not in entry:
            raise BootstrapLedgerCorruptError(
                "bootstrap_ledger_invalid_active_reservations")
        cost = _require_ledger_number(
            entry["reserved_cost"], "reserved_cost", positive=True)
        reserved_total += Decimal(str(cost))
    if abs(reserved_total - Decimal(str(reserved_budget))) > _BUDGET_EPSILON:
        raise BootstrapLedgerCorruptError("bootstrap_ledger_reserved_budget_mismatch")


def _validate_ledger_shape(ledger: dict) -> None:
    if not isinstance(ledger, dict) or ledger.get("schema") != LEDGER_SCHEMA:
        raise BootstrapLedgerCorruptError("bootstrap_ledger_invalid_schema")
    for field in _empty_ledger():
        if field not in ledger:
            raise BootstrapLedgerCorruptError(f"bootstrap_ledger_missing_{field}")
    list_fields = ("seen_event_ids", "observations", "holdout_evals")
    dict_fields = ("lessons", "used_improver_receipts", "trials")
    for field in list_fields:
        if not isinstance(ledger[field], list):
            raise BootstrapLedgerCorruptError(f"bootstrap_ledger_invalid_{field}")
    for field in dict_fields:
        if not isinstance(ledger[field], dict):
            raise BootstrapLedgerCorruptError(f"bootstrap_ledger_invalid_{field}")
    if any(not isinstance(item, str) for item in ledger["seen_event_ids"]):
        raise BootstrapLedgerCorruptError("bootstrap_ledger_invalid_seen_event_ids")
    if any(not isinstance(item, dict) for item in ledger["observations"]):
        raise BootstrapLedgerCorruptError("bootstrap_ledger_invalid_observations")
    if any(not isinstance(item, dict) for item in ledger["holdout_evals"]):
        raise BootstrapLedgerCorruptError("bootstrap_ledger_invalid_holdout_evals")
    for field in ("lessons", "trials", "used_improver_receipts"):
        if any(not isinstance(value, dict) for value in ledger[field].values()):
            raise BootstrapLedgerCorruptError(f"bootstrap_ledger_invalid_{field}")
    active = ledger.get("active_trial_id")
    if active is not None and not isinstance(active, str):
        raise BootstrapLedgerCorruptError("bootstrap_ledger_invalid_active_trial_id")
    for field in ("ingested_evidence_digest", "consumed_evidence_digest"):
        value = ledger.get(field)
        if value is not None and not isinstance(value, str):
            raise BootstrapLedgerCorruptError(f"bootstrap_ledger_invalid_{field}")
    for trial_key, trial in ledger["trials"].items():
        if not isinstance(trial_key, str) or not trial_key:
            raise BootstrapLedgerCorruptError("bootstrap_ledger_invalid_trials")
        _validate_trial_shape(trial_key, trial)


def read_bootstrap_ledger(project_root) -> dict:
    """只读读取账本；不存在返回空结构且绝不创建文件或锁。"""
    path = bootstrap_ledger_path(project_root)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty_ledger()
    except (OSError, UnicodeError) as error:
        raise BootstrapLedgerCorruptError("bootstrap_ledger_unreadable") from error
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as error:
        raise BootstrapLedgerCorruptError("bootstrap_ledger_invalid_json") from error
    return _coerce_ledger(payload)


def _ledger_lock(path: Path):
    return locked_file(path, lock_error_factory=lambda: BootstrapLedgerLockError())


@contextlib.contextmanager
def _write_lock(project_root):
    path = bootstrap_ledger_path(project_root)
    with _WRITE_GUARD:
        read_bootstrap_ledger(project_root)
        with _ledger_lock(path):
            yield


def _save_ledger(project_root, ledger: dict) -> None:
    _validate_ledger_shape(ledger)
    atomic_write_json(bootstrap_ledger_path(project_root), ledger)


def _now(now_ts) -> float | int:
    return round(time.time(), 3) if now_ts is None else now_ts


def _pending(ledger: dict) -> bool:
    ingested = ledger.get("ingested_evidence_digest")
    consumed = ledger.get("consumed_evidence_digest")
    return ingested is not None and ingested != consumed


def _require_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BootstrapPolicyError(f"invalid_{field}")
    return value.strip()


def _require_finite(value: object, code: str, *, positive: bool = False,
                    non_negative: bool = False) -> float:
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not math.isfinite(float(value))):
        raise BootstrapPolicyError(code)
    number = float(value)
    if positive and number <= 0:
        raise BootstrapPolicyError(code)
    if non_negative and number < 0:
        raise BootstrapPolicyError(code)
    return number
