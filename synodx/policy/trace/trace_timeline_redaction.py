"""Extracted submodule ``trace_timeline_redaction`` from ``trace_timeline_contract.py``."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
from collections.abc import Mapping

from synodx.policy.trace.trace_timeline_constants import (
    _CURSOR_SCHEMA,
    _REDACTED_FLOW_ID,
    _REDACTED_MARKER_ID,
    _REDACTED_PLAN_RECORD_ID,
    _REDACTED_PLAN_SPAN_ID,
    _REDACTED_VIEWER_SPAN_ID,
    _SAFE_CLI_DISPATCH_LABELS,
    _SPAN_METADATA_FIELDS,
    _TOKEN_FIELDS,
    _VIEWER_MARKER_LABELS,
    _VIEWER_SAFE_LABELS,
    _VIEWER_SAFE_TRACK_DISPLAY_LABELS,
    _VIEWER_SPAN_FIELDS,
    _keep_mapping_fields,
    _normalize_s5,
    _text,
    sanitize_scheduling_reason_code,
)
from synodx.policy.trace.trace_timeline_usage import _copy_advisory_only_fields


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
