"""Layer 2: Pure deterministic rules for dispatch-supervision events (no I/O)."""

from __future__ import annotations

import math
from collections.abc import Mapping

STATUS_CLEAR = "clear"
STATUS_SUSPECT = "suspect"
STATUS_HOLD = "hold"
STATUS_UNKNOWN = "unknown"

EVENT_KIND_READY = "ready"
EVENT_KIND_RESULT = "result"
EVENT_KINDS = frozenset({EVENT_KIND_READY, EVENT_KIND_RESULT})

NO_LEGITIMATE_WAIT = "none"
LEGITIMATE_WAIT_REASONS = frozenset({
    "authorization",
    "dependency",
    "capacity",
})

UNKNOWN_MODEL_SENTINELS = frozenset({
    "unknown", "unresolved", "unavailable", "none", "null", "n/a",
})

REASON_EVENT_NOT_MAPPING = "event_not_mapping"
REASON_MISSING_REQUIRED_FIELD = "missing_required_field"
REASON_INVALID_FIELD_TYPE = "invalid_field_type"
REASON_INVALID_FIELD_VALUE = "invalid_field_value"
REASON_UNKNOWN_EVENT_KIND = "unknown_event_kind"
REASON_UNKNOWN_WAIT_REASON = "unknown_legitimate_wait_reason"
REASON_INVALID_TIMESTAMP_RANGE = "invalid_timestamp_range"
REASON_INVALID_DEADLINE = "invalid_deadline"
REASON_UNKNOWN_MODEL = "unknown_model_identity"
REASON_BUDGET_STATE_UNKNOWN = "budget_state_unknown"
REASON_RESULT_WITHOUT_DISPATCH = "result_without_dispatch"
REASON_MODEL_MISMATCH = "model_mismatch"
REASON_DUPLICATE_DISPATCH = "duplicate_dispatch"
REASON_BUDGET_EXHAUSTED = "budget_exhausted"
REASON_STOP_NOT_PROVEN = "qualified_stop_not_proven"
REASON_EXECUTION_FAILED = "execution_failed"
REASON_RESULT_UNVERIFIED = "result_unverified"
REASON_OVERDUE_NOT_DISPATCHED = "dispatch_overdue_not_dispatched"
REASON_FREE_CANDIDATE_SKIPPED = "free_candidate_skipped_unexplained"

HOLD_REASONS = frozenset({
    REASON_MODEL_MISMATCH,
    REASON_DUPLICATE_DISPATCH,
    REASON_BUDGET_EXHAUSTED,
    REASON_STOP_NOT_PROVEN,
    REASON_EXECUTION_FAILED,
    REASON_RESULT_UNVERIFIED,
})
SUSPECT_REASONS = frozenset({
    REASON_OVERDUE_NOT_DISPATCHED,
    REASON_FREE_CANDIDATE_SKIPPED,
})
UNKNOWN_REASONS = frozenset({
    REASON_EVENT_NOT_MAPPING,
    REASON_MISSING_REQUIRED_FIELD,
    REASON_INVALID_FIELD_TYPE,
    REASON_INVALID_FIELD_VALUE,
    REASON_UNKNOWN_EVENT_KIND,
    REASON_UNKNOWN_WAIT_REASON,
    REASON_INVALID_TIMESTAMP_RANGE,
    REASON_INVALID_DEADLINE,
    REASON_UNKNOWN_MODEL,
    REASON_BUDGET_STATE_UNKNOWN,
    REASON_RESULT_WITHOUT_DISPATCH,
})

_MISSING = object()


def _add(bucket: list[str], reason: str) -> None:
    if reason not in bucket:
        bucket.append(reason)


def _is_strict_bool(value: object) -> bool:
    return type(value) is bool


def _is_finite_number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _is_nonempty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _required_bool(event: Mapping, key: str, unknown: list[str]) -> bool | None:
    if key not in event:
        _add(unknown, REASON_MISSING_REQUIRED_FIELD)
        return None
    value = event[key]
    if not _is_strict_bool(value):
        _add(unknown, REASON_INVALID_FIELD_TYPE)
        return None
    return value


