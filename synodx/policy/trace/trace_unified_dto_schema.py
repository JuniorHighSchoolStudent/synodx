"""Extracted submodule ``trace_unified_dto_schema`` from ``trace_unified_dto.py``."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections.abc import Mapping, Sequence
from typing import Any
from synodx.policy.trace.trace_unified_helpers import (
    _clean_optional_str,
    _status_badge,
    _text,
    _truncate_text,
    resolve_semantic_title,
)


TRACE_UNIFIED_SCHEMA = "synodx-trace-unified/2"


TRACE_TASKS_UNIFIED_SCHEMA = "synodx-trace-tasks-unified/2"


_VIEWER_HMAC_KEY = secrets.token_bytes(32)


_OPAQUE_PREFIXES = {
    "endpoint": "ep-v", "task": "task-v", "run": "run-v", "flow": "flow-v", "raw": "raw-v", "stage": "stg-v", "lane": "lane-v",
}


_L5_OPAQUE_KEY_RE = re.compile(r"^(?:task|run)-[0-9a-f]{12}$")


_EMPTY_STATE_DEFAULT = {
    "code": "no_trace_records", "title": "当前筛选范围暂无执行轨迹",
    "hint": "发起派发或切换项目/时间窗口后将实时呈现时间线", "action": "switch_project_or_window"}


_CANONICAL_STAGE_IDS = frozenset({"plan", "execute", "audit", "verify", "collab", "spec"})


_CANONICAL_STAGE_META: dict[str, tuple[str, int]] = {
    "plan": ("方案评审", 1), "execute": ("开发执行", 2), "audit": ("跨家族审监", 3), "verify": ("验证与收口", 4), "collab": ("协作与会话", 5), "spec": ("规范与阶段", 6)}


_NON_CANONICAL_STAGE_ORDER_BASE = max(order for _, order in _CANONICAL_STAGE_META.values()) + 1


_CONTROLLED_ROLE_LANE_LABELS: dict[str, str] = {
    "executor": "开发实现", "exec": "开发实现", "author": "开发实现", "cli_dispatch": "开发实现", "reviewer": "代码评审", "review": "代码评审",
    "supervisor": "独立监督", "sup": "独立监督", "advisory": "顾问席（0 票权）", "advisor": "顾问席（0 票权）", "watched_exec": "受控本地执行",
    "plan_review": "计划交叉评审", "mobile_turn": "移动/会话任务", "session_ledger": "移动/会话任务", "project_stage": "项目阶段", "trellis_spec": "规范与契约"}


_STAGE_BY_ROLE: dict[str, str] = {
    "plan_review": "plan", "exec": "execute", "executor": "execute", "author": "execute", "cli_dispatch": "execute", "review": "audit",
    "reviewer": "audit", "sup": "audit", "supervisor": "audit", "audit": "audit", "advisory": "audit", "advisor": "audit",
    "verify": "verify", "watched_exec": "verify", "mobile_turn": "collab", "session_ledger": "collab", "trellis_spec": "spec", "project_stage": "spec"}


_VIEWER_DRIFT_REASONS = frozenset({
    "invalid_cursor", "project_id_changed", "filter_digest_changed", "projection_revision_changed", "source_revisions_changed"})


_TOKEN_USAGE_INT_KEYS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens", "total_tokens")


_VIEWER_USAGE_SOURCES = frozenset({"runtime_reported", "unknown"})


_MODEL_ATTRIBUTION_KEYS = ("pool_id", "selected_model", "configured_model", "observed_model_id", "origin_family", "tier")


_EVIDENCE_REF_KEYS = ("acceptance_receipt", "local_merge_commit", "published_ref", "archive_receipt")


_ROLE_PREFIX_TOKENS = (
    ("ADVISORY", "advisory"), ("ADVISOR", "advisor"), ("EXEC", "exec"), ("REVIEW", "review"),
    ("SUP", "sup"), ("AUDIT", "audit"), ("VERIFY", "verify"), ("WATCHED", "watched_exec"))


def _opaque_id(project_id: str, namespace: str, raw_id: str) -> str:
    """Derive a project-scoped opaque viewer identifier."""
    prefix = _OPAQUE_PREFIXES.get(namespace, "raw-v")
    salt = hmac.new(_VIEWER_HMAC_KEY, f"project:{project_id}".encode("utf-8"), hashlib.sha256).hexdigest()
    digest = hmac.new(salt.encode("utf-8"), f"{namespace}:{raw_id}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{prefix}:{digest[:12]}"


def _redact_raw_ids(project_id: str, raw_ids: Mapping[str, Any]) -> dict[str, Any]:
    return {k: _opaque_id(project_id, "raw", v) if isinstance(v, str) and v else None for k, v in raw_ids.items()}


def _project_task_item(item: Mapping[str, Any], *, viewer: bool, project_id: str | None = None) -> dict[str, Any]:
    pid = str(item.get("project_id") or project_id or "")
    raw_task_id = str(item.get("task_id") or item.get("task_key") or "")
    raw_ids = dict(item.get("raw_ids")) if isinstance(item.get("raw_ids"), Mapping) else {}
    raw_ids.update({k: item[k] for k in ("slice_id", "plan_id") if k not in raw_ids and item.get(k) is not None})
    duration_ms = (
        item.get("duration_ms") if item.get("duration_ms") is not None
        else item.get("observed_duration_ms")
    )
    out: dict[str, Any] = {
        "task_id": _opaque_id(pid, "task", raw_task_id) if (viewer and raw_task_id) else (raw_task_id or None),
        "project_id": pid or None, "semantic_title": resolve_semantic_title(item),
        "status": item.get("status") if isinstance(item.get("status"), str) else None, "status_badge": _status_badge(item.get("status")),
        "stage_progress": item.get("stage_progress") if isinstance(item.get("stage_progress"), Mapping) else None,
        "started_at_ms": item.get("started_at_ms"), "duration_ms": duration_ms,
        "usage_summary": item.get("usage_summary") if isinstance(item.get("usage_summary"), Mapping) else None,
        "projection_revision": _text(item.get("projection_revision")), "raw_ids": _redact_raw_ids(pid, raw_ids) if viewer else raw_ids}
    raw_span_count = item.get("span_count")
    if isinstance(raw_span_count, int) and not isinstance(raw_span_count, bool) and raw_span_count >= 0:
        out["span_count"] = raw_span_count
    if not viewer and isinstance(item.get("s5_evidence"), Mapping):
        refs = {key: _clean_optional_str(item["s5_evidence"].get(key)) for key in _EVIDENCE_REF_KEYS}
        if any(value is not None for value in refs.values()):
            out["s5_evidence"] = refs
    for key in ("task_key", "run_version"):
        val = item.get(key)
        if val is None:
            continue
        text = str(val)
        # L5 viewer opaque tokens are already safe and must pass through unchanged
        # so Tasks -> Timeline round-trips match exactly without leaking raw identity.
        opaque = _L5_OPAQUE_KEY_RE.match(text) is not None
        out[key] = text if (viewer and opaque) else (_opaque_id(pid, key, text) if viewer else text)
        out["raw_ids"][key] = out[key]
    return out


def _task_matches_query(q: str, raw: Mapping, projected: Mapping, pid: str) -> bool:
    fields = (projected.get("semantic_title"), raw.get("title"), raw.get("task_title"),
              raw.get("display_title"), raw.get("task_id"), raw.get("task_key"), raw.get("slice_id"), pid)
    return q in " ".join(str(v or "") for v in fields).lower()


def _tasks_result(raw_tasks_payload: Mapping, tasks: list[dict[str, Any]]) -> dict[str, Any]:
    pagination = raw_tasks_payload.get("pagination") if isinstance(raw_tasks_payload, Mapping) else None
    result: dict[str, Any] = {
        "schema": TRACE_TASKS_UNIFIED_SCHEMA, "tasks": tasks, "total": len(tasks),
        "projection_revision": _text(raw_tasks_payload.get("projection_revision")) if isinstance(raw_tasks_payload, Mapping) else None,
        "empty_state": dict(_EMPTY_STATE_DEFAULT) if not tasks else None}
    if isinstance(pagination, Mapping):
        result.update(pagination=dict(pagination), total=pagination.get("total", len(tasks)))
    return result


def project_unified_trace_tasks(
    raw_tasks_payload: Mapping[str, Any],
    *,
    project_id: str | None = None,
    status_filter: Sequence[str] | None = None,
    query: str | None = None,
    viewer: bool = False,
) -> dict[str, Any]:
    """Project task list items into synodx-trace-tasks-unified/2 with filtering and empty state."""
    raw_list = raw_tasks_payload.get("tasks") if isinstance(raw_tasks_payload, Mapping) else None
    if raw_list is None and isinstance(raw_tasks_payload, Mapping):
        raw_list = raw_tasks_payload.get("items")
    statuses = {s.strip().lower() for s in (status_filter or []) if isinstance(s, str) and s.strip()}
    q = query.strip().lower() if isinstance(query, str) and query.strip() else None
    pid_filter = project_id.strip() if isinstance(project_id, str) and project_id.strip() not in ("", "all") else None
    fallback_pid = str(raw_tasks_payload.get("project_id") or "") if isinstance(raw_tasks_payload, Mapping) else ""
    tasks: list[dict[str, Any]] = []
    for raw in raw_list or []:
        if not isinstance(raw, Mapping):
            continue
        item_pid = str(raw.get("project_id") or fallback_pid)
        if pid_filter and item_pid != pid_filter:
            continue
        if statuses and str(raw.get("status") or "").strip().lower() not in statuses:
            continue
        projected = _project_task_item(raw, viewer=viewer, project_id=item_pid)
        if q and not _task_matches_query(q, raw, projected, item_pid):
            continue
        tasks.append(projected)
    return _tasks_result(raw_tasks_payload, tasks)


def _opt_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _project_drift_reason(value: object, *, viewer: bool) -> str | None:
    if viewer:
        text = _text(value)
        return text if text in _VIEWER_DRIFT_REASONS else None
    return _clean_optional_str(value)


def _project_pagination(value: object, *, viewer: bool) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    cursor = _text(value.get("next_cursor"))
    raw_more = value.get("has_more")
    return {
        "limit": _opt_int(value.get("limit")), "offset": _opt_int(value.get("offset")),
        "total": _opt_int(value.get("total")), "next_cursor": cursor, "has_more": raw_more if isinstance(raw_more, bool) else bool(cursor),
        "drifted": bool(value.get("drifted", False)), "drift_reason": _project_drift_reason(value.get("drift_reason"), viewer=viewer)}


def _role_tokens(record: Mapping[str, Any]) -> tuple[str | None, str | None]:
    role = _text(record.get("role"))
    if role is None and isinstance(record.get("raw_detail"), Mapping):
        role = _text(record["raw_detail"].get("role"))
    if role is None:
        for key in ("track_id", "lane_id"):
            if ":" in (raw_id := _text(record.get(key)) or ""):
                role = raw_id.rsplit(":", 1)[-1].strip().lower() or None
                break
    token = None
    if role is not None:
        low = role.lower()
        if low in _CONTROLLED_ROLE_LANE_LABELS or low in _STAGE_BY_ROLE:
            token = low
        else:
            token = next((tok for prefix, tok in _ROLE_PREFIX_TOKENS if role.upper().startswith(prefix)), None)
    kind = _text(record.get("source_kind"))
    return token, kind.lower() if kind is not None else None


def _mapped_role_value(record: Mapping[str, Any], mapping: Mapping[str, Any]) -> Any:
    return next((mapping[token] for token in _role_tokens(record) if token in mapping), None)


def _project_token_usage(span: Mapping[str, Any], *, viewer: bool) -> dict[str, Any] | None:
    raw = span.get("token_usage")
    if not isinstance(raw, Mapping):
        return None
    out: dict[str, Any] = {}
    for key in _TOKEN_USAGE_INT_KEYS:
        value = raw.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            out[key] = value
    source = _text(raw.get("usage_source"))
    if viewer and source in _VIEWER_USAGE_SOURCES:
        out["usage_source"] = source
    elif not viewer and (cleaned := _clean_optional_str(raw.get("usage_source"))):
        out["usage_source"] = _truncate_text(cleaned, 32)
    return out or None


def _span_dispatch_id(span: Mapping[str, Any]) -> str | None:
    kind = _text(span.get("source_kind"))
    fallback = _text(span.get("source_record_id")) if kind and kind.lower() in ("cli_dispatch", "watched_exec") else None
    return _text(span.get("dispatch_id")) or fallback


def _span_attempt_index(span: Mapping[str, Any]) -> int | None:
    for key in ("raw_attempt_index", "attempt_index"):
        val = span.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 1:
            return val
    match = re.search(r":(\d+)$", _text(span.get("span_id")) or "")
    return int(match.group(1)) if (match and int(match.group(1)) >= 1) else None


def _lookup_explicit_scheduling(span: Mapping[str, Any], explicit_map: Mapping[Any, Any] | None) -> Mapping[str, Any] | None:
    if not isinstance(explicit_map, Mapping):
        return None
    kind, dispatch_id = _text(span.get("source_kind")), _span_dispatch_id(span)
    if not kind or not dispatch_id:
        return None
    group = [(k[2], v) for k, v in explicit_map.items() if isinstance(k, tuple) and len(k) == 3 and k[:2] == (kind, dispatch_id) and isinstance(v, Mapping)]
    if not group or any(v.get("ambiguous") for _, v in group):
        return None
    attempt = _span_attempt_index(span)
    if attempt is not None:
        exact = [v for key, v in group if key == attempt]
        if exact:
            return exact[0]
    # Only a lone unambiguous decision (no competing integer attempts or
    # ambiguous marker) may satisfy a span with a missing attempt_index (M03).
    if len(group) == 1 and (attempt is None or group[0][0] is None):
        return group[0][1]
    return None
