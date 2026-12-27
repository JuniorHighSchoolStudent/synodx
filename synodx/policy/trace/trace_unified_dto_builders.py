"""Extracted submodule ``trace_unified_dto_builders`` from ``trace_unified_dto.py``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from synodx.policy.trace.trace_unified_helpers import (
    _RELATION_LABELS,
    _clean_optional_str,
    _dag_parts,
    _is_valid_ts,
    _resolve_dag_endpoint,
    _sequence_items,
    _text,
)

from synodx.policy.trace.trace_unified_dto_schema import (
    _CANONICAL_STAGE_META,
    _NON_CANONICAL_STAGE_ORDER_BASE,
    _STAGE_BY_ROLE,
    _mapped_role_value,
    _opaque_id,
)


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