def _required_number(event: Mapping, key: str, unknown: list[str]) -> float | int | None:
    if key not in event:
        _add(unknown, REASON_MISSING_REQUIRED_FIELD)
        return None
    value = event[key]
    if not _is_finite_number(value):
        _add(unknown, REASON_INVALID_FIELD_TYPE)
        return None
    return value


def _model_identity(event: Mapping, key: str, unknown: list[str]) -> str | None:
    if key not in event:
        _add(unknown, REASON_MISSING_REQUIRED_FIELD)
        return None
    value = event[key]
    if not isinstance(value, str):
        _add(unknown, REASON_INVALID_FIELD_TYPE)
        return None
    normalized = value.strip()
    if not normalized or normalized.lower() in UNKNOWN_MODEL_SENTINELS:
        _add(unknown, REASON_UNKNOWN_MODEL)
        return None
    return normalized


def _check_common_fields(
    event: Mapping, hold: list[str], suspect: list[str], unknown: list[str],
) -> tuple[str | None, bool | None]:
    raw_kind = event.get("kind", _MISSING)
    kind: str | None = None
    if raw_kind is _MISSING:
        _add(unknown, REASON_MISSING_REQUIRED_FIELD)
    elif not isinstance(raw_kind, str) or raw_kind not in EVENT_KINDS:
        _add(unknown, REASON_UNKNOWN_EVENT_KIND)
    else:
        kind = raw_kind

    if "event_id" not in event:
        _add(unknown, REASON_MISSING_REQUIRED_FIELD)
    elif not _is_nonempty_string(event["event_id"]):
        _add(unknown, REASON_INVALID_FIELD_VALUE)

    _required_number(event, "now", unknown)
    dispatched = _required_bool(event, "dispatched", unknown)

    duplicate = _required_bool(event, "duplicate", unknown)
    if duplicate is True:
        _add(hold, REASON_DUPLICATE_DISPATCH)

    if "budget_exhausted" not in event:
        _add(unknown, REASON_MISSING_REQUIRED_FIELD)
        _add(unknown, REASON_BUDGET_STATE_UNKNOWN)
    else:
        budget = event["budget_exhausted"]
        if not _is_strict_bool(budget):
            _add(unknown, REASON_BUDGET_STATE_UNKNOWN)
        elif budget is True:
            _add(hold, REASON_BUDGET_EXHAUSTED)

    free_skipped = _required_bool(event, "free_skipped_unexplained", unknown)
    if free_skipped is True:
        _add(suspect, REASON_FREE_CANDIDATE_SKIPPED)
    return kind, dispatched


def _check_ready_event(
    event: Mapping, dispatched: bool | None, suspect: list[str], unknown: list[str],
) -> None:
    ready_since = _required_number(event, "ready_since", unknown)
    deadline_sec = _required_number(event, "deadline_sec", unknown)
    now_value = event.get("now")
    now = now_value if _is_finite_number(now_value) else None

    wait_state: bool | None = None
    if "legitimate_wait" not in event:
        _add(unknown, REASON_MISSING_REQUIRED_FIELD)
    else:
        raw_wait = event["legitimate_wait"]
        if raw_wait is None or (isinstance(raw_wait, str) and not raw_wait.strip()):
            wait_state = False
        elif isinstance(raw_wait, str):
            normalized_wait = raw_wait.strip()
            if normalized_wait == NO_LEGITIMATE_WAIT:
                wait_state = False
            elif normalized_wait in LEGITIMATE_WAIT_REASONS:
                wait_state = True
            else:
                _add(unknown, REASON_UNKNOWN_WAIT_REASON)
        else:
            _add(unknown, REASON_INVALID_FIELD_TYPE)

    if deadline_sec is not None and deadline_sec < 0:
        _add(unknown, REASON_INVALID_DEADLINE)
        return
    if ready_since is None or deadline_sec is None or now is None:
        return
    if now < ready_since:
        _add(unknown, REASON_INVALID_TIMESTAMP_RANGE)
        return
    if dispatched is False and wait_state is False and now >= ready_since + deadline_sec:
        _add(suspect, REASON_OVERDUE_NOT_DISPATCHED)


