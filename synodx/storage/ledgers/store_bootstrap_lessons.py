"""Layer 3: 自举经验账本兼容门面（薄重导出）。

实现已按职责迁入 :mod:`synodx.storage.ledgers.bootstrap_ledger_io`、
:mod:`synodx.storage.ledgers.bootstrap_lesson_records`、
:mod:`synodx.storage.ledgers.bootstrap_holdout_bindings` 与
:mod:`synodx.storage.ledgers.bootstrap_l2_trials`；本模块仅显式重导出基线符号，
保持既有调用方 ``is`` 同一性与唯一锁单例。
"""

from __future__ import annotations

from synodx.storage.ledgers.bootstrap_holdout_bindings import _extract_effective_cost, _extract_pass_rate, _promote_or_bind_lesson, _validate_candidate_binding_fields, _validate_eval_record, _validate_promoted_cost, _validate_promoted_evidence, _validate_promotion_binding, bind_lesson_candidate, check_and_record_holdout_eval
from synodx.storage.ledgers.bootstrap_l2_trials import _trial_expired, _trial_summary, get_active_l2_trial, get_bootstrap_summary, reserve_l2_trial_slot, settle_l2_trial_slot, start_l2_trial, stop_or_rollback_l2_trial
from synodx.storage.ledgers.bootstrap_ledger_io import BOOTSTRAP_LESSON_STORE_SCHEMA, _BUDGET_EPSILON, _EVAL_DIGEST_FIELDS, _HEX64_RE, _LEDGER_FILENAME, _REQUIRED_TRIAL_FIELDS, _WRITE_GUARD, BootstrapLedgerCorruptError, BootstrapLedgerLockError, _coerce_ledger, _empty_ledger, _ledger_lock, _now, _pending, _require_finite, _require_ledger_int, _require_ledger_number, _require_text, _save_ledger, _validate_ledger_shape, _validate_trial_shape, _write_lock, bootstrap_ledger_path, read_bootstrap_ledger
from synodx.storage.ledgers.bootstrap_lesson_records import append_observations, list_lessons, mark_evidence_consumed, transition_lesson_state, upsert_lesson

__all__ = (
    "BOOTSTRAP_LESSON_STORE_SCHEMA",
    "_LEDGER_FILENAME",
    "BootstrapLedgerCorruptError",
    "BootstrapLedgerLockError",
    "bootstrap_ledger_path",
    "_empty_ledger",
    "_HEX64_RE",
    "_WRITE_GUARD",
    "_BUDGET_EPSILON",
    "_EVAL_DIGEST_FIELDS",
    "_REQUIRED_TRIAL_FIELDS",
    "_coerce_ledger",
    "_require_ledger_number",
    "_require_ledger_int",
    "_validate_trial_shape",
    "_validate_ledger_shape",
    "read_bootstrap_ledger",
    "_ledger_lock",
    "_write_lock",
    "_save_ledger",
    "_now",
    "_pending",
    "_require_text",
    "_require_finite",
    "append_observations",
    "mark_evidence_consumed",
    "upsert_lesson",
    "transition_lesson_state",
    "list_lessons",
    "_extract_pass_rate",
    "_extract_effective_cost",
    "_validate_promoted_cost",
    "_validate_promoted_evidence",
    "_validate_eval_record",
    "_validate_promotion_binding",
    "_validate_candidate_binding_fields",
    "bind_lesson_candidate",
    "_promote_or_bind_lesson",
    "check_and_record_holdout_eval",
    "start_l2_trial",
    "get_active_l2_trial",
    "_trial_expired",
    "reserve_l2_trial_slot",
    "settle_l2_trial_slot",
    "stop_or_rollback_l2_trial",
    "_trial_summary",
    "get_bootstrap_summary",
)
