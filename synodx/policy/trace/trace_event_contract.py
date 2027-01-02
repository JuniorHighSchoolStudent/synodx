"""Layer 2: Canonical `trace-event/1` 22-field event envelope builder and fail-closed validator."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

TRACE_EVENT_SCHEMA = "trace-event/1"

TRACE_EVENT_KEYS = frozenset({
    "schema",
    "event_id",
    "seq",
    "ts_ms",
    "monotonic_ns",
    "project_id",
    "trace_id",
    "run_id",
    "task_id",
    "stage_id",
    "logical_operation_id",
    "attempt_ordinal",
    "attempt_id",
    "physical_call_id",
    "source_kind",
    "source_record_ref",
    "kind",
    "causal_parent_ids",
    "actor",
    "policy_digest",
    "code_anchor_commit",
    "payload",
})

TRACE_EVENT_KINDS = frozenset({
    "task.lifecycle",
    "context.compiled",
    "routing.decision",
    "probe.executed",
    "model.invocation",
    "tool.policy_decision",
    "sandbox.mutation_and_verify",
    "review.governance_action",
    "coordination.fence_and_handshake",
    "trajectory.annotation",
})

TRACE_SOURCE_KINDS = frozenset({
    "replay_seam",
    "dispatch_ledger",
    "plan_review_ledger",
    "handshake_ledger",
    "budget_ledger",
    "acp_transport",
    "watchdog_telemetry",
    "context_compiler",
    "lifecycle_exit",
    "manual_annotation",
    "legacy_fixture",
    "harness",
    "viewer_projection",
})

ACTOR_KEYS = frozenset({"role_slot", "pool", "model", "origin_family"})


class TraceEventContractError(ValueError):
    """Fail-closed contract violation for `trace-event/1` envelopes."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = str(code)
        super().__init__(message or self.code)


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_optional_str(value: Any) -> bool:
    return value is None or isinstance(value, str)


def _is_strict_int(value: Any) -> bool:
    return type(value) is int


def _is_optional_strict_int(value: Any) -> bool:
    return value is None or type(value) is int


def format_event_id(seq: int) -> str:
    if not _is_strict_int(seq) or seq < 1:
        raise TraceEventContractError("invalid_event_seq", f"seq must be int >= 1, got {seq!r}")
    return f"evt-{seq:08x}"


def normalize_actor(actor: Mapping[str, Any] | None) -> dict[str, str | None]:
    raw = actor if isinstance(actor, Mapping) else {}
    return {
        "role_slot": None if raw.get("role_slot") is None else str(raw.get("role_slot")),
        "pool": None if raw.get("pool") is None else str(raw.get("pool")),
        "model": None if raw.get("model") is None else str(raw.get("model")),
        "origin_family": None if raw.get("origin_family") is None else str(raw.get("origin_family")),
    }


def build_trace_event(
    *,
    seq: int,
    project_id: str,
    trace_id: str,
    run_id: str,
    logical_operation_id: str,
    kind: str,
    source_kind: str,
    policy_digest: str,
    payload: Mapping[str, Any],
    actor: Mapping[str, Any] | None = None,
    ts_ms: int | None = None,
    monotonic_ns: int | None = None,
    task_id: str | None = None,
    stage_id: str | None = None,
    attempt_ordinal: int = 1,
    attempt_id: str | None = None,
    physical_call_id: str | None = None,
    source_record_ref: str | None = None,
    causal_parent_ids: Sequence[str] = (),
    code_anchor_commit: str | None = None,
    event_id: str | None = None,
) -> dict[str, Any]:
    """Construct and validate a strict 22-field `trace-event/1` dictionary."""
    event = {
        "schema": TRACE_EVENT_SCHEMA,
        "event_id": event_id if event_id is not None else format_event_id(seq),
        "seq": seq,
        "ts_ms": ts_ms,
        "monotonic_ns": monotonic_ns,
        "project_id": project_id,
        "trace_id": trace_id,
        "run_id": run_id,
        "task_id": task_id,
        "stage_id": stage_id,
        "logical_operation_id": logical_operation_id,
        "attempt_ordinal": attempt_ordinal,
        "attempt_id": attempt_id,
        "physical_call_id": physical_call_id,
        "source_kind": source_kind,
        "source_record_ref": source_record_ref,
        "kind": kind,
        "causal_parent_ids": [str(item) for item in causal_parent_ids],
        "actor": normalize_actor(actor),
        "policy_digest": policy_digest,
        "code_anchor_commit": code_anchor_commit,
        "payload": dict(payload) if isinstance(payload, Mapping) else payload,
    }
    return validate_trace_event(event)


