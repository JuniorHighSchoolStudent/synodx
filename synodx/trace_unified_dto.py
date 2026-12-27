"""Layer 2: unified Chrome Tracing semantic DTO and scheduling-evidence/1 projection."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import secrets
from collections.abc import Mapping, Sequence
from typing import Any

from .trace_timeline_contract import TRACE_SOURCE_KINDS, sanitize_scheduling_reason_code
from .policy.trace_unified_helpers import (
    SCHEDULING_EVIDENCE_MAX_BYTES,
    SCHEDULING_EVIDENCE_SCHEMA,
    _BEARER_RE,
    _FALLBACK_TITLES,
    _INTERNAL_ID_RE,
    _LOWER_SOURCE_KINDS,
    _POSIX_PATH_RE,
    _RELATION_LABELS,
    _SK_SECRET_RE,
    _STATUS_BADGE_MAP,
    _TEMPLATE_TITLE_PREFIX_RE,
    _TITLE_PRIORITY,
    _URL_SECRET_RE,
    _WIN_PATH_RE,
    _clean_optional_str,
    _clean_semantic_text,
    _compact_rejected_summary,
    _dag_parts,
    _fallback_semantic_title,
    _first_semantic_title,
    _is_rejected_title,
    _is_valid_ts,
    _json_size_bytes,
    _owner_lane_label,
    _resolve_dag_endpoint,
    _sequence_items,
    _shrink_scheduling_evidence,
    _status_badge,
    _strip_template_title_prefix,
    _text,
    _truncate_text,
    _unsatisfied_depends_on_flows,
    project_scheduling_evidence,
    resolve_semantic_title,
)

TRACE_UNIFIED_SCHEMA = "synodx-trace-unified/2"
TRACE_TASKS_UNIFIED_SCHEMA = "synodx-trace-tasks-unified/2"

# Process-local ephemeral key; never persisted, logged, or returned.
_VIEWER_HMAC_KEY = secrets.token_bytes(32)
_OPAQUE_PREFIXES = {
    "endpoint": "ep-v", "task": "task-v", "run": "run-v", "flow": "flow-v", "raw": "raw-v", "stage": "stg-v", "lane": "lane-v",
}
# L5 viewer already emits task-<12hex> / run-<12hex> opaque tokens; never re-hash them.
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


def _derive_task_cross_page_flows(payload: Mapping[str, Any], raw_spans: Sequence[Mapping[str, Any]],
                                  known_raw_ids: set[str], *, project_id: str, viewer: bool,
                                  untimed_raw_span_ids: set[str] | None = None) -> list[dict[str, Any]]:
    nodes, edges = _dag_parts(payload)
    if not nodes or not edges:
        return []
    node_raw_spans: dict[str, list[str]] = {}
    for node in nodes:
        node_id = _text(node.get("node_id"))
        if node_id is not None:
            node_raw_spans[node_id] = [sid for sid in _sequence_items(node.get("span_ids")) if isinstance(sid, str) and sid.strip()]
    page_spans_by_id = {str(s["span_id"]): s for s in raw_spans if s.get("span_id")}
    in_page_ids: set[str] = set()
    in_page_pairs: set[tuple[str | None, str | None]] = set()
    for raw in _sequence_items(payload.get("flows")):
        if not isinstance(raw, Mapping):
            continue
        flow_key = _text(raw.get("flow_id"))
        if flow_key is not None:
            in_page_ids.add(flow_key)
        src = _text(raw.get("from_endpoint_id") or raw.get("from_span_id"))
        dst = _text(raw.get("to_endpoint_id") or raw.get("to_span_id"))
        in_page_pairs.add((src, dst))
    raw_flows: list[dict[str, Any]] = []
    for edge in edges:
        state = edge.get("state")
        relation = edge.get("relation_type")
        pending = relation == "depends_on" and state in ("pending", "unknown")
        if state != "satisfied" and not pending:
            continue
        from_node = _text(edge.get("from_endpoint_id") or edge.get("source") or edge.get("from"))
        to_node = _text(edge.get("to_endpoint_id") or edge.get("target") or edge.get("to"))
        src_span, src_on_page = _resolve_dag_endpoint(from_node, node_raw_spans, page_spans_by_id, known_raw_ids)
        dst_span, dst_on_page = _resolve_dag_endpoint(to_node, node_raw_spans, page_spans_by_id, known_raw_ids)
        if pending:
            src_ok = src_span in known_raw_ids and _is_valid_ts(page_spans_by_id.get(src_span, {}).get("ts_ms"))
            dst_ok = dst_span in known_raw_ids and _is_valid_ts(page_spans_by_id.get(dst_span, {}).get("ts_ms"))
            if src_ok and dst_ok:
                continue
        elif src_span in known_raw_ids and dst_span in known_raw_ids:
            continue
        if not src_on_page and not dst_on_page:
            continue
        flow_id = _text(edge.get("flow_id"))
        if flow_id is not None and flow_id in in_page_ids:
            continue
        if (src_span, dst_span) in in_page_pairs:
            continue
        raw_flows.append({"flow_id": edge.get("flow_id"), "from_endpoint_id": src_span, "to_endpoint_id": dst_span,
                          "relation_type": relation, "state": state})
    if not raw_flows:
        return []
    return _project_flows(raw_flows, project_id=project_id, known_raw_span_ids=known_raw_ids,
                          viewer=viewer, keep_empty_endpoints=True,
                          untimed_raw_span_ids=untimed_raw_span_ids)


def _stage_meta(value: object) -> tuple[str | None, int | None]:
    source = value if isinstance(value, Mapping) else {}
    items = _sequence_items(value)
    raw_order = source.get("order") if source else (items[1] if len(items) > 1 else None)
    label = source.get("stage_label") or source.get("label") if source else (items[0] if items else None)
    order = raw_order if isinstance(raw_order, int) and not isinstance(raw_order, bool) else None
    return _clean_optional_str(label), order


def _explicit_stage_meta(payload: Mapping[str, Any]) -> dict[str, tuple[str | None, int | None]]:
    raw = payload.get("stages")
    out: dict[str, tuple[str | None, int | None]] = {}
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            if key is not None and str(key).strip():
                out[str(key).strip()] = _stage_meta(value)
        return out
    for item in _sequence_items(raw):
        if isinstance(item, Mapping) and (sid := _text(item.get("stage_id") or item.get("id"))):
            out[sid] = _stage_meta(item)
    return out


def _dag_group_map(payload: Mapping[str, Any]) -> dict[str, tuple[str, str | None]]:
    out: dict[str, tuple[str, str | None]] = {}
    for node in _dag_parts(payload)[0]:
        gid = _text(node.get("group_id"))
        if gid is None:
            continue
        pair = (gid, _clean_optional_str(node.get("group_label")))
        ids = [_text(node.get("node_id"))]
        ids.extend(sid for sid in _sequence_items(node.get("span_ids")) if isinstance(sid, str) and sid.strip())
        for entry_id in ids:
            if entry_id:
                out[entry_id] = pair
    return out


def _resolve_stage(span: Mapping[str, Any], track: Mapping[str, Any] | None,
                   explicit: Mapping[str, tuple[str | None, int | None]],
                   dag_groups: Mapping[str, tuple[str, str | None]]) -> tuple[str | None, str | None, int | None]:
    span_stage = _text(span.get("stage_id"))
    if span_stage is not None and span_stage in explicit:
        label, order = explicit[span_stage]
        return span_stage, label, order
    group = dag_groups.get(_text(span.get("span_id")) or "")
    if group is not None:
        gid, glabel = group
        label, order = explicit.get(gid, (None, None))
        if label is None and glabel is None and span_stage == gid:
            glabel = _clean_optional_str(span.get("stage_label"))
        return gid, label or glabel or gid, order
    stage_id = span_stage or (_text(track.get("stage_id")) if isinstance(track, Mapping) else None)
    if stage_id is not None:
        label, order = explicit.get(stage_id, (None, None))
        meta = _CANONICAL_STAGE_META.get(stage_id)
        if span_stage is not None:
            stage_label = _clean_optional_str(span.get("stage_label"))
        else:
            stage_label = _clean_optional_str(track.get("stage_label")) if isinstance(track, Mapping) else None
        return stage_id, label or stage_label or (meta[0] if meta else None) or stage_id, order
    classified = _mapped_role_value(span, _STAGE_BY_ROLE) or (_mapped_role_value(track, _STAGE_BY_ROLE) if isinstance(track, Mapping) else None)
    if classified is not None:
        meta = _CANONICAL_STAGE_META.get(classified)
        label, order = explicit.get(classified, (None, None))
        return classified, label or (meta[0] if meta else None) or classified, order if order is not None else (meta[1] if meta else None)
    return None, None, None


def _ensure_stage(stages: dict[str | None, dict[str, Any]], raw_stage: str | None, owner_label: str | None,
                  explicit_order: int | None, first_idx: int) -> dict[str, Any]:
    entry = stages.get(raw_stage)
    if entry is not None:
        return entry
    meta = _CANONICAL_STAGE_META.get(raw_stage) if isinstance(raw_stage, str) else None
    label = owner_label or (meta[0] if meta else None) or ("执行时间线" if raw_stage is None else str(raw_stage))
    if explicit_order is not None:
        order = explicit_order
    elif meta is not None:
        order = meta[1]
    else:
        order = _NON_CANONICAL_STAGE_ORDER_BASE + first_idx
    entry = {"raw_id": raw_stage, "label": label, "order": order, "first": first_idx, "lanes": {}}
    stages[raw_stage] = entry
    return entry


def _build_stage_layout(payload: Mapping[str, Any], raw_spans: Sequence[Mapping[str, Any]], tracks: Sequence[Mapping[str, Any]],
                        *, project_id: str, viewer: bool) -> tuple[list[dict[str, Any]], list[dict[str, str | None]]]:
    explicit = _explicit_stage_meta(payload)
    dag_groups = _dag_group_map(payload)
    track_map: dict[str, Mapping[str, Any]] = {}
    for track in tracks:
        key = _text(track.get("track_id")) or _text(track.get("lane_id"))
        if key is not None:
            track_map[key] = track
    stages: dict[str | None, dict[str, Any]] = {}
    span_keys: list[tuple[str | None, str]] = []
    for idx, span in enumerate(raw_spans):
        raw_lane = _text(span.get("lane_id")) or _text(span.get("track_id")) or "default-lane"
        track = track_map.get(raw_lane)
        raw_stage, owner_label, explicit_order = _resolve_stage(span, track, explicit, dag_groups)
        entry = _ensure_stage(stages, raw_stage, owner_label, explicit_order, idx)
        span_keys.append((raw_stage, raw_lane))
        controlled = _mapped_role_value(span, _CONTROLLED_ROLE_LANE_LABELS)
        lane = entry["lanes"].get(raw_lane)
        if lane is None:
            entry["lanes"][raw_lane] = {"track": track, "controlled": controlled}
        elif lane["controlled"] is None and controlled is not None:
            lane["controlled"] = controlled
    used = {key for entry in stages.values() for key in entry["lanes"]}
    for idx, track in enumerate(tracks):
        key = _text(track.get("track_id")) or _text(track.get("lane_id"))
        if key is None or key in used:
            continue
        raw_stage, owner_label, explicit_order = _resolve_stage(track, None, explicit, {})
        entry = _ensure_stage(stages, raw_stage, owner_label, explicit_order, len(raw_spans) + idx)
        entry["lanes"].setdefault(key, {"track": track, "controlled": _mapped_role_value(track, _CONTROLLED_ROLE_LANE_LABELS)})
        used.add(key)
    ordered = sorted(stages.values(), key=lambda entry: (entry["order"], entry["first"]))
    stage_tracks: list[dict[str, Any]] = []
    stage_ids: dict[str | None, str | None] = {}
    lane_ids: dict[str, str] = {}
    for entry in ordered:
        raw_id = entry["raw_id"]
        if viewer and raw_id is not None:
            if raw_id in _CANONICAL_STAGE_IDS:
                out_id, out_label = raw_id, _CANONICAL_STAGE_META[raw_id][0]
            else:
                out_id, out_label = _opaque_id(project_id, "stage", raw_id), "执行时间线"
        else:
            out_id, out_label = raw_id, ("执行时间线" if viewer else entry["label"])
        stage_ids[raw_id] = out_id
        lanes_out = []
        for lane_key, info in entry["lanes"].items():
            if lane_key not in lane_ids:
                lane_ids[lane_key] = _opaque_id(project_id, "lane", lane_key) if viewer else lane_key
            controlled = info.get("controlled")
            if not viewer and isinstance(info.get("track"), Mapping):
                lane_label = _owner_lane_label(info["track"], controlled)
            else:
                lane_label = controlled if isinstance(controlled, str) else "执行泳道"
            lanes_out.append({"lane_id": lane_ids[lane_key], "lane_label": lane_label})
        stage_tracks.append({"stage_id": out_id, "stage_label": out_label, "order": entry["order"], "lanes": lanes_out})
    assignments = [{"stage_id": stage_ids.get(raw_stage), "lane_id": lane_ids.get(raw_lane)}
                   for raw_stage, raw_lane in span_keys]
    return stage_tracks, assignments


def _span_has_missing_ts(span: Mapping[str, Any]) -> bool:
    return bool(span.get("ts_missing") is True or (isinstance(span.get("raw_detail"), Mapping) and span["raw_detail"].get("ts_missing") is True))


def _project_span_context(span: Mapping[str, Any], *, viewer: bool) -> dict[str, Any] | None:
    """Owner-only slice/task context; viewer always receives None."""
    if viewer:
        return None
    detail = span.get("raw_detail") if isinstance(span.get("raw_detail"), Mapping) else {}

    def pick(name: str) -> object:
        return span.get(name) or detail.get(name)

    ctx: dict[str, Any] = {}
    for name in ("slice_id", "wp_id", "verdict", "error_code", "task_key", "run_version"):
        if (value := _clean_optional_str(pick(name))) is not None:
            ctx[name] = value
    slice_title = _clean_optional_str(pick("slice_title"))
    if slice_title is not None:
        ctx["slice_title"] = _truncate_text(_strip_template_title_prefix(slice_title) or slice_title, 96)
    for name, limit in (("wp_title", 120), ("task_title", 140)):
        if (value := _clean_optional_str(pick(name))) is not None:
            ctx[name] = _truncate_text(value, limit)
    summary = _clean_optional_str(
        span.get("task_summary") or detail.get("task_summary")
        or span.get("summary") or detail.get("summary"))
    if summary is not None:
        ctx["task_summary"] = _truncate_text(summary, 280)
    blockers = span.get("open_blockers")
    if blockers is None:
        blockers = detail.get("open_blockers")
    if (checked := _opt_int(blockers)) is not None:
        ctx["open_blockers"] = checked
    return ctx or None


def _project_span_subtitle(span: Mapping[str, Any], ctx: Mapping[str, Any] | None,
                           *, viewer: bool) -> str | None:
    """Owner-only compact slice/work-package subtitle; viewer always receives None."""
    if viewer or not isinstance(ctx, Mapping):
        return None
    parts: list[str] = []
    for value in (ctx.get("slice_title") or ctx.get("slice_id"), ctx.get("wp_id")):
        if isinstance(value, str) and value and value not in parts:
            parts.append(value)
    return _truncate_text(" · ".join(parts), 96) if parts else None


def _project_span(span: Mapping[str, Any], *, project_id: str, explicit_map: Mapping[Any, Any] | None,
                  viewer: bool, assignment: Mapping[str, Any] | None = None) -> dict[str, Any]:
    raw_span_id = str(span.get("span_id") or "")
    out_span_id = _opaque_id(project_id, "endpoint", raw_span_id) if (viewer and raw_span_id) else (raw_span_id or None)
    evidence = project_scheduling_evidence(_lookup_explicit_scheduling(span, explicit_map), span=span, viewer=viewer)
    raw_ids = {"dispatch_id": _span_dispatch_id(span), "source_kind": span.get("source_kind"), "source_record_id": span.get("source_record_id")}
    cost_raw = span.get("cost_estimate") if isinstance(span.get("cost_estimate"), Mapping) else span.get("cost")
    cost_state = (cost_raw.get("state") or cost_raw.get("cost_source")) if isinstance(cost_raw, Mapping) else None
    cost_usd = (cost_raw.get("usd") if cost_raw.get("usd") is not None else cost_raw.get("cost_usd")) if isinstance(cost_raw, Mapping) else None
    if isinstance(assignment, Mapping):
        stage_id, lane_id = assignment.get("stage_id"), assignment.get("lane_id")
    else:
        stage_id = span.get("stage_id") if isinstance(span.get("stage_id"), str) else None
        lane_id = span.get("lane_id") or span.get("track_id") or None
    role_label = _mapped_role_value(span, _CONTROLLED_ROLE_LANE_LABELS)
    if role_label is None and not viewer:
        raw_label = _clean_optional_str(span.get("role_label"))
        if raw_label and not _is_rejected_title(raw_label, span):
            role_label = raw_label
    model_attribution = evidence_refs = None
    if not viewer:
        detail = span.get("raw_detail") if isinstance(span.get("raw_detail"), Mapping) else {}
        attr = {
            "pool_id": _clean_optional_str(span.get("pool_id") or span.get("backend_pool_id") or span.get("pool") or detail.get("pool")),
            "selected_model": _clean_optional_str(span.get("selected_model") or span.get("model") or span.get("model_id")),
            "configured_model": _clean_optional_str(span.get("configured_model")),
            "observed_model_id": _clean_optional_str(span.get("observed_model_id")),
            "origin_family": _clean_optional_str(span.get("origin_family") or span.get("family") or detail.get("origin_family")),
            "tier": _clean_optional_str(span.get("tier") or span.get("capability_tier") or detail.get("tier")),
        }
        model_attribution = attr if any(value is not None for value in attr.values()) else None
        s5 = span.get("s5_evidence")
        if isinstance(s5, Mapping):
            refs = {key: _clean_optional_str(s5.get(key)) for key in _EVIDENCE_REF_KEYS}
            evidence_refs = refs if any(value is not None for value in refs.values()) else None
    title_record = {key: value for key, value in span.items() if key != "role_label"} if viewer else span
    task_context = _project_span_context(span, viewer=viewer)
    subtitle = _project_span_subtitle(span, task_context, viewer=viewer)
    return {
        "span_id": out_span_id, "stage_id": stage_id, "lane_id": lane_id,
        "semantic_title": resolve_semantic_title(title_record, viewer=viewer),
        "subtitle": subtitle, "task_context": task_context,
        "status": span.get("status") if isinstance(span.get("status"), str) else None,
        "status_badge": _status_badge(span.get("status")),
        "ts_ms": None if _span_has_missing_ts(span) else span.get("ts_ms"), "duration_ms": span.get("duration_ms"),
        "cost": {"state": cost_state or "unknown", "usd": cost_usd}, "scheduling_evidence": evidence,
        "role_label": role_label,
        "token_usage": _project_token_usage(span, viewer=viewer),
        "model_attribution": model_attribution,
        "evidence_refs": evidence_refs,
        "raw_ids": _redact_raw_ids(project_id, raw_ids) if viewer else raw_ids,
    }


def _project_flows(
    raw_flows: Sequence[Any], *, project_id: str, known_raw_span_ids: set[str],
    viewer: bool, keep_empty_endpoints: bool = False,
    untimed_raw_span_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    flows: list[dict[str, Any]] = []
    for raw in raw_flows:
        if not isinstance(raw, Mapping):
            continue
        from_str = _text(raw.get("from_endpoint_id") or raw.get("from_span_id"))
        to_str = _text(raw.get("to_endpoint_id") or raw.get("to_span_id"))
        if not keep_empty_endpoints and not from_str and not to_str:
            continue
        unresolved = from_str is None or to_str is None or (bool(known_raw_span_ids) and (from_str not in known_raw_span_ids or to_str not in known_raw_span_ids))
        if untimed_raw_span_ids is not None and (from_str in untimed_raw_span_ids or to_str in untimed_raw_span_ids):
            unresolved = True
        rel = str(raw.get("relation_type") or raw.get("relation") or "").strip().lower() or None
        raw_flow_id = str(raw.get("flow_id") or "")
        flows.append({
            "flow_id": _opaque_id(project_id, "flow", raw_flow_id) if (viewer and raw_flow_id) else (raw_flow_id or None),
            "from_span_id": _opaque_id(project_id, "endpoint", from_str) if (viewer and from_str) else from_str,
            "to_span_id": _opaque_id(project_id, "endpoint", to_str) if (viewer and to_str) else to_str,
            "relation": rel, "relation_label": _RELATION_LABELS.get(rel, rel) if rel else None,
            "state": raw.get("state") if isinstance(raw.get("state"), str) else None, "unresolved_endpoint": unresolved,
        })
    return flows


def project_unified_trace_timeline(
    raw_timeline_payload: Mapping[str, Any],
    *,
    project_id: str | None = None,
    explicit_scheduling_map: Mapping[Any, Any] | None = None,
    viewer: bool = False,
) -> dict[str, Any]:
    """Project /1 timeline payloads into unified synodx-trace-unified/2."""
    payload = raw_timeline_payload if isinstance(raw_timeline_payload, Mapping) else {}
    pid = str(project_id or payload.get("project_id") or "")
    raw_spans = [s for s in _sequence_items(payload.get("spans")) if isinstance(s, Mapping)]
    raw_tracks = [t for t in _sequence_items(payload.get("tracks")) if isinstance(t, Mapping)]
    known_raw_ids = {str(s["span_id"]) for s in raw_spans if s.get("span_id")}
    untimed_raw_ids = {str(s["span_id"]) for s in raw_spans if s.get("span_id") and _span_has_missing_ts(s)}
    stage_tracks, assignments = _build_stage_layout(
        payload, raw_spans, raw_tracks, project_id=pid, viewer=viewer)
    spans = [
        _project_span(
            s, project_id=pid, explicit_map=explicit_scheduling_map,
            viewer=viewer, assignment=assignments[idx],
        )
        for idx, s in enumerate(raw_spans)
    ]
    payload_flows = [f for f in _sequence_items(payload.get("flows")) if isinstance(f, Mapping)]
    flows = _project_flows(payload_flows, project_id=pid, known_raw_span_ids=known_raw_ids, viewer=viewer,
                           untimed_raw_span_ids=untimed_raw_ids)
    pending = _unsatisfied_depends_on_flows(payload, raw_spans, known_raw_ids)
    existing_ids = {_text(f.get("flow_id")) for f in payload_flows if _text(f.get("flow_id")) is not None}
    existing_pairs = {
        (_text(f.get("from_endpoint_id") or f.get("from_span_id")),
         _text(f.get("to_endpoint_id") or f.get("to_span_id")),
         _text(f.get("relation_type") or f.get("relation")))
        for f in payload_flows
    }
    in_page_pending = []
    cross_pending = []
    for item in pending:
        flow_id = _text(item.get("flow_id"))
        pair = (item.get("from_endpoint_id"), item.get("to_endpoint_id"), "depends_on")
        if flow_id is not None and flow_id in existing_ids:
            continue
        if pair in existing_pairs:
            continue
        (in_page_pending if item.get("in_page") else cross_pending).append(item)
    if in_page_pending:
        flows.extend(_project_flows(
            in_page_pending, project_id=pid, known_raw_span_ids=known_raw_ids, viewer=viewer,
            untimed_raw_span_ids=untimed_raw_ids))
    raw_cross = payload.get("cross_page_flows")
    if isinstance(raw_cross, Sequence) and not isinstance(raw_cross, (str, bytes)) and len(raw_cross) > 0:
        cross_source = [f for f in raw_cross if isinstance(f, Mapping)] + cross_pending
        cross_page_flows = _project_flows(
            cross_source, project_id=pid, known_raw_span_ids=known_raw_ids,
            viewer=viewer, keep_empty_endpoints=True, untimed_raw_span_ids=untimed_raw_ids)
    else:
        cross_page_flows = _derive_task_cross_page_flows(
            payload, raw_spans, known_raw_ids, project_id=pid, viewer=viewer,
            untimed_raw_span_ids=untimed_raw_ids)
    ts_pairs = []
    for s in raw_spans:
        if _span_has_missing_ts(s) or not _is_valid_ts(s.get("ts_ms")):
            continue
        dur = s.get("duration_ms")
        if not isinstance(dur, (int, float)) or isinstance(dur, bool) or not math.isfinite(dur) or dur < 0:
            dur = 0.0
        ts_pairs.append((float(s["ts_ms"]), float(dur)))
    start_ms = min((t for t, _ in ts_pairs), default=None)
    end_ms = max((t + d for t, d in ts_pairs), default=None)
    task_raw = payload.get("task") if isinstance(payload.get("task"), Mapping) else {}
    task_out = _project_task_item({**task_raw, "project_id": pid or task_raw.get("project_id")}, viewer=viewer) if task_raw else None
    projection_revision = _text(payload.get("projection_revision")) or _text(task_raw.get("projection_revision"))
    return {
        "schema": TRACE_UNIFIED_SCHEMA, "task": task_out, "projection_revision": projection_revision,
        "stage_tracks": stage_tracks,
        "time_bounds": {"start_ms": start_ms, "end_ms": end_ms, "duration_ms": (end_ms - start_ms) if (start_ms is not None and end_ms is not None) else None},
        "spans": spans, "flows": flows, "cross_page_flows": cross_page_flows,
        "pagination": _project_pagination(payload.get("pagination"), viewer=viewer),
        "empty_state": dict(_EMPTY_STATE_DEFAULT) if not spans else None,
    }