def _check_result_event(
    event: Mapping, dispatched: bool | None, hold: list[str], unknown: list[str],
) -> None:
    expected = _model_identity(event, "expected_model", unknown)
    actual = _model_identity(event, "actual_model", unknown)
    if expected is not None and actual is not None and expected != actual:
        _add(hold, REASON_MODEL_MISMATCH)

    checks = (
        ("qualified_stop_proven", REASON_STOP_NOT_PROVEN),
        ("execution_ok", REASON_EXECUTION_FAILED),
        ("verified", REASON_RESULT_UNVERIFIED),
    )
    for key, reason in checks:
        value = _required_bool(event, key, unknown)
        if value is False:
            _add(hold, reason)

    if dispatched is False:
        _add(unknown, REASON_RESULT_WITHOUT_DISPATCH)


def evaluate_dispatch(event: Mapping) -> dict:
    """Evaluate a frozen system-generated dispatch supervision event.

    The function is pure: it never reads files or the network and never echoes
    arbitrary event text. Explicit violations take precedence as ``hold``;
    otherwise unresolved or missing inputs yield ``unknown``, definite
    anomalies yield ``suspect``, and only fully verified events are ``clear``.
    """
    if not isinstance(event, Mapping):
        return {"status": STATUS_UNKNOWN, "reasons": [REASON_EVENT_NOT_MAPPING]}

    hold: list[str] = []
    suspect: list[str] = []
    unknown: list[str] = []
    kind, dispatched = _check_common_fields(event, hold, suspect, unknown)
    if kind == EVENT_KIND_READY:
        _check_ready_event(event, dispatched, suspect, unknown)
    elif kind == EVENT_KIND_RESULT:
        _check_result_event(event, dispatched, hold, unknown)

    if hold:
        return {"status": STATUS_HOLD, "reasons": hold + unknown + suspect}
    if unknown:
        return {"status": STATUS_UNKNOWN, "reasons": unknown + suspect}
    if suspect:
        return {"status": STATUS_SUSPECT, "reasons": suspect}
    return {"status": STATUS_CLEAR, "reasons": []}


_PLUGIN_ID = "dispatch_supervision"
_POLICY_KEYS = frozenset({"enabled", "mode", "max_calls", "max_credit_multiplier", "allow_paid"})
_DEFAULTS = {"enabled": False, "mode": "rules_only", "max_calls": 0, "max_credit_multiplier": 1.0, "allow_paid": False}
_MODES = frozenset({"rules_only", "s3_then_s2", "s2"})


def resolve_supervision_policy(effective) -> dict | None:
    """Parse the whitelist policy from effective plugin_configs; None means invalid."""
    cfgs = effective.get("plugin_configs") if isinstance(effective, Mapping) else None
    raw = cfgs.get(_PLUGIN_ID) if isinstance(cfgs, Mapping) else None
    if raw is None:
        return dict(_DEFAULTS)
    if not isinstance(raw, Mapping) or set(raw) - _POLICY_KEYS:
        return None
    enabled, paid = raw.get("enabled", False), raw.get("allow_paid", False)
    mode, max_calls = raw.get("mode", "rules_only"), raw.get("max_calls", 0)
    multiplier = raw.get("max_credit_multiplier", 1.0)
    if (type(enabled) is not bool or type(paid) is not bool
            or not isinstance(mode, str) or mode not in _MODES
            or type(max_calls) is not int or max_calls < 0
            or type(multiplier) not in (int, float) or not math.isfinite(multiplier)
            or multiplier <= 0):
        return None
    return {"enabled": enabled, "mode": mode, "max_calls": max_calls,
            "max_credit_multiplier": multiplier, "allow_paid": paid}


def _text_or(value, default=None):
    return value.strip() if isinstance(value, str) and value.strip() else default


_LEGITIMATE_FREE_SKIP_REASONS = frozenset({
    "tier_mismatch", "pool_disabled", "pool_gate_blocked", "role_not_allowed",
    "cooldown_active", "quota_exhausted", "free_trial_circuit_open",
    "denylisted", "unavailable", "family_conflict", "model_excluded",
    "role_binding_excluded", "capability_mismatch", "unsupported",
})
_UNEXPLAINED_FREE_SKIP_REASONS = frozenset({
    "probe_budget_deferred", "unprobed_or_expired", "quota_evidence_missing",
})
_NON_EXECUTION_ROLE_PREFIXES = ("REVIEW", "SUP", "ADVISORY", "PLAN", "MONITOR")


