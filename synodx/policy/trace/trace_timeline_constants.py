"""Extracted submodule ``trace_timeline_constants`` from ``trace_timeline_contract.py``."""

from __future__ import annotations

import copy
import math
import re
from collections.abc import Mapping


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


from synodx.runtime.usage_vocab import TOKEN_USAGE_KEYS as _ALL_TOKEN_USAGE_KEYS

_TOKEN_FIELDS = tuple(key for key in _ALL_TOKEN_USAGE_KEYS if key != "total_tokens")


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


def _keep_mapping_fields(item: object, fields: tuple[str, ...]) -> dict | None:
    if not isinstance(item, Mapping):
        return None
    return {key: copy.deepcopy(item.get(key)) for key in fields}