def _validate_actor(actor: Any) -> None:
    if not isinstance(actor, Mapping) or set(actor.keys()) != ACTOR_KEYS:
        raise TraceEventContractError("invalid_event_actor", "actor must contain exact 4 keys")
    for key, value in actor.items():
        if value is not None and not isinstance(value, str):
            raise TraceEventContractError("invalid_event_actor", f"actor.{key} must be str|None")


def validate_trace_event(event: Any, *, prev_seq: int | None = None) -> dict[str, Any]:
    """Fail-closed validation of exact 22 top-level fields and types for `trace-event/1`."""
    if not isinstance(event, Mapping):
        raise TraceEventContractError("invalid_event_type", "event must be a mapping")
    keys = set(event.keys())
    unknown = sorted(keys - TRACE_EVENT_KEYS)
    if unknown:
        raise TraceEventContractError("unknown_trace_event_fields", ",".join(unknown))
    missing = sorted(TRACE_EVENT_KEYS - keys)
    if missing:
        raise TraceEventContractError("missing_trace_event_fields", ",".join(missing))
    if event["schema"] != TRACE_EVENT_SCHEMA:
        raise TraceEventContractError("invalid_trace_event_schema", str(event["schema"]))
    for req_str in ("event_id", "project_id", "trace_id", "run_id", "logical_operation_id", "policy_digest"):
        if not _is_nonempty_str(event[req_str]):
            raise TraceEventContractError("invalid_required_string", req_str)
    for opt_str in ("task_id", "stage_id", "attempt_id", "physical_call_id", "source_record_ref", "code_anchor_commit"):
        if not _is_optional_str(event[opt_str]):
            raise TraceEventContractError("invalid_optional_string", opt_str)
    seq = event["seq"]
    if not _is_strict_int(seq) or seq < 1:
        raise TraceEventContractError("invalid_event_seq", str(seq))
    if prev_seq is not None and seq <= prev_seq:
        raise TraceEventContractError("non_monotonic_event_seq", f"{seq} <= {prev_seq}")
    if not _is_optional_strict_int(event["ts_ms"]) or not _is_optional_strict_int(event["monotonic_ns"]):
        raise TraceEventContractError("invalid_event_timestamp")
    ordinal = event["attempt_ordinal"]
    if not _is_strict_int(ordinal) or ordinal < 1:
        raise TraceEventContractError("invalid_attempt_ordinal", str(ordinal))
    if event["source_kind"] not in TRACE_SOURCE_KINDS:
        raise TraceEventContractError("invalid_source_kind", str(event["source_kind"]))
    if event["kind"] not in TRACE_EVENT_KINDS:
        raise TraceEventContractError("invalid_event_kind", str(event["kind"]))
    parents = event["causal_parent_ids"]
    if not isinstance(parents, list) or any(not _is_nonempty_str(item) for item in parents):
        raise TraceEventContractError("invalid_causal_parent_ids")
    _validate_actor(event["actor"])
    if not isinstance(event["payload"], Mapping):
        raise TraceEventContractError("invalid_event_payload")
    return dict(event)


def validate_trace_stream(events: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Validate an ordered event stream, detecting seq gaps and contract errors."""
    violations: list[dict[str, Any]] = []
    missing_ranges: list[list[int]] = []
    prev_seq: int | None = None
    first_seq: int | None = None
    last_seq: int | None = None
    for idx, item in enumerate(events):
        try:
            validated = validate_trace_event(item, prev_seq=prev_seq)
        except TraceEventContractError as exc:
            violations.append({"index": idx, "code": exc.code, "message": str(exc)})
            continue
        seq = validated["seq"]
        if first_seq is None:
            first_seq = seq
            if seq > 1:
                missing_ranges.append([1, seq - 1])
        elif prev_seq is not None and seq > prev_seq + 1:
            missing_ranges.append([prev_seq + 1, seq - 1])
        prev_seq = seq
        last_seq = seq
    return {
        "ok": not violations and not missing_ranges,
        "count": len(events),
        "first_seq": first_seq,
        "last_seq": last_seq,
        "missing_ranges": missing_ranges,
        "violations": violations,
    }
