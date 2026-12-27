"""Layer 2: pure Chrome tracing timeline protocol and visibility helpers (stdlib only)."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence

TRACE_TIMELINE_SCHEMA = "synodx-trace-timeline/1"
_COST_ESTIMATE_SCHEMA = "cost-estimate/1"
CHROME_TRACE_FORMAT = "chrome-trace-event/1"
TRACE_SPAN_STATUSES = frozenset({
    "running", "ok", "failed", "timed_out", "cancelled", "awaiting_approval",
    "blocked", "unknown", "not_started", "stale", "not_applicable",
    "skipped_by_policy", "paused",
})
TERMINAL_TRACE_STATUSES = frozenset({
    "ok", "failed", "timed_out", "cancelled", "blocked", "not_applicable",
    "skipped_by_policy",
})
TRACE_SOURCE_KINDS = frozenset({
    "cli_dispatch", "watched_exec", "mobile_turn", "session_ledger",
    "plan_review", "project_stage", "trellis_spec",
})
_SPAN_IDENTITY_METADATA_FIELDS = (
    "slice_id", "wp_id", "plan_id", "plan_anchor_digest",
)
_SPAN_SEMANTIC_METADATA_FIELDS = (
    "task_title", "wp_title", "slice_title", "display_title",
    "role_label", "audit_verdict", "task_summary",
)
_SPAN_METADATA_FIELDS = (
    _SPAN_IDENTITY_METADATA_FIELDS + _SPAN_SEMANTIC_METADATA_FIELDS
)
_VIEWER_SAFE_TRACK_DISPLAY_LABELS = frozenset({
    "开发实现", "代码评审", "独立监督", "顾问席（0 票权）", "受控本地执行",
    "计划交叉评审", "移动/会话任务", "项目阶段", "规范与契约",
})
_SAFE_CLI_DISPATCH_LABELS = frozenset({
    "EXEC", "REVIEW", "SUP", "ADVISORY", "AUDIT", "WATCHED", "CLI Dispatch",
})
_VIEWER_SAFE_LABELS = {
    "watched_exec": "watched-exec",
    "mobile_turn": "Mobile turn",
    "plan_review": "Plan review",
    "session_ledger": "Session",
    "project_stage": "Stage",
    "trellis_spec": "Spec",
}
_REDACTED_FLOW_ID = re.compile(r"^flow:[0-9a-f]{12}$")
_REDACTED_MARKER_ID = re.compile(r"^marker:[0-9a-f]{12}$")
_REDACTED_PLAN_SPAN_ID = re.compile(r"^plan-v:[0-9a-f]{12}$")
_REDACTED_VIEWER_SPAN_ID = re.compile(r"^span-v:[0-9a-f]{12}$")
_REDACTED_PLAN_RECORD_ID = re.compile(r"^plan-rec-v:[0-9a-f]{12}$")
_VIEWER_MARKER_LABELS = {
    "plan_review": "Plan review",
    "session_ledger": "Session",
    "trellis_spec": "Spec",
}
TRACE_FLOW_RELATIONS = frozenset({
    "triggers", "supersedes", "depends_on", "produces", "reviews", "handoff",
    "blocks",
})

_S5_FIELDS = (
    "acceptance_receipt", "local_merge_commit", "published_ref", "archive_receipt",
)
_TOKEN_FIELDS = (
    "input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens",
)
_VIEWER_SPAN_FIELDS = (
    "span_id", "track_id", "source_kind", "source_record_id", "task_id",
    "stage_id", "topology_node_id", "label", "status", "ts_ms", "duration_ms",
    "unlinked", "s5_evidence", "token_usage", "cost_estimate",
)
_CURSOR_SCHEMA = "synodx-trace-cursor/1"
TRACE_TASK_TIMELINE_SCHEMA = "synodx-trace-task-timeline/1"
_TASK_CURSOR_SCHEMA = "synodx-trace-task-cursor/1"
_TASK_STATUSES = frozenset({
    "succeeded", "failed", "cancelled", "running", "queued", "paused",
    "blocked", "unknown",
})
_TASK_FLOW_STATES = frozenset({"satisfied", "pending", "unknown"})
_TASK_MAX_LIMIT = 500
_TASK_MAX_NODES = 10000
_TASK_MAX_EDGES = 50000
_TASK_MAX_BYTES = 16 * 1024 * 1024
MAX_EXPORT_SPANS = 10000
MAX_EXPORT_FLOWS = 20000
MAX_EXPORT_BYTES = 20 * 1024 * 1024
_VIEWER_TRACK_FIELDS = ("track_id", "label")
_VIEWER_TASK_SPAN_FIELDS = (
    "span_id", "node_id", "track_id", "status", "ts_ms", "duration_ms", "label",
)
_VIEWER_TASK_NODE_FIELDS = (
    "node_id", "label", "status", "group_id", "group_kind", "group_label",
    "span_ids",
)
_VIEWER_TASK_EDGE_FIELDS = (
    "flow_id", "from_endpoint_id", "to_endpoint_id", "relation_type",
    "state", "evidence_version",
)


class TraceTaskError(ValueError):
    """Task-graph trace contract error with HTTP status and machine code."""

    status: int
    code: str

    def __init__(self, status: int, code: str, message: str | None = None) -> None:
        self.status = int(status)
        self.code = str(code)
        super().__init__(message or self.code)


def _task_fail(status: int, code: str) -> None:
    raise TraceTaskError(status, code)


class TraceTimelineError(ValueError):
    """Trace timeline contract error with a stable machine-readable code."""

    code: str

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


def _fail(code: str) -> None:
    raise TraceTimelineError(code)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_valid_timestamp(value: object) -> bool:
    return _is_number(value) and math.isfinite(float(value)) and float(value) >= 0


def _text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def sanitize_scheduling_reason_code(value: object) -> str | None:
    """Strip any trailing ':model' / ':pool:model' suffix from a reason code."""
    text = _text(value)
    if text is None:
        return None
    prefix = text.split(":", 1)[0].strip()
    return prefix or None


def _require_text(value: object, code: str) -> str:
    text = _text(value)
    if text is None:
        _fail(code)
    return text


def _optional_number(value: object, code: str) -> int | float | None:
    if value is None:
        return None
    if not _is_variable_non_negative_number(value):
        _fail(code)
    return value


def _is_variable_non_negative_number(value: object) -> bool:
    return _is_number(value) and math.isfinite(float(value)) and float(value) >= 0


def _normalize_policy_skip(raw: object) -> dict:
    if not isinstance(raw, Mapping):
        _fail("invalid_skipped_by_policy")
    fields = {}
    for key in ("policy_version", "exception_scope", "expires_at"):
        text = _text(raw.get(key))
        if text is None:
            _fail("invalid_skipped_by_policy")
        fields[key] = text
    return fields


def _normalize_model_fields(raw: Mapping) -> dict:
    configured = _text(raw.get("configured_model"))
    selected = _text(raw.get("selected_model"))
    flag_keys = (
        "is_model_call", "model_call", "model_call_occurred",
        "has_model_call", "called_model", "model_invoked",
    )
    explicit_flags = [key for key in flag_keys if key in raw]
    if explicit_flags:
        model_call = bool(raw.get(explicit_flags[0]))
    else:
        model_call = configured is not None or selected is not None
    observed = _text(raw.get("observed_model_id"))
    if observed is None:
        observed = "unknown" if model_call else None
    return {
        "configured_model": configured,
        "selected_model": selected,
        "observed_model_id": observed,
        "is_model_call": model_call,
    }


def _normalize_s5(raw: object) -> dict | None:
    if not isinstance(raw, Mapping):
        return None
    return {key: copy.deepcopy(raw.get(key)) for key in _S5_FIELDS}


def _normalize_token_usage(raw: object) -> dict:
    out = {key: None for key in _TOKEN_FIELDS}
    out["total_tokens"] = None
    out["usage_source"] = "unknown"
    if not isinstance(raw, Mapping):
        return out
    for key in (*_TOKEN_FIELDS, "total_tokens"):
        value = raw.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            out[key] = value
    source = _text(raw.get("usage_source"))
    if source is not None:
        out["usage_source"] = source
    return out


def _normalize_cost_estimate(raw: object) -> dict:
    out = {
        "cost_usd": None,
        "currency": "USD",
        "cost_source": "unknown",
        "usage_source": "unknown",
    }
    if not isinstance(raw, Mapping):
        return out
    value = raw.get("cost_usd")
    if _is_variable_non_negative_number(value):
        out["cost_usd"] = value
    currency = _text(raw.get("currency"))
    if currency is not None:
        out["currency"] = currency
    source = _text(raw.get("cost_source"))
    if source is not None:
        out["cost_source"] = source
    usage_source = _text(raw.get("usage_source"))
    if usage_source is not None:
        out["usage_source"] = usage_source
    return out


def _task_token_count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0:
        return None
    return value


def _task_cost_state(raw: object) -> tuple[str, float | None]:
    if not isinstance(raw, Mapping):
        return "unknown", None
    if raw.get("schema") not in (None, _COST_ESTIMATE_SCHEMA):
        return "unknown", None
    source = raw.get("cost_source")
    usage_source = raw.get("usage_source")
    cost = raw.get("cost_usd")
    if (source in ("pricing_table", "public_prior_pricing")
            and usage_source == "runtime_reported"
            and _is_variable_non_negative_number(cost)):
        return "priced", float(cost)
    if (source == "free_tier_policy"
            and _is_variable_non_negative_number(cost)
            and float(cost) == 0.0
            and usage_source in ("runtime_reported", "unknown")):
        return "free_tier", 0.0
    if (source == "total_tokens_unsplit"
            and usage_source == "runtime_reported"
            and cost is None):
        return "unsplit", None
    return "unknown", None


def _empty_task_usage_state() -> dict:
    return {
        "token_totals": {
            key: None for key in (*_TOKEN_FIELDS, "total_tokens")
        },
        "total_model_calls": 0,
        "token_covered": 0,
        "total_tokens_covered": 0,
        "total_tokens_subtotal": None,
        "cost_covered": 0,
        "known_cost_total": 0.0,
        "priced": 0,
        "free_tier": 0,
        "unsplit": 0,
        "unknown_cost": 0,
        "all_free_tier": True,
        "any_reported": False,
        "credit_total": 0.0,
        "credit_known": 0,
        "zero_credit": 0,
    }


def _accumulate_task_tokens(state: dict, usage: object) -> None:
    if not isinstance(usage, Mapping):
        return
    values = {
        key: _task_token_count(usage.get(key))
        for key in state["token_totals"]
    }
    has_token_value = any(value is not None for value in values.values())
    if usage.get("usage_source") == "runtime_reported":
        state["any_reported"] = True
    if usage.get("usage_source") == "runtime_reported" or has_token_value:
        state["token_covered"] += 1
        for key, value in values.items():
            if value is None:
                continue
            current = state["token_totals"][key]
            state["token_totals"][key] = (
                value if current is None else current + value
            )
    total_value = values.get("total_tokens")
    if total_value is not None:
        state["total_tokens_covered"] += 1
        current_total = state["total_tokens_subtotal"]
        state["total_tokens_subtotal"] = (
            total_value if current_total is None else current_total + total_value
        )


def _accumulate_task_cost_and_credit(state: dict, raw: Mapping) -> None:
    cost_estimate = raw.get("cost_estimate")
    if (isinstance(cost_estimate, Mapping)
            and cost_estimate.get("usage_source") == "runtime_reported"):
        state["any_reported"] = True
    cost_state, cost_usd = _task_cost_state(cost_estimate)
    if cost_state == "priced":
        state["priced"] += 1
        state["cost_covered"] += 1
        state["known_cost_total"] += cost_usd or 0.0
        state["all_free_tier"] = False
    elif cost_state == "free_tier":
        state["free_tier"] += 1
        state["cost_covered"] += 1
    elif cost_state == "unsplit":
        state["unsplit"] += 1
    else:
        state["unknown_cost"] += 1
    credit = raw.get("credit_multiplier")
    if _is_variable_non_negative_number(credit):
        state["credit_known"] += 1
        state["credit_total"] += float(credit)
        if float(credit) == 0.0:
            state["zero_credit"] += 1


def _accumulate_task_usage_span(state: dict, raw: object) -> None:
    if not isinstance(raw, Mapping) or raw.get("is_model_call") is False:
        return
    state["total_model_calls"] += 1
    _accumulate_task_tokens(state, raw.get("token_usage"))
    _accumulate_task_cost_and_credit(state, raw)


def _finalize_task_usage_summary(state: dict) -> dict:
    total_calls = state["total_model_calls"]
    if total_calls == 0:
        token_ratio = None
        cost_ratio = None
        total_tokens_ratio = 0.0
    else:
        token_ratio = round(state["token_covered"] / total_calls, 4)
        cost_ratio = round(state["cost_covered"] / total_calls, 4)
        total_tokens_ratio = round(state["total_tokens_covered"] / total_calls, 4)
    cost_covered = state["cost_covered"]
    if cost_covered == 0:
        cost_source = "unknown"
    elif cost_covered == total_calls:
        cost_source = (
            "free_tier_policy" if state["all_free_tier"] else "pricing_table"
        )
    else:
        cost_source = "partial"
    complete_total_tokens = (
        state["token_totals"]["total_tokens"]
        if total_calls > 0 and state["total_tokens_covered"] == total_calls
        else None
    )
    token_totals = state["token_totals"]
    return {
        "total_model_calls": total_calls,
        "token_covered_count": state["token_covered"],
        "token_coverage_ratio": token_ratio,
        "total_tokens_covered_count": state["total_tokens_covered"],
        "total_tokens_coverage_ratio": total_tokens_ratio,
        "known_total_tokens_subtotal": state["total_tokens_subtotal"],
        "input_tokens": token_totals["input_tokens"],
        "cached_input_tokens": token_totals["cached_input_tokens"],
        "output_tokens": token_totals["output_tokens"],
        "reasoning_tokens": token_totals["reasoning_tokens"],
        "total_tokens": complete_total_tokens,
        "known_cost_usd": (
            round(state["known_cost_total"], 8) if cost_covered else None
        ),
        "cost_covered_count": cost_covered,
        "cost_coverage_ratio": cost_ratio,
        "priced_call_count": state["priced"],
        "free_tier_call_count": state["free_tier"],
        "total_tokens_unsplit_count": state["unsplit"],
        "unknown_cost_count": state["unknown_cost"],
        "credit_multiplier_total": (
            round(state["credit_total"], 8) if state["credit_known"] else None
        ),
        "credit_known_count": state["credit_known"],
        "zero_credit_count": state["zero_credit"],
        "usage_source": (
            "runtime_reported" if state["any_reported"] else "unknown"
        ),
        "cost_source": cost_source,
    }


def summarize_task_usage_and_cost(spans: Sequence[Mapping]) -> dict:
    """Summarize runtime token usage and four-state cost for one task."""
    if isinstance(spans, Sequence) and not isinstance(spans, (str, bytes)):
        items = list(spans)
    else:
        items = []
    state = _empty_task_usage_state()
    for raw in items:
        _accumulate_task_usage_span(state, raw)
    return _finalize_task_usage_summary(state)


def _normalize_scheduling_decisions(raw: object) -> dict:
    out: dict = {"reason_code": None, "pool": None, "escalation_level": None}
    if isinstance(raw, Mapping):
        out = copy.deepcopy(dict(raw))
        out["reason_code"] = _text(raw.get("reason_code"))
        out["pool"] = _text(raw.get("pool"))
        out["escalation_level"] = raw.get("escalation_level")
    return out


def normalize_trace_span(raw: Mapping) -> dict:
    """Validate and normalize one trace span without fabricating unknown facts."""
    if not isinstance(raw, Mapping):
        _fail("invalid_trace_span")
    span_id = _require_text(raw.get("span_id"), "invalid_span_id")
    track_id = _require_text(raw.get("track_id"), "invalid_track_id")
    source_kind = _text(raw.get("source_kind"))
    if source_kind not in TRACE_SOURCE_KINDS:
        _fail("invalid_source_kind")
    source_record_id = _require_text(raw.get("source_record_id"), "invalid_source_record_id")
    status = _text(raw.get("status"))
    if status not in TRACE_SPAN_STATUSES:
        _fail("invalid_trace_status")
    ts_ms = raw.get("ts_ms")
    if not _is_valid_timestamp(ts_ms):
        _fail("invalid_ts_ms")
    duration_ms = _optional_number(raw.get("duration_ms"), "invalid_duration_ms")
    policy_skip = None
    if status == "skipped_by_policy":
        policy_skip = _normalize_policy_skip(raw.get("policy_skip"))
    label = _text(raw.get("label")) or span_id
    span = {
        "span_id": span_id,
        "track_id": track_id,
        "source_kind": source_kind,
        "source_record_id": source_record_id,
        "task_id": _text(raw.get("task_id")),
        "stage_id": _text(raw.get("stage_id")),
        "topology_node_id": _text(raw.get("topology_node_id")),
        "project_id": _text(raw.get("project_id")),
        "label": label,
        "status": status,
        "ts_ms": ts_ms,
        "duration_ms": duration_ms,
        "unlinked": bool(raw.get("unlinked", False)),
        "s5_evidence": _normalize_s5(raw.get("s5_evidence")),
        "token_usage": _normalize_token_usage(raw.get("token_usage")),
        "cost_estimate": _normalize_cost_estimate(raw.get("cost_estimate")),
        "scheduling_decision": _normalize_scheduling_decisions(raw.get("scheduling_decision")),
        "policy_skip": policy_skip,
    }
    if raw.get("ts_missing") is True:
        span["ts_missing"] = True
    span.update(_normalize_model_fields(raw))
    for key in _SPAN_METADATA_FIELDS:
        text = _text(raw.get(key))
        if text is not None:
            span[key] = text
    if _is_valid_timestamp(raw.get("finished_ts_ms")):
        span["finished_ts_ms"] = raw.get("finished_ts_ms")
    for key in (
        "pool", "raw_detail", "command", "cli_path", "owner_pid", "prompt",
        "findings", "reviews",
    ):
        if key in raw:
            span[key] = copy.deepcopy(raw.get(key))
    _copy_advisory_only_fields(span, raw)
    return span


def _copy_advisory_only_fields(out: dict, raw: Mapping) -> dict:
    if raw.get("advisory_only") is True:
        out["advisory_only"] = True
        out["voting_weight"] = 0
    return out


def _viewer_task_span_projection(span: object) -> dict | None:
    if not isinstance(span, Mapping):
        return None
    out = _keep_mapping_fields(span, _VIEWER_TASK_SPAN_FIELDS)
    if isinstance(out, dict):
        _copy_advisory_only_fields(out, span)
    return out


def normalize_trace_flow(raw: Mapping) -> dict:
    """Validate one directed trace flow with explicit endpoints and evidence version."""
    if not isinstance(raw, Mapping):
        _fail("invalid_trace_flow")
    fields = {}
    for key in (
        "flow_id", "from_endpoint_id", "to_endpoint_id", "evidence_version",
    ):
        text = _text(raw.get(key))
        if text is None:
            _fail("invalid_trace_flow")
        fields[key] = text
    relation_type = _text(raw.get("relation_type"))
    if relation_type not in TRACE_FLOW_RELATIONS:
        _fail("invalid_trace_flow")
    return {
        "flow_id": fields["flow_id"],
        "relation_type": relation_type,
        "from_endpoint_id": fields["from_endpoint_id"],
        "to_endpoint_id": fields["to_endpoint_id"],
        "evidence_version": fields["evidence_version"],
    }


def span_sort_key(span: Mapping) -> tuple:
    """Deterministic chronological and identity ordering key for spans."""
    return (
        float(span["ts_ms"]),
        str(span["source_kind"]),
        str(span["source_record_id"]),
        str(span["span_id"]),
    )


def encode_trace_cursor(*, project_id: str, filter_digest: str,
                        projection_revision: str, source_revisions: Mapping,
                        offset: int) -> str:
    """Encode pagination cursor metadata as URL-safe base64 JSON."""
    payload = {
        "schema": _CURSOR_SCHEMA,
        "project_id": str(project_id),
        "filter_digest": str(filter_digest),
        "projection_revision": str(projection_revision),
        "source_revisions": {
            str(key): str(value) for key, value in dict(source_revisions).items()
        },
        "offset": int(offset),
    }
    raw = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _cursor_drift(reason: str) -> dict:
    return {"offset": 0, "drifted": True, "drift_reason": reason}


def _decode_cursor_payload(cursor: str) -> dict | None:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        payload = json.loads(decoded.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    offset = payload.get("offset")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        return None
    for key in ("project_id", "filter_digest", "projection_revision"):
        if not isinstance(payload.get(key), str):
            return None
    if not isinstance(payload.get("source_revisions"), dict):
        return None
    return payload


def decode_trace_cursor(cursor: str | None, *, expected_project_id: str,
                        expected_filter_digest: str,
                        expected_projection_revision: str,
                        expected_source_revisions: Mapping) -> dict:
    """Decode a cursor and fail closed to offset zero on any drift or corruption."""
    if cursor is None or cursor == "":
        return {"offset": 0, "drifted": False, "drift_reason": None}
    if not isinstance(cursor, str):
        return _cursor_drift("invalid_cursor")
    payload = _decode_cursor_payload(cursor)
    if payload is None:
        return _cursor_drift("invalid_cursor")
    if payload["project_id"] != str(expected_project_id):
        return _cursor_drift("project_id_changed")
    if payload["filter_digest"] != str(expected_filter_digest):
        return _cursor_drift("filter_digest_changed")
    if payload["projection_revision"] != str(expected_projection_revision):
        return _cursor_drift("projection_revision_changed")
    expected_sources = {
        str(key): str(value) for key, value in dict(expected_source_revisions).items()
    }
    if payload["source_revisions"] != expected_sources:
        return _cursor_drift("source_revisions_changed")
    return {"offset": payload["offset"], "drifted": False, "drift_reason": None}


def _redact_token_usage(value: object) -> dict:
    source = value if isinstance(value, Mapping) else {}
    out = {"usage_source": _text(source.get("usage_source")) or "unknown"}
    for key in _TOKEN_FIELDS:
        out[key] = source.get(key)
    return out


def _redact_cost_estimate(value: object) -> dict:
    source = value if isinstance(value, Mapping) else {}
    return {"cost_source": _text(source.get("cost_source")) or "unknown"}


def _cli_dispatch_role_label(span: Mapping) -> str:
    detail = span.get("raw_detail")
    role = _text(detail.get("role")) if isinstance(detail, Mapping) else None
    if role:
        upper = role.upper()
        if upper.startswith("ADVISORY"):
            return "ADVISORY"
        if upper.startswith("REVIEW"):
            return "REVIEW"
        if upper.startswith("SUP"):
            return "SUP"
        if upper.startswith("AUDIT"):
            return "AUDIT"
        if upper.startswith("WATCHED"):
            return "WATCHED"
        if upper.startswith("EXEC"):
            return "EXEC"
    label = _text(span.get("label"))
    if label in _SAFE_CLI_DISPATCH_LABELS:
        return label
    return "CLI Dispatch"


def _viewer_safe_label(span: Mapping) -> str:
    kind = span.get("source_kind")
    if kind == "cli_dispatch":
        return _cli_dispatch_role_label(span)
    return _VIEWER_SAFE_LABELS.get(str(kind or ""), "Span")


def _redact_span_id_for_viewer(span_id: object,
                               source_kind: object) -> str:
    """Stable opaque viewer span identity; idempotent on redacted ids."""
    raw = str(span_id or "")
    if _REDACTED_PLAN_SPAN_ID.fullmatch(raw):
        return raw
    if str(source_kind or "") == "plan_review" and raw.startswith("plan:"):
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
        return f"plan-v:{digest}"
    return raw


def _redact_plan_record_id_for_viewer(record_id: object,
                                      source_kind: object) -> str:
    """Stable opaque viewer identity for plan reviews; idempotent."""
    raw = str(record_id or "")
    if str(source_kind or "") != "plan_review":
        return raw
    if _REDACTED_PLAN_RECORD_ID.fullmatch(raw):
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"plan-rec-v:{digest}"


def _redact_span(span: object) -> dict | None:
    if not isinstance(span, Mapping):
        return None
    out = {key: copy.deepcopy(span.get(key)) for key in _VIEWER_SPAN_FIELDS}
    out["span_id"] = _redact_span_id_for_viewer(span.get("span_id"), span.get("source_kind"))
    out["source_record_id"] = _redact_plan_record_id_for_viewer(out.get("source_record_id"), span.get("source_kind"))
    out["label"] = _viewer_safe_label(span)
    for key in (*_SPAN_METADATA_FIELDS, "finished_ts_ms", "raw_detail"):
        out.pop(key, None)
    out["s5_evidence"] = _normalize_s5(span.get("s5_evidence"))
    out["token_usage"] = _redact_token_usage(span.get("token_usage"))
    out["cost_estimate"] = _redact_cost_estimate(span.get("cost_estimate"))
    decision = span.get("scheduling_decision")
    if isinstance(decision, Mapping):
        out["scheduling_decision"] = {
            "reason_code": sanitize_scheduling_reason_code(decision.get("reason_code")),
            "escalation_level": copy.deepcopy(decision.get("escalation_level")),
        }
    if span.get("ts_missing") is True:
        out["ts_missing"] = True
    _copy_advisory_only_fields(out, span)
    return out


def _redact_endpoint_for_viewer(value: object,
                                span_id_map: Mapping) -> object:
    raw = str(value or "")
    if raw in span_id_map:
        return span_id_map[raw]
    if not raw:
        return raw
    if (_REDACTED_PLAN_SPAN_ID.fullmatch(raw)
            or _REDACTED_VIEWER_SPAN_ID.fullmatch(raw)):
        return raw
    if raw.startswith("plan:"):
        return _redact_span_id_for_viewer(raw, "plan_review")
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"span-v:{digest}"


def _redact_flow(flow: object, span_id_map: Mapping) -> dict | None:
    if not isinstance(flow, Mapping):
        return None
    raw_id = str(flow.get("flow_id") or "")
    if _REDACTED_FLOW_ID.fullmatch(raw_id):
        flow_id = raw_id
    else:
        digest = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:12]
        flow_id = f"flow:{digest}"
    out = {
        "flow_id": flow_id,
        "relation_type": copy.deepcopy(flow.get("relation_type")),
        "from_endpoint_id": _redact_endpoint_for_viewer(
            flow.get("from_endpoint_id"), span_id_map),
        "to_endpoint_id": _redact_endpoint_for_viewer(
            flow.get("to_endpoint_id"), span_id_map),
        "evidence_version": "[redacted]",
    }
    for key in ("from_in_page", "to_in_page"):
        if isinstance(flow.get(key), bool):
            out[key] = flow[key]
    return out


def _redact_cross_page_flow(flow: object, span_id_map: Mapping) -> dict | None:
    out = _redact_flow(flow, span_id_map)
    if out is None:
        return None
    out["from_in_page"] = (
        isinstance(flow.get("from_in_page"), bool)
        and flow.get("from_in_page") is True
    )
    out["to_in_page"] = (
        isinstance(flow.get("to_in_page"), bool)
        and flow.get("to_in_page") is True
    )
    return out


def _keep_mapping_fields(item: object, fields: tuple[str, ...]) -> dict | None:
    if not isinstance(item, Mapping):
        return None
    return {key: copy.deepcopy(item.get(key)) for key in fields}


def _redact_diagnostics(value: object) -> object:
    if isinstance(value, Mapping):
        out = {}
        for key, item in value.items():
            name = str(key)
            if isinstance(item, bool):
                if name in ("flows_truncated", "causal_flows_truncated"):
                    out[name] = item
                continue
            if isinstance(item, int) and item >= 0:
                out[name] = item
            elif isinstance(item, Mapping):
                nested = _redact_diagnostics(item)
                if isinstance(nested, dict) and nested:
                    out[name] = nested
        return out
    return {}


def _redact_marker(marker: object) -> dict | None:
    if not isinstance(marker, Mapping):
        return None
    raw_id = str(marker.get("marker_id") or "")
    if _REDACTED_MARKER_ID.fullmatch(raw_id):
        marker_id = raw_id
    else:
        digest = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:12]
        marker_id = f"marker:{digest}"
    kind = str(marker.get("source_kind") or "")
    label = _text(marker.get("label"))
    if kind in _VIEWER_MARKER_LABELS:
        safe_label = _VIEWER_MARKER_LABELS[kind]
    elif label in set(_VIEWER_MARKER_LABELS.values()) | {"Marker"}:
        safe_label = label
    else:
        safe_label = "Marker"
    return {
        "marker_id": marker_id,
        "label": safe_label,
        "ts_ms": copy.deepcopy(marker.get("ts_ms")),
        "severity": copy.deepcopy(marker.get("severity")),
    }


def redact_trace_timeline_for_viewer(
    payload: Mapping, *, all_span_id_map: Mapping | None = None
) -> dict:
    """Strict recursive whitelist projection of a timeline for the viewer role."""
    if not isinstance(payload, Mapping):
        payload = {}
    tracks = []
    for track in payload.get("tracks") or []:
        item = _keep_mapping_fields(
            track, ("track_id", "label", "plugin_id", "kind"))
        if item is None:
            continue
        if isinstance(track, Mapping):
            display = track.get("display_label")
            if (isinstance(display, str)
                    and display in _VIEWER_SAFE_TRACK_DISPLAY_LABELS):
                item["display_label"] = display
        tracks.append(item)
    spans = []
    span_id_map: dict[str, str] = {}
    for raw_span in payload.get("spans") or []:
        item = _redact_span(raw_span)
        if item is None:
            continue
        if isinstance(raw_span, Mapping):
            original = str(raw_span.get("span_id") or "")
            if original:
                span_id_map.setdefault(original, str(item["span_id"]))
        spans.append(item)
    merged_id_map: dict[str, str] = (
        dict(all_span_id_map)
        if isinstance(all_span_id_map, Mapping) else {}
    )
    merged_id_map.update(span_id_map)
    flows = [
        item for item in (
            _redact_flow(flow, merged_id_map)
            for flow in payload.get("flows") or []
        ) if item is not None
    ]
    markers = [
        item for item in (
            _redact_marker(marker) for marker in payload.get("markers") or []
        ) if item is not None
    ]
    out = {
        "schema": payload.get("schema"),
        "project_id": payload.get("project_id"),
        "projection_revision": payload.get("projection_revision"),
        "tracks": tracks,
        "spans": spans,
        "flows": flows,
        "markers": markers,
        "pagination": _redact_pagination(payload.get("pagination")),
        "diagnostics": _redact_diagnostics(payload.get("diagnostics")),
    }
    if "cross_page_flows" in payload:
        raw_cross = payload.get("cross_page_flows")
        cross_source = raw_cross if isinstance(raw_cross, list) else []
        out["cross_page_flows"] = [
            item for item in (
                _redact_cross_page_flow(flow, merged_id_map)
                for flow in cross_source
            ) if item is not None
        ]
    return out


def _redact_pagination(value: object) -> dict | None:
    return _keep_mapping_fields(value, (
        "limit", "offset", "total", "total_flows", "cross_page_flow_count",
        "next_cursor", "drifted", "drift_reason",
    ))


def _span_event_args(span: Mapping) -> dict:
    args = {}
    for key in (
        "span_id", "track_id", "source_kind", "source_record_id", "task_id",
        "stage_id", "topology_node_id", "status", "unlinked", "label",
    ):
        if key in span:
            args[key] = copy.deepcopy(span[key])
    for key in _SPAN_SEMANTIC_METADATA_FIELDS:
        value = span.get(key)
        if isinstance(value, str) and value:
            args[key] = value
    if span.get("advisory_only") is True:
        args["advisory_only"] = True
        args["voting_weight"] = 0
    return args


def _export_track_events(tracks: list, events: list) -> None:
    for track in tracks:
        if not isinstance(track, Mapping):
            continue
        track_id = str(track.get("track_id") or "track")
        events.append({
            "name": "thread_name",
            "ph": "M",
            "pid": 1,
            "tid": track_id,
            "args": {"name": str(track.get("label") or track_id)},
        })


def _export_span_events(spans: list, events: list, endpoint_index: dict) -> None:
    for span in spans:
        if not isinstance(span, Mapping):
            continue
        track_id = str(span.get("track_id") or "track")
        span_id = str(span.get("span_id") or "")
        ts_ms = span.get("ts_ms")
        ts_value = float(ts_ms) if _is_number(ts_ms) else 0.0
        ts_us = int(ts_value * 1000)
        name = span.get("display_title") or span.get("label") or span_id or "span"
        event = {
            "name": str(name),
            "ph": "X",
            "pid": 1,
            "tid": track_id,
            "ts": ts_us,
            "args": _span_event_args(span),
        }
        duration_ms = span.get("duration_ms")
        if duration_ms is not None and _is_number(duration_ms):
            event["dur"] = int(float(duration_ms) * 1000)
        else:
            event["ph"] = "i"
            event.pop("dur", None)
        events.append(event)
        if span_id:
            endpoint_index[span_id] = (ts_us, track_id)


def _export_marker_events(markers: list, events: list) -> None:
    for marker in markers:
        if not isinstance(marker, Mapping):
            continue
        ts_ms = marker.get("ts_ms")
        ts_value = float(ts_ms) if _is_number(ts_ms) else 0.0
        marker_id = str(marker.get("marker_id") or "")
        events.append({
            "name": str(marker.get("label") or marker_id or "marker"),
            "ph": "i",
            "pid": 1,
            "tid": str(marker.get("track_id") or "markers"),
            "ts": int(ts_value * 1000),
            "args": {
                "marker_id": marker_id,
                "severity": str(marker.get("severity") or "info"),
            },
        })


def _export_flow_events(flows: list, events: list, endpoint_index: dict) -> None:
    for flow in flows:
        if not isinstance(flow, Mapping):
            continue
        flow_id = str(flow.get("flow_id") or "")
        relation = str(flow.get("relation_type") or "")
        from_id = str(flow.get("from_endpoint_id") or "")
        to_id = str(flow.get("to_endpoint_id") or "")
        from_ts, from_tid = endpoint_index.get(from_id, (0, "flows"))
        to_ts, to_tid = endpoint_index.get(to_id, (from_ts, from_tid))
        base_args = {
            "flow_id": flow_id,
            "relation_type": relation,
            "from_endpoint_id": from_id,
            "to_endpoint_id": to_id,
            "evidence_version": str(flow.get("evidence_version") or ""),
        }
        events.append({
            "name": f"flow:{relation}",
            "cat": relation,
            "id": flow_id,
            "ph": "s",
            "pid": 1,
            "tid": from_tid,
            "ts": from_ts,
            "args": dict(base_args),
        })
        events.append({
            "name": f"flow:{relation}",
            "cat": relation,
            "id": flow_id,
            "ph": "f",
            "pid": 1,
            "tid": to_tid,
            "ts": to_ts,
            "args": dict(base_args),
        })


def _export_total_span_count(payload: Mapping, exported_span_count: int) -> int:
    pagination = payload.get("pagination")
    raw_total = (
        pagination.get("total") if isinstance(pagination, Mapping) else None
    )
    if (isinstance(raw_total, int) and not isinstance(raw_total, bool)
            and raw_total >= 0):
        return raw_total
    return exported_span_count


def _enforce_export_byte_limit(result: Mapping, max_export_bytes: object) -> None:
    if (not isinstance(max_export_bytes, int)
            or isinstance(max_export_bytes, bool)
            or max_export_bytes <= 0):
        return
    encoded = json.dumps(result, ensure_ascii=False).encode("utf-8")
    if len(encoded) > max_export_bytes:
        raise TraceTimelineError("trace_export_too_large")


def export_chrome_trace_json(
    payload: Mapping, *, actor_role: str = "operator",
    max_export_bytes: int | None = None,
) -> dict:
    """Convert a timeline payload into Chrome Trace Event Format JSON structure."""
    if actor_role == "viewer":
        payload = redact_trace_timeline_for_viewer(payload)
    if not isinstance(payload, Mapping):
        payload = {}
    events: list[dict] = []
    endpoint_index: dict[str, tuple[int, str]] = {}
    spans = list(payload.get("spans") or [])
    flows = list(payload.get("flows") or [])
    _export_track_events(list(payload.get("tracks") or []), events)
    _export_span_events(spans, events, endpoint_index)
    _export_marker_events(list(payload.get("markers") or []), events)
    _export_flow_events(flows, events, endpoint_index)
    diagnostics = payload.get("diagnostics")
    total_span_count = _export_total_span_count(payload, len(spans))
    truncated = bool(
        total_span_count > len(spans)
        or (isinstance(diagnostics, Mapping)
            and diagnostics.get("flows_truncated") is True)
    )
    result = {
        "schema": CHROME_TRACE_FORMAT,
        "displayTimeUnit": "ms",
        "projection_revision": payload.get("projection_revision"),
        "exported_span_count": len(spans),
        "total_span_count": total_span_count,
        "exported_flow_count": len(flows),
        "truncated": truncated,
        "traceEvents": events,
    }
    _enforce_export_byte_limit(result, max_export_bytes)
    return result


def _validate_task_detail_size(detail: Mapping) -> None:
    if isinstance(detail, Mapping) and len(detail.get("spans") or []) > 10000:
        _task_fail(413, "trace_scope_too_large")
    try:
        encoded = json.dumps(detail, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except Exception:
        _task_fail(400, "invalid_trace_query")
    if len(encoded) > _TASK_MAX_BYTES:
        _task_fail(413, "trace_scope_too_large")


def _validate_task_role_and_filters(actor_role: object, source_filter: object) -> tuple[str, tuple[str, ...]]:
    role = _text(actor_role)
    if role not in ("owner", "operator", "viewer"):
        _task_fail(400, "invalid_trace_query")
    if source_filter is None:
        return role, ()
    if role == "viewer":
        _task_fail(400, "invalid_trace_query")
    if isinstance(source_filter, str) or not isinstance(source_filter, (list, tuple, set, frozenset)):
        _task_fail(400, "invalid_trace_query")
    cleaned: list[str] = []
    for item in source_filter:
        val = _text(item)
        if val is None:
            _task_fail(400, "invalid_trace_query")
        cleaned.append(val)
    return role, tuple(sorted(set(cleaned)))


def _validate_task_order_and_limit(order: object, limit: object | None) -> tuple[str, int | None]:
    order_text = _text(order)
    if order_text not in ("asc", "latest"):
        _task_fail(400, "invalid_trace_query")
    if limit is None:
        return order_text, None
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > _TASK_MAX_LIMIT:
        _task_fail(400, "invalid_trace_query")
    return order_text, limit


def _extract_task_identity(detail: Mapping) -> dict[str, str]:
    if not isinstance(detail, Mapping):
        _task_fail(400, "invalid_trace_task_selector")
    project_id = _text(detail.get("project_id"))
    task = detail.get("task")
    if not isinstance(task, Mapping):
        _task_fail(400, "invalid_trace_task_selector")
    task_key = _text(task.get("task_key"))
    run_version = _text(task.get("run_version"))
    projection_revision = _text(detail.get("projection_revision"))
    visibility_epoch = _text(detail.get("visibility_epoch"))
    if not project_id or not task_key or not run_version or not projection_revision or not visibility_epoch:
        _task_fail(400, "invalid_trace_task_selector")
    return {
        "project_id": project_id,
        "task_key": task_key,
        "run_version": run_version,
        "projection_revision": projection_revision,
        "visibility_epoch": visibility_epoch,
    }


def _task_span_end_ms(span: Mapping) -> float | None:
    for key in ("finished_ts_ms", "end_ts_ms", "finished_at_ms"):
        val = span.get(key)
        if _is_valid_timestamp(val):
            return float(val)
    ts_ms = span.get("ts_ms")
    dur = span.get("duration_ms")
    if _is_valid_timestamp(ts_ms) and _is_valid_timestamp(dur):
        return float(ts_ms) + float(dur)
    return None


def _task_span_sort_key(span: Mapping, order: str) -> tuple:
    span_id = str(span.get("span_id") or "")
    if order == "asc":
        ts_ms = span.get("ts_ms")
        if _is_valid_timestamp(ts_ms):
            return (0, float(ts_ms), span_id)
        return (1, 0.0, span_id)
    end_ms = _task_span_end_ms(span)
    if end_ms is not None:
        return (0, -end_ms, span_id)
    return (1, 0.0, span_id)


def _filter_task_spans(spans: list, sources: tuple[str, ...]) -> list[dict]:
    out: list[dict] = []
    for raw in spans:
        if not isinstance(raw, Mapping):
            continue
        if sources:
            kind = str(raw.get("source_kind") or "")
            track = str(raw.get("track_id") or "")
            if kind not in sources and track not in sources:
                continue
        out.append(copy.deepcopy(dict(raw)))
    return out


def _normalize_task_dag(detail: Mapping) -> tuple[list[dict], list[dict], list[dict]]:
    dag = detail.get("dag")
    if not isinstance(dag, Mapping):
        _task_fail(400, "invalid_trace_query")
    raw_nodes = dag.get("nodes")
    raw_edges = dag.get("edges")
    if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list):
        _task_fail(400, "invalid_trace_query")
    if len(raw_nodes) > _TASK_MAX_NODES or len(raw_edges) > _TASK_MAX_EDGES:
        _task_fail(413, "trace_scope_too_large")
    nodes = [copy.deepcopy(dict(n)) for n in raw_nodes if isinstance(n, Mapping)]
    edges = [copy.deepcopy(dict(e)) for e in raw_edges if isinstance(e, Mapping)]
    tentative = [copy.deepcopy(dict(t)) for t in (dag.get("tentative_links") or []) if isinstance(t, Mapping)]
    return nodes, edges, tentative


def _encode_task_cursor(
    identity: Mapping[str, str], *, role: str, sources: tuple[str, ...], limit: int, order: str, offset: int
) -> str:
    payload = {
        "schema": _TASK_CURSOR_SCHEMA,
        "role": role,
        "project_id": identity["project_id"],
        "task_key": identity["task_key"],
        "run_version": identity["run_version"],
        "visibility_epoch": identity["visibility_epoch"],
        "projection_revision": identity["projection_revision"],
        "sources": list(sources),
        "limit": limit,
        "order": order,
        "offset": int(offset),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_task_cursor(
    cursor: str | None,
    identity: Mapping[str, str],
    *,
    role: str,
    sources: tuple[str, ...],
    limit: int,
    order: str,
) -> int:
    if cursor is None:
        return 0
    if not isinstance(cursor, str) or not cursor.strip():
        _task_fail(400, "invalid_trace_cursor")
    if not re.fullmatch(r"[A-Za-z0-9_-]+=*", cursor):
        _task_fail(400, "invalid_trace_cursor")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        if base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") != cursor.rstrip("="):
            _task_fail(400, "invalid_trace_cursor")
        payload = json.loads(raw.decode("utf-8"))
    except TraceTaskError:
        raise
    except Exception:
        _task_fail(400, "invalid_trace_cursor")
    if not isinstance(payload, dict) or payload.get("schema") != _TASK_CURSOR_SCHEMA:
        _task_fail(400, "invalid_trace_cursor")
    offset = payload.get("offset")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        _task_fail(400, "invalid_trace_cursor")
    for key in ("role", "project_id", "task_key", "run_version", "visibility_epoch", "order"):
        if payload.get(key) != (role if key == "role" else identity.get(key) if key != "order" else order):
            _task_fail(400, "invalid_trace_cursor")
    if payload.get("sources") != list(sources) or payload.get("limit") != limit:
        _task_fail(400, "invalid_trace_cursor")
    if payload.get("projection_revision") != identity["projection_revision"]:
        _task_fail(409, "trace_projection_drift")
    if offset % limit != 0:
        _task_fail(400, "invalid_trace_cursor")
    return offset


def _build_node_timed_span_map(nodes: list[dict], spans_by_id: dict[str, dict]) -> dict[str, str | None]:
    mapping: dict[str, str | None] = {}
    for node in nodes:
        node_id = _text(node.get("node_id"))
        if not node_id:
            continue
        span_ids = node.get("span_ids")
        if not isinstance(span_ids, list):
            mapping[node_id] = None
            continue
        timed = [
            sid
            for sid in span_ids
            if isinstance(sid, str)
            and sid in spans_by_id
            and _is_valid_timestamp(spans_by_id[sid].get("ts_ms"))
        ]
        mapping[node_id] = timed[0] if len(timed) == 1 else None
    return mapping


def _derive_page_flows(
    edges: list[dict], nodes: list[dict], page_spans: list[dict], all_spans_by_id: dict[str, dict]
) -> list[dict]:
    page_ids = {str(s.get("span_id")) for s in page_spans if s.get("span_id")}
    node_timed_span = _build_node_timed_span_map(nodes, all_spans_by_id)
    flows: list[dict] = []
    for edge in edges:
        if edge.get("state") != "satisfied":
            continue
        src = node_timed_span.get(str(edge.get("from_endpoint_id") or ""))
        dst = node_timed_span.get(str(edge.get("to_endpoint_id") or ""))
        if src and dst and src in page_ids and dst in page_ids:
            flows.append(
                {
                    "flow_id": str(edge.get("flow_id") or ""),
                    "relation_type": str(edge.get("relation_type") or ""),
                    "from_endpoint_id": src,
                    "to_endpoint_id": dst,
                    "evidence_version": str(edge.get("evidence_version") or ""),
                }
            )
    return flows


def _viewer_task_payload(task: Mapping) -> dict:
    status = task.get("status")
    return {
        "task_key": task.get("task_key"),
        "run_version": task.get("run_version"),
        "title": task.get("title"),
        "status": status if status in _TASK_STATUSES else "unknown",
        "started_at_ms": task.get("started_at_ms"),
        "finished_at_ms": task.get("finished_at_ms"),
        "terminal_source": None,
    }


def _viewer_task_diagnostics(
    diag: Mapping, page_span_count: int, nodes_total: int, edges_total: int, truncated: bool
) -> dict:
    _ = diag
    return {
        "by_source": {},
        "task": {
            "nodes_total": nodes_total,
            "edges_total": edges_total,
            "nodes_returned": nodes_total,
            "edges_returned": edges_total,
            "truncated": bool(truncated),
        },
        "page": {"span_count": page_span_count},
    }


def _project_task_response(
    detail: Mapping,
    *,
    role: str,
    nodes: list[dict],
    edges: list[dict],
    tentative: list[dict],
    page_spans: list[dict],
    page_flows: list[dict],
    pagination: dict,
    sources: tuple[str, ...],
) -> dict:
    raw_diag = detail.get("diagnostics") if isinstance(detail.get("diagnostics"), Mapping) else {}
    if role == "viewer":
        tracks = [
            _keep_mapping_fields(t, _VIEWER_TRACK_FIELDS)
            for t in (detail.get("tracks") or [])
            if isinstance(t, Mapping)
        ]
        spans = [_viewer_task_span_projection(s) for s in page_spans]
        proj_nodes = [_keep_mapping_fields(n, _VIEWER_TASK_NODE_FIELDS) for n in nodes]
        proj_edges = [_keep_mapping_fields(e, _VIEWER_TASK_EDGE_FIELDS) for e in edges]
        flows = [{**f, "evidence_version": "[redacted]"} for f in page_flows]
        markers: list[dict] = []
        tentative_out: list[dict] = []
        task_out = _viewer_task_payload(detail.get("task") or {})
        diag_out = _viewer_task_diagnostics(
            raw_diag, len(spans), len(proj_nodes), len(proj_edges), bool(pagination.get("drifted", False))
        )
    else:
        tracks = [copy.deepcopy(dict(t)) for t in (detail.get("tracks") or []) if isinstance(t, Mapping)]
        spans = page_spans
        proj_nodes = nodes
        proj_edges = edges
        flows = page_flows
        markers = [copy.deepcopy(dict(m)) for m in (detail.get("markers") or []) if isinstance(m, Mapping)]
        tentative_out = tentative
        task_out = copy.deepcopy(dict(detail.get("task") or {}))
        diag_out = copy.deepcopy(dict(raw_diag))
        diag_out["page"] = {
            "span_count": len(spans),
            "unlinked": sum(1 for s in spans if bool(s.get("unlinked", False))),
        }
    return {
        "schema": TRACE_TASK_TIMELINE_SCHEMA,
        "project_id": detail.get("project_id"),
        "visibility_epoch": detail.get("visibility_epoch"),
        "task": task_out,
        "projection_revision": detail.get("projection_revision"),
        "dag": {
            "nodes": [n for n in proj_nodes if n is not None],
            "edges": [e for e in proj_edges if e is not None],
            "tentative_links": tentative_out,
        },
        "tracks": [t for t in tracks if t is not None],
        "spans": [s for s in spans if s is not None],
        "flows": flows,
        "markers": markers,
        "pagination": pagination,
        "diagnostics": diag_out,
    }


def paginate_trace_task_graph(
    detail: Mapping,
    *,
    limit: int = 50,
    order: str = "asc",
    cursor: str | None = None,
    actor_role: str = "owner",
    source_filter: list[str] | tuple[str, ...] | None = None,
) -> dict:
    """Paginate a merged task-graph detail payload while keeping full DAG and same-page flows."""
    _validate_task_detail_size(detail)
    role, sources = _validate_task_role_and_filters(actor_role, source_filter)
    order_val, limit_val = _validate_task_order_and_limit(order, limit)
    assert limit_val is not None
    identity = _extract_task_identity(detail)
    nodes, edges, tentative = _normalize_task_dag(detail)
    filtered_spans = _filter_task_spans(list(detail.get("spans") or []), sources)
    ordered_spans = sorted(filtered_spans, key=lambda s: _task_span_sort_key(s, order_val))
    offset = _decode_task_cursor(
        cursor, identity, role=role, sources=sources, limit=limit_val, order=order_val
    )
    total = len(ordered_spans)
    if offset != 0 and offset >= total:
        _task_fail(400, "invalid_trace_cursor")
    page_spans = ordered_spans[offset : offset + limit_val]
    has_more = (offset + limit_val) < total
    next_cursor = (
        _encode_task_cursor(
            identity, role=role, sources=sources, limit=limit_val, order=order_val, offset=offset + limit_val
        )
        if has_more
        else None
    )
    all_spans_by_id = {str(s.get("span_id")): s for s in ordered_spans if s.get("span_id")}
    page_flows = _derive_page_flows(edges, nodes, page_spans, all_spans_by_id)
    pagination = {
        "limit": limit_val,
        "offset": offset,
        "total": total,
        "next_cursor": next_cursor,
        "has_more": has_more,
        "drifted": False,
        "drift_reason": None,
    }
    return _project_task_response(
        detail,
        role=role,
        nodes=nodes,
        edges=edges,
        tentative=tentative,
        page_spans=page_spans,
        page_flows=page_flows,
        pagination=pagination,
        sources=sources,
    )


def export_chrome_trace_from_task_graph(
    detail: Mapping,
    *,
    projection_revision: str,
    order: str = "asc",
    actor_role: str = "owner",
    source_filter: list[str] | tuple[str, ...] | None = None,
) -> dict:
    """Export Chrome Trace JSON from a task-graph detail payload using DAG edges."""
    _validate_task_detail_size(detail)
    role, sources = _validate_task_role_and_filters(actor_role, source_filter)
    order_val, _ = _validate_task_order_and_limit(order, None)
    identity = _extract_task_identity(detail)
    req_rev = _text(projection_revision)
    if not req_rev:
        _task_fail(400, "invalid_trace_query")
    if req_rev != identity["projection_revision"]:
        _task_fail(409, "trace_projection_drift")
    nodes, edges, _ = _normalize_task_dag(detail)
    filtered_spans = _filter_task_spans(list(detail.get("spans") or []), sources)
    ordered_spans = sorted(filtered_spans, key=lambda s: _task_span_sort_key(s, order_val))
    spans_by_id = {str(s.get("span_id")): s for s in ordered_spans if s.get("span_id")}
    node_timed_span = _build_node_timed_span_map(nodes, spans_by_id)
    events: list[dict] = []
    endpoint_index: dict[str, tuple[int, str]] = {}
    tracks = [
        {"track_id": str(t.get("track_id")), "label": str(t.get("label") or t.get("track_id"))}
        for t in (detail.get("tracks") or [])
        if isinstance(t, Mapping)
    ]
    _export_track_events(tracks, events)
    timed_spans: list[dict] = []
    untimed_count = 0
    for span in ordered_spans:
        if not _is_valid_timestamp(span.get("ts_ms")):
            untimed_count += 1
            continue
        if role == "viewer":
            projected = _viewer_task_span_projection(span)
            if projected is not None:
                timed_spans.append(projected)
        else:
            timed_spans.append(span)
    _export_span_events(timed_spans, events, endpoint_index)
    export_flows = []
    unexported_edges = 0
    for edge in edges:
        if edge.get("state") != "satisfied":
            unexported_edges += 1
            continue
        src = node_timed_span.get(str(edge.get("from_endpoint_id") or ""))
        dst = node_timed_span.get(str(edge.get("to_endpoint_id") or ""))
        if src and dst:
            export_flows.append(
                {
                    "flow_id": str(edge.get("flow_id") or ""),
                    "relation_type": str(edge.get("relation_type") or ""),
                    "from_endpoint_id": src,
                    "to_endpoint_id": dst,
                    "evidence_version": "[redacted]"
                    if role == "viewer"
                    else str(edge.get("evidence_version") or ""),
                }
            )
        else:
            unexported_edges += 1
    _export_flow_events(export_flows, events, endpoint_index)
    result = {
        "schema": CHROME_TRACE_FORMAT,
        "displayTimeUnit": "ms",
        "visibility_epoch": identity["visibility_epoch"],
        "task_scope": {
            "project_id": identity["project_id"],
            "task_key": identity["task_key"],
            "run_version": identity["run_version"],
            "projection_revision": identity["projection_revision"],
            "sources": [] if role == "viewer" else list(sources),
            "order": order_val,
            "counts": {
                "spans": len(timed_spans),
                "untimed": untimed_count,
                "nodes": len(nodes),
                "edges": len(edges),
                "flows": len(export_flows),
                "unexported_edges": unexported_edges,
            },
        },
        "traceEvents": events,
    }
    _validate_task_detail_size(result)
    return result