def _finite_nonneg_float(value) -> float | None:
    if type(value) not in (int, float):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return float(value)


def _free_skip_reason_tokens(entry: Mapping) -> set[str]:
    tokens: set[str] = set()
    raw_reason = entry.get("reason")
    values = [raw_reason] if isinstance(raw_reason, str) else []
    raw_reasons = entry.get("reasons")
    if isinstance(raw_reasons, (list, tuple)):
        values.extend(item for item in raw_reasons if isinstance(item, str))
    for value in values:
        tokens.update(value.strip().lower().split())
    return tokens


def _is_non_execution_candidate(entry: Mapping) -> bool:
    channel = entry.get("channel")
    if isinstance(channel, str) and channel.strip().lower() == "audit":
        return True
    role = entry.get("role")
    return (isinstance(role, str)
            and role.strip().upper().startswith(_NON_EXECUTION_ROLE_PREFIXES))


def _has_unexplained_free_skip(rec: Mapping) -> bool:
    seats = rec.get("seats") if isinstance(rec.get("seats"), Mapping) else {}
    rows = seats.get("execution")
    if not (isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], Mapping)):
        return False
    multiplier = _finite_nonneg_float(rows[0].get("credit_multiplier"))
    if multiplier is None or multiplier <= 0.0:
        return False
    diagnostics = rec.get("selection_diagnostics")
    diagnostics = diagnostics if isinstance(diagnostics, Mapping) else {}
    candidates: list[Mapping] = []
    for source in (diagnostics.get("filtered_out"), diagnostics.get("skipped"), rec.get("skipped")):
        if isinstance(source, (list, tuple)):
            candidates.extend(item for item in source if isinstance(item, Mapping))
    for entry in candidates:
        if _is_non_execution_candidate(entry):
            continue
        if _finite_nonneg_float(entry.get("credit_multiplier")) != 0.0:
            continue
        tokens = _free_skip_reason_tokens(entry)
        if tokens & _LEGITIMATE_FREE_SKIP_REASONS:
            continue
        if not tokens or tokens & _UNEXPLAINED_FREE_SKIP_REASONS:
            return True
    return False


def receipt_facts(receipt, code) -> dict:
    rec = receipt if isinstance(receipt, Mapping) else {}
    execution = rec.get("execution") if isinstance(rec.get("execution"), Mapping) else {}
    seats = rec.get("seats") if isinstance(rec.get("seats"), Mapping) else {}
    rows = seats.get("execution")
    first = rows[0] if isinstance(rows, list) and len(rows) == 1 else None
    expected = None
    if isinstance(first, Mapping):
        expected = first.get("model") or first.get("model_id") or first.get("resolved_model")
    expected = _text_or(expected) or _text_or(execution.get("expected_model_id"))
    verification = rec.get("verification") if isinstance(rec.get("verification"), Mapping) else {}
    observed, exit_code = execution.get("observed_model_id"), execution.get("exit_code")
    status = rec.get("status")
    return {
        "dispatched": status == "dispatched", "dispatch_id": _text_or(rec.get("dispatch_id")),
        "expected_model": expected or "unknown", "actual_model": _text_or(observed) or "unknown",
        "qualified_stop_proven": execution.get("qualified_stop_proven") is True,
        "execution_ok": (code == 0 and status == "dispatched" and type(exit_code) is int
                         and exit_code == 0 and execution.get("semantic_state") == "ok"),
        "verified": (verification.get("status") == "passed" and type(verification.get("exit_code")) is int
                     and verification.get("exit_code") == 0),
        "duplicate": rec.get("duplicate") is True,
        "budget_exhausted": rec.get("budget_exhausted") is True or execution.get("budget_exhausted") is True,
        "free_skipped_unexplained": (rec.get("free_skipped_unexplained") is True
                                     or execution.get("free_skipped_unexplained") is True
                                     or _has_unexplained_free_skip(rec))}
