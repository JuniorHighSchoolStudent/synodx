"""Task grouping, outcome classification, and mobile turn reconciliation (Layer 3)."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from synodx.storage.analytics.analytics_cost_markdown import percentile
from synodx.storage.analytics.analytics_pricing_catalog import _optional_str
from synodx.storage.analytics.analytics_record_filters import _ACTIVE_STATES, _AnalyticsHooks, _CANCELLED_ERROR_CODES, _CANCELLED_STATES, _FAILURE_STATES, _PENDING_ERROR_CODES, _PENDING_STATES, _SUCCESS_STATES, _record_is_cancelled, _record_source_kind
from synodx.storage.analytics.analytics_report_facts import _is_audit_role, _record_credit
from synodx.storage.analytics.analytics_timestamps import normalize_telemetry_timestamps


def _safe_int(value, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _record_duration_value(record: Mapping) -> float | None:
    value = record.get("duration_ms")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    if not math.isfinite(num) or num < 0:
        return None
    return num


def _record_cost_usd(record: Mapping) -> float | None:
    """Consume only validated existing estimates or recomputed effective costs."""
    from synodx.policy.routing.cost_quota_policy import resolve_effective_record_cost
    estimate = resolve_effective_record_cost(record)
    value = estimate.get("cost_usd")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    if not math.isfinite(num) or num < 0:
        return None
    return num


def _is_audit_record(record: Mapping) -> bool:
    """Identify any audit/advisory record regardless of verdict or outcome."""
    if _is_audit_role(record.get("role")):
        return True
    if record.get("advisory_only") is True:
        return True
    weight = record.get("voting_weight")
    if (isinstance(weight, (int, float)) and not isinstance(weight, bool)
            and weight == 0):
        return True
    purpose = _optional_str(record.get("purpose"))
    if purpose is not None and purpose.lower() == "audit":
        return True
    return _optional_str(record.get("audit_verdict")) is not None


def _record_is_audit(record: Mapping) -> bool:
    return _is_audit_record(record)


def _summarize_watched_exec_runs(records: list[dict]) -> dict:
    total = len(records)
    cancelled = sum(1 for record in records if _record_is_cancelled(record))
    succeeded = sum(
        1 for record in records
        if record.get("ok") and not _record_is_cancelled(record)
    )
    timed_out = sum(1 for record in records if record.get("timed_out"))
    durations = [
        duration for record in records
        if (duration := _record_duration_value(record)) is not None
    ]
    return {
        "total": total,
        "succeeded": succeeded,
        "failed": max(0, total - succeeded - cancelled),
        "timed_out": timed_out,
        "cancelled": cancelled,
        "p50_duration_ms": percentile(durations, 50.0),
    }


def _task_group_key(record: Mapping, idx: int) -> tuple:
    ident = record.get("turn_id") or record.get("dispatch_id") or f"anon:{idx}"
    return (_record_source_kind(record), ident)


def _task_sort_key(pair: tuple[int, Mapping]) -> tuple:
    idx, record = pair
    return (_safe_int(record.get("attempt_index"), 0),
            _safe_int(record.get("ts"), 0), idx)


def _task_duration_total(attempts: list[tuple[int, Mapping]]) -> float | None:
    durations = [
        duration for _idx, record in attempts
        if (duration := normalize_telemetry_timestamps(record)["duration_ms"]) is not None
    ]
    return sum(durations) if durations else None


def _task_audit_counts(records: list[dict]) -> tuple[int, int, int]:
    calls = succeeded = failed = 0
    for record in records:
        if not _record_is_audit(record):
            continue
        calls += 1
        if record.get("ok"):
            succeeded += 1
        else:
            failed += 1
    return calls, succeeded, failed


def _record_has_invalid_priced_estimate(record: Mapping, cost: float | None) -> bool:
    estimate = record.get("cost_estimate")
    if not isinstance(estimate, Mapping) or cost is not None:
        return False
    if estimate.get("cost_source") not in ("pricing_table", "public_prior_pricing"):
        return False
    value = estimate.get("cost_usd")
    return (not isinstance(value, bool)
            and isinstance(value, (int, float))
            and math.isfinite(float(value)) and float(value) >= 0)


def _known_free_share(records: list[dict]) -> tuple[int, int, float | None]:
    known = free = 0
    for record in records:
        credit = _record_credit(record)
        cost = _record_cost_usd(record)
        if _record_has_invalid_priced_estimate(record, cost):
            continue
        if credit is None and cost is None:
            continue
        known += 1
        if credit == 0.0 or cost == 0.0:
            free += 1
    share = round(free / known, 4) if known > 0 else None
    return free, known, share


def _reconcile_mobile_turn_terminal_impl(
    project_root, state_dir, turn_id, *,
    project_id: str | None = None,
    record_project_id: str | None = None,
    hooks: _AnalyticsHooks,
) -> str | None:
    if project_root is None:
        return None
    text = _optional_str(turn_id)
    if text is None:
        return None
    expected_pid = _optional_str(project_id)
    rec_pid = _optional_str(record_project_id)
    if expected_pid is not None and rec_pid is not None and expected_pid != rec_pid:
        return None
    getter = hooks.get_task_turn
    if not callable(getter):
        return None
    try:
        turn = getter(project_root, text, state_dir=state_dir, strict_corrupt=True)
    except Exception:
        return None
    if not isinstance(turn, Mapping):
        return None
    stored_tid = turn.get("turn_id")
    if not isinstance(stored_tid, str) or stored_tid.strip() != text:
        return None
    raw_turn_pid = turn.get("project_id")
    if raw_turn_pid is not None:
        turn_pid = raw_turn_pid.strip() if isinstance(raw_turn_pid, str) else ""
        if not turn_pid:
            return None
        owner_pid = expected_pid or rec_pid or hooks.resolve_telemetry_project_id(project_root)
        if owner_pid is not None and turn_pid != owner_pid:
            return None
    status = (_optional_str(turn.get("status")) or "").lower()
    if status in _CANCELLED_STATES:
        return "cancelled"
    if status == "completed":
        return "completed"
    if status in ("failed", "timed_out", "blocked"):
        return "failed"
    return None


def _record_state_tokens(record: Mapping) -> tuple[str | None, str | None]:
    sem = _optional_str(record.get("semantic_state"))
    status = _optional_str(record.get("status"))
    return (sem.lower() if sem else None, status.lower() if status else None)


def _exit_code_conflict(record: Mapping) -> bool:
    code = record.get("exit_code")
    if code is None:
        return False
    return isinstance(code, bool) or not isinstance(code, int) or code != 0


def _terminal_flag_mode(latest_records: Sequence[Mapping]) -> str:
    modes: set[str] = set()
    for rec in latest_records:
        raw = rec.get("task_terminal")
        if raw is True:
            modes.add("terminal")
        elif raw is False:
            modes.add("non_terminal")
        elif raw is None:
            modes.add("legacy")
        else:
            return "conflict"
    return next(iter(modes)) if len(modes) == 1 else "conflict"


def _is_verification_failure_record(record: Mapping, err: str) -> bool:
    if err != "verification_failed":
        return False
    status = _optional_str(record.get("status"))
    if status is not None and status.lower() in _SUCCESS_STATES:
        return False
    if "verification_ok" in record and record.get("verification_ok") is not False:
        return False
    decision = record.get("scheduling_decision")
    if (isinstance(decision, Mapping) and "verification_ok" in decision
            and decision.get("verification_ok") is not False):
        return False
    return True


def _classify_terminal_record(record: Mapping) -> str:
    ok_raw = record.get("ok")
    if ok_raw is not None and not isinstance(ok_raw, bool):
        return "unknown"
    cancelled_raw = record.get("cancelled")
    if cancelled_raw is not None and not isinstance(cancelled_raw, bool):
        return "unknown"
    timed_out_raw = record.get("timed_out")
    if timed_out_raw is not None and not isinstance(timed_out_raw, bool):
        return "unknown"
    paused_raw = record.get("paused_deferred")
    if paused_raw is True or (paused_raw is not None and not isinstance(paused_raw, bool)):
        return "unknown"
    sem, status = _record_state_tokens(record)
    err = (_optional_str(record.get("error_code")) or "").lower()
    non_terminal = _PENDING_STATES | _ACTIVE_STATES
    if sem in non_terminal or status in non_terminal or sem == "unknown" or status == "unknown":
        return "unknown"
    has_cancel = (
        cancelled_raw is True
        or sem in _CANCELLED_STATES
        or status in _CANCELLED_STATES
        or err in _CANCELLED_ERROR_CODES
    )
    has_success = sem in _SUCCESS_STATES or status in _SUCCESS_STATES
    has_fail = sem in _FAILURE_STATES or status in _FAILURE_STATES or timed_out_raw is True
    if has_cancel:
        if cancelled_raw is False or ok_raw is True or has_success or has_fail:
            return "unknown"
        return "cancelled"
    if ok_raw is True:
        if (has_fail or _exit_code_conflict(record) or bool(err)
                or (sem is not None and sem not in _SUCCESS_STATES)
                or (status is not None and status not in _SUCCESS_STATES)):
            return "unknown"
        return "succeeded"
    if ok_raw is False:
        if has_success and not _is_verification_failure_record(record, err):
            return "unknown"
        return "failed"
    if has_success and not has_fail and not _exit_code_conflict(record) and not err:
        return "succeeded"
    if has_fail and not has_success:
        return "failed"
    return "unknown"


def _classify_non_terminal_record(record: Mapping) -> str:
    ok_raw = record.get("ok")
    if ok_raw is not None and ok_raw is not False:
        return "conflict"
    cancelled_raw = record.get("cancelled")
    if cancelled_raw is not None and cancelled_raw is not False:
        return "conflict"
    timed_out_raw = record.get("timed_out")
    if timed_out_raw is not None and timed_out_raw is not False:
        return "conflict"
    if _exit_code_conflict(record):
        return "conflict"
    paused_raw = record.get("paused_deferred")
    if paused_raw is not None and not isinstance(paused_raw, bool):
        return "conflict"
    has_pending = paused_raw is True
    has_active = False
    for token in _record_state_tokens(record):
        if token is None:
            continue
        if token in _PENDING_STATES:
            has_pending = True
        elif token in _ACTIVE_STATES:
            has_active = True
        else:
            return "conflict"
    if has_pending and has_active:
        return "conflict"
    err = (_optional_str(record.get("error_code")) or "").lower()
    if err:
        if err in _CANCELLED_ERROR_CODES:
            return "conflict"
        if not (has_pending and err in _PENDING_ERROR_CODES):
            return "conflict"
    return "pending" if has_pending else "active_candidate"


def _check_activity_evidence(activity_check, latest: Mapping, now_ts: int | float) -> bool:
    if not callable(activity_check):
        return False
    try:
        return activity_check(dict(latest), now_ts) is True
    except Exception:
        return False


def _classify_task_group_impl(
    ordered: list[tuple[int, Mapping]], *,
    project_root=None, state_dir=None, project_id: str | None = None,
    activity_check=None, now_ts: int | float | None = None,
    hooks: _AnalyticsHooks,
) -> str:
    latest = ordered[-1][1]
    latest_attempt = _safe_int(latest.get("attempt_index"), 0)
    latest_records = [
        rec for _idx, rec in ordered
        if _safe_int(rec.get("attempt_index"), 0) == latest_attempt
    ]
    if _record_source_kind(latest) == "mobile_turn":
        rec_pids = {
            pid for rec in latest_records
            if (pid := _optional_str(rec.get("project_id"))) is not None
        }
        if len(rec_pids) <= 1:
            mobile_outcome = _reconcile_mobile_turn_terminal_impl(
                project_root, state_dir, latest.get("turn_id"),
                project_id=project_id,
                record_project_id=next(iter(rec_pids), None),
                hooks=hooks,
            )
            if mobile_outcome == "completed":
                return "succeeded"
            if mobile_outcome in ("failed", "cancelled"):
                return mobile_outcome
    mode = _terminal_flag_mode(latest_records)
    if mode == "conflict":
        return "unknown"
    if mode in ("terminal", "legacy"):
        outcomes = {_classify_terminal_record(rec) for rec in latest_records}
        if len(outcomes) != 1 or "unknown" in outcomes:
            return "unknown"
        return next(iter(outcomes))
    nt_states = {_classify_non_terminal_record(rec) for rec in latest_records}
    if "conflict" in nt_states or len(nt_states) != 1:
        return "unknown"
    if next(iter(nt_states)) == "pending":
        return "pending"
    return "in_progress" if _check_activity_evidence(activity_check, latest, now_ts) else "unknown"
