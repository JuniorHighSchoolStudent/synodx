"""Layer 5: pluggable trace lane registry and timeline aggregation."""

from __future__ import annotations

import codecs
import copy
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import stat as _stat_mod
from bisect import bisect_left
from collections import deque
from collections.abc import Mapping
from pathlib import Path

from . import dispatch_analytics as _dispatch_analytics
from .cost_quota_policy import (
    COST_ESTIMATE_SCHEMA, derive_usage_total_tokens, resolve_effective_record_cost,
)
from .dispatch_analytics import (
    parse_plan_wp_titles,
    read_dispatch_telemetry_records,
    resolve_telemetry_project_id,
)
from .paths import reject_reparse_chain
from .runtime_usage_extractor import USAGE_SCHEMA as _USAGE_SCHEMA
from .mobile_task_turn_store import (
    TERMINAL_TURN_STATES,
    TURN_SCHEMA,
    resolve_turn_store_dir,
)
from . import plan_cross_review_policy as _plan_cross_review_policy
from .plan_cross_review_policy import PlanCrossReviewPolicyError, round_visibility
from .project_swimlane_topology import (
    ProjectSwimlaneError,
    build_project_swimlane_topology,
)
from .store_plan_cross_review import PLAN_LEDGER_SCHEMA
from .store_session_thread_ledger import (
    SessionThreadLedgerCorruptError,
    load_session_ledger,
)
from .trace_timeline_contract import (
    MAX_EXPORT_FLOWS,
    MAX_EXPORT_SPANS,
    TERMINAL_TRACE_STATUSES,
    TRACE_FLOW_RELATIONS,
    TRACE_SOURCE_KINDS,
    TRACE_SPAN_STATUSES,
    TRACE_TIMELINE_SCHEMA,
    TraceTaskError,
    TraceTimelineError,
    decode_trace_cursor,
    encode_trace_cursor,
    normalize_trace_flow,
    normalize_trace_span,
    redact_trace_timeline_for_viewer,
    sanitize_scheduling_reason_code,
    span_sort_key,
    summarize_task_usage_and_cost,
)
from .trellis_spec_plugin import (
    TRELLIS_PLUGIN_ID,
    index_trellis_workspace,
    resolve_trellis_plugin_state,
)
from .policy.trace_unified_helpers import (
    _duration_value,
    _number,
    _optional_valid_ms,
    _seconds_to_ms,
    _text,
    _trace_consumes_producers,
    _trace_manifest_producer_wps,
    _trace_plan_seconds_ms,
    _trace_span_finished_ms,
    _trace_wp_exports,
    _valid_ms,
)
from .telemetry.trace_audit_hydration import (
    _S5_EVIDENCE_KEYS,
    _trace_apply_dispatch_receipt_telemetry,
    _trace_apply_review_attribution,
    _trace_attach_review_evidence,
    _trace_audit_candidate_score,
    _trace_audit_display_title,
    _trace_audit_record_id,
    _trace_audit_record_verdict,
    _trace_audit_span_id,
    _trace_audit_verdict_status,
    _trace_detail_group_fields,
    _trace_enrich_review_span,
    _trace_manifest_s5_evidence,
    _trace_public_s5_evidence,
    _trace_read_audit_dispatch_receipt,
    _trace_receipt_dispatch_id,
    _trace_resolve_request_relpath,
    _trace_review_attribution,
    _trace_review_finished_ms,
    _trace_task_duration_ms,
)
from .telemetry.trace_plan_closure import (
    _trace_append_plan_stage,
    _trace_append_produces_edges,
    _trace_check_manifest_plan_gate,
    _trace_depends_on_state,
    _trace_exec_wp_spans,
    _trace_plan_candidate_record,
    _trace_plan_root_wps,
    _trace_plan_stage_reviews,
    _trace_plan_stage_root_span,
    _trace_plan_trigger_edges,
    _trace_resolve_plan_inputs,
)

BUILTIN_TRACE_PLUGINS = (
    "builtin.dispatch_telemetry",
    "builtin.mobile_turns",
    "builtin.session_ledger",
    "builtin.plan_cross_review",
    "builtin.project_stages",
    "optional.trellis_spec",
)

_PLUGIN_SOURCE_KIND = {
    "builtin.dispatch_telemetry": "cli_dispatch",
    "builtin.mobile_turns": "mobile_turn",
    "builtin.session_ledger": "session_ledger",
    "builtin.plan_cross_review": "plan_review",
    "builtin.project_stages": "project_stage",
    "optional.trellis_spec": "trellis_spec",
}
_PLUGIN_SOURCE_KINDS = {
    plugin_id: (source_kind,)
    for plugin_id, source_kind in _PLUGIN_SOURCE_KIND.items()
}
_PLUGIN_SOURCE_KINDS["builtin.dispatch_telemetry"] = (
    "cli_dispatch", "watched_exec",
)
_EXTRA_DIAG_KEYS = (
    "complete_scan", "scanned_dirs", "total_request_dirs",
    "conflicting_plan_ids", "version_conflicts", "receipt_mismatches",
    "unsafe_paths", "warnings", "flow_binding_conflicts",
)
_PLAN_STATE_PRIORITY = {
    "approved": 6, "r2_cross": 5, "r1_blind": 4, "frozen": 3, "draft": 2,
}
_PLAN_TS_FIELDS = (
    "frozen_at", "r1_started_at", "submitted_at", "finalized_at",
    "created_at", "updated_at",
)
_CAUSAL_FLOW_LIMIT = 200
_DISPATCH_TRACK_ORDER = (
    "cli_dispatch:exec", "cli_dispatch:review", "cli_dispatch:supervision",
    "cli_dispatch:advisory", "watched_exec",
)
_TRACK_DISPLAY_LABELS = {
    "cli_dispatch:exec": "开发实现",
    "cli_dispatch:review": "代码评审",
    "cli_dispatch:supervision": "独立监督",
    "cli_dispatch:advisory": "顾问席（0 票权）",
    "watched_exec": "受控本地执行",
    "plan_cross_review": "计划交叉评审",
    "mobile_turns": "移动/会话任务",
    "project_stages": "项目阶段",
    "trellis_spec": "规范与契约",
}
_SEMANTIC_BUDGET_TUPLE = (
    80, 64, 256 * 1024, 4 * 1024, 2 * 1024 * 1024,
)
_SEMANTIC_RECENT_TARGET_LIMIT = 100
_SLICE_ID_LABEL_RE = re.compile(
    r"(?i)(?:slice[ _-]?id|切片\s*ID)[`*\s|:：=\-\"']{0,16}"
    r"([A-Za-z0-9][A-Za-z0-9._-]{2,})")
_SLICE_ID_HEADING_RE = re.compile(
    r"^\s*#\s+.*?[:：]\s*`?([A-Za-z0-9][A-Za-z0-9._-]{3,})`?\s*$")
_SEMANTIC_CATALOG_CACHE: dict = {}
_SEMANTIC_CATALOG_CACHE_ORDER: list = []
_SEMANTIC_CATALOG_MAX_ENTRIES = 16
_INTEGRATION_SEMANTIC_TITLE = "跨包集成联调与全链路验收"
_PLUGIN_DIAG_KEY = {
    "builtin.dispatch_telemetry": "dispatch_telemetry",
    "builtin.mobile_turns": "mobile_turns",
    "builtin.session_ledger": "session_ledger",
    "builtin.plan_cross_review": "plan_cross_review",
    "builtin.project_stages": "project_stages",
    "optional.trellis_spec": "trellis_spec",
}
_SEALED_PLAN_STATES = frozenset({
    "r2_cross", "approved", "changes_requested", "superseded", "gc_archived",
})
_MOBILE_STATUS = {
    "completed": "ok", "queued": "not_started", "running": "running",
    "awaiting_approval": "awaiting_approval", "failed": "failed",
    "cancelled": "cancelled", "timed_out": "timed_out", "blocked": "blocked",
}
_STAGE_STATUS = {
    "done": "ok", "complete": "ok", "completed": "ok", "ok": "ok",
    "in_progress": "running", "running": "running", "active": "running",
    "blocked": "blocked", "failed": "failed", "error": "failed",
    "cancelled": "cancelled", "canceled": "cancelled",
    "pending": "not_started", "todo": "not_started",
    "not_started": "not_started", "planned": "not_started",
    "skipped": "not_applicable", "not_applicable": "not_applicable",
    "timed_out": "timed_out", "awaiting_approval": "awaiting_approval",
}
_PLAN_STATE_STATUS = {
    "draft": "not_started", "frozen": "not_started",
    "r1_blind": "running", "r2_cross": "running", "approved": "ok",
    "changes_requested": "failed", "superseded": "cancelled",
    "gc_archived": "cancelled",
}
_PLAN_VERDICT_STATUS = {
    "PASS": "ok", "CHANGES_REQUESTED": "failed", "HOLD": "awaiting_approval",
    "CLEAR": "ok", "CONCERNS": "ok",
}
_SESSION_STATUS_TOKENS = {
    "active": "running", "running": "running", "open": "running",
    "in_progress": "running", "working": "running",
    "pending": "not_started", "queued": "not_started",
    "not_started": "not_started",
    "paused": "paused", "resumable": "paused", "handoff_ready": "paused",
    "suspended": "paused", "deferred": "paused",
    "failed": "failed", "failure": "failed", "error": "failed",
    "errored": "failed",
    "timed_out": "timed_out", "timeout": "timed_out",
    "cancelled": "cancelled", "canceled": "cancelled", "aborted": "cancelled",
    "blocked": "blocked", "awaiting_approval": "awaiting_approval",
    "stale": "stale", "not_applicable": "not_applicable",
    "completed": "ok", "ok": "ok", "success": "ok", "done": "ok",
    "merged": "ok",
}
_SESSION_STATUS_FIELDS = ("status", "state", "lifecycle_state")


def _plugin_diag_key(plugin_id: str) -> str:
    return _PLUGIN_DIAG_KEY.get(plugin_id, plugin_id)


def _empty_diag() -> dict:
    return {"corrupt": 0, "unlinked": 0, "unreadable": 0}


def _plugin_diag(value: object) -> dict:
    out = _empty_diag()
    if isinstance(value, Mapping):
        for key in ("corrupt", "unlinked", "unreadable"):
            item = value.get(key)
            if isinstance(item, int) and not isinstance(item, bool) and item >= 0:
                out[key] = item
        for key in _EXTRA_DIAG_KEYS:
            if key in value:
                out[key] = copy.deepcopy(value.get(key))
    return out


def _track(track_id: str, label: str, plugin_id: str, kind: str = "source",
           display_label: str | None = None) -> dict:
    out = {
        "track_id": track_id,
        "label": label,
        "plugin_id": plugin_id,
        "kind": kind,
    }
    shown = display_label or _TRACK_DISPLAY_LABELS.get(track_id)
    if shown:
        out["display_label"] = shown
    return out


def _marker(marker_id: str, label: str, ts_ms: int | float, severity: str = "info",
            source_kind: str | None = None) -> dict:
    out = {
        "marker_id": marker_id,
        "label": label,
        "ts_ms": ts_ms,
        "severity": severity,
    }
    if source_kind:
        out["source_kind"] = source_kind
    return out


def _flow(flow_id: str, relation: str, from_id: str, to_id: str,
          evidence_version: str) -> dict:
    return {
        "flow_id": flow_id,
        "relation_type": relation,
        "from_endpoint_id": from_id,
        "to_endpoint_id": to_id,
        "evidence_version": evidence_version,
    }


def _dispatch_status(record: Mapping) -> str:
    if bool(record.get("timed_out")):
        return "timed_out"
    semantic = (_text(record.get("semantic_state")) or "").lower()
    if semantic in ("cancelled", "canceled"):
        return "cancelled"
    if semantic == "blocked":
        return "blocked"
    ok = record.get("ok")
    if ok is True:
        return "ok"
    if ok is False:
        return "failed"
    return "unknown"


def _dispatch_identity(record: Mapping, index: int) -> tuple[str, int]:
    dispatch_id = _text(record.get("dispatch_id")) or f"line-{index + 1}"
    attempt = record.get("attempt_index")
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        attempt = index + 1
    return dispatch_id, attempt


def _record_ts_ms(record: Mapping) -> int | float:
    if "ts_ms" in record:
        return _valid_ms(record.get("ts_ms"))
    return _seconds_to_ms(record.get("ts"))


def _dispatch_scheduling(record: Mapping, pool: str | None,
                         attempt: int) -> dict:
    if isinstance(record.get("scheduling_decision"), Mapping):
        out = dict(record.get("scheduling_decision"))
        out["reason_code"] = sanitize_scheduling_reason_code(
            out.get("reason_code"))
        return out
    return {
        "reason_code": sanitize_scheduling_reason_code(
            _text(record.get("error_code"))
            or _text(record.get("semantic_state"))
        ),
        "pool": pool,
        "escalation_level": attempt if bool(record.get("escalated")) else None,
    }


def _binding_metadata(record: Mapping) -> dict:
    out = {}
    for key in ("slice_id", "wp_id", "plan_id", "plan_anchor_digest"):
        text = _text(record.get(key))
        if text is not None:
            out[key] = text
    return out


_REVIEW_ROLE_RE = re.compile(r"^REVIEW(?:[-_\d]|$)")
_SUP_ROLE_RE = re.compile(r"^SUP(?:ERVISOR|ERVISION)?(?:[-_\d]|$)")
_ADVISORY_ROLE_RE = re.compile(r"^ADVISORY(?:[-_\d]|$)")


def _is_advisory_role(role: object) -> bool:
    return bool(_ADVISORY_ROLE_RE.match(str(role or "").strip().upper()))


def _apply_advisory_span_fields(span: dict, role: object = None, *,
                                force: bool = False) -> dict:
    if force or _is_advisory_role(role):
        span["advisory_only"] = True
        span["voting_weight"] = 0
    return span


def _dispatch_track(role: str | None) -> tuple[str, str, str]:
    upper = (role or "").strip().upper()
    if _ADVISORY_ROLE_RE.match(upper):
        return "cli_dispatch:advisory", "CLI Advisory", "顾问席（0 票权）"
    if _REVIEW_ROLE_RE.match(upper):
        return "cli_dispatch:review", "CLI Review", "代码评审"
    if _SUP_ROLE_RE.match(upper):
        return "cli_dispatch:supervision", "CLI Supervision", "独立监督"
    return "cli_dispatch:exec", "CLI Execution", "开发实现"


def _dispatch_span(record: Mapping, index: int, project_id: str, *,
                   track_id: str = "cli_dispatch:exec",
                   catalog: object = None,
                   pricing_table: Mapping | None = None,
                   prior: Mapping | None = None) -> dict:
    dispatch_id, attempt = _dispatch_identity(record, index)
    model = _text(record.get("model"))
    pool = _text(record.get("pool"))
    role = _text(record.get("role"))
    norm = _dispatch_analytics.normalize_telemetry_timestamps(record)
    cost_est = resolve_effective_record_cost(
        record, pricing_table=pricing_table, prior=prior)
    span = {
        "span_id": f"dispatch:{dispatch_id}:{attempt}",
        "track_id": track_id,
        "source_kind": "cli_dispatch",
        "source_record_id": dispatch_id,
        "project_id": _text(record.get("project_id")),
        "label": f"{role or 'dispatch'} {model or ''}".strip(),
        "status": _dispatch_status(record),
        "ts_ms": norm["display_ts_ms"],
        "duration_ms": norm["duration_ms"],
        "unlinked": bool(record.get("unlinked", False)),
        "configured_model": _text(record.get("configured_model")) or model,
        "selected_model": _text(record.get("selected_model")) or model,
        "observed_model_id": _text(record.get("observed_model_id")),
        "is_model_call": True,
        "pool": pool,
        "scheduling_decision": _dispatch_scheduling(
            record, pool, attempt),
        "token_usage": (
            record.get("token_usage")
            if isinstance(record.get("token_usage"), Mapping) else None
        ),
        "cost_estimate": cost_est,
        "raw_detail": {
            "role": record.get("role"),
            "ok": record.get("ok"),
            "semantic_state": record.get("semantic_state"),
            "error_code": record.get("error_code"),
        },
    }
    if norm["finished_at_ms"] is not None:
        span["finished_ts_ms"] = norm["finished_at_ms"]
    span.update(_binding_metadata(record))
    _apply_advisory_span_fields(span, role)
    return _enrich_span_semantics(span, record, catalog)


def _watched_exec_span(record: Mapping, index: int,
                       project_id: str, *, catalog: object = None) -> dict:
    dispatch_id, attempt = _dispatch_identity(record, index)
    pool = _text(record.get("pool"))
    scheduling = _dispatch_scheduling(record, pool, attempt)
    norm = _dispatch_analytics.normalize_telemetry_timestamps(record)
    span = {
        "span_id": f"watched:{dispatch_id}:{attempt}",
        "track_id": "watched_exec",
        "source_kind": "watched_exec",
        "source_record_id": dispatch_id,
        "project_id": _text(record.get("project_id")),
        "label": "Watched Exec",
        "status": _dispatch_status(record),
        "ts_ms": norm["display_ts_ms"],
        "duration_ms": norm["duration_ms"],
        "unlinked": bool(record.get("unlinked", False)),
        "configured_model": None,
        "selected_model": None,
        "observed_model_id": None,
        "is_model_call": False,
        "pool": pool,
        "scheduling_decision": scheduling,
        "raw_detail": {
            "role": record.get("role"),
            "ok": record.get("ok"),
            "semantic_state": record.get("semantic_state"),
            "error_code": record.get("error_code"),
        },
    }
    if norm["finished_at_ms"] is not None:
        span["finished_ts_ms"] = norm["finished_at_ms"]
    span.update(_binding_metadata(record))
    return _enrich_span_semantics(span, record, catalog)


def _dispatch_source_enabled(context: Mapping, kind: str) -> bool:
    source_filter = context.get("source_filter")
    if source_filter is None:
        return True
    allowed = set(source_filter)
    if kind in allowed:
        return True
    plugin_id = "builtin.dispatch_telemetry"
    return plugin_id in allowed or _plugin_diag_key(plugin_id) in allowed


def _dispatch_project_aliases(context: Mapping) -> tuple[str, ...] | None:
    root = Path(context["project_root"])
    requested = context["project_id"]
    canonical = resolve_telemetry_project_id(root)
    if requested == root.name and canonical and canonical != requested:
        return (canonical,)
    return None


def _collect_dispatch_telemetry(context: Mapping) -> dict:
    plugin_id = "builtin.dispatch_telemetry"
    diag_key = _plugin_diag_key(plugin_id)
    snapshot = read_dispatch_telemetry_records(
        context["project_root"], project_id=context["project_id"],
        include_watched_exec=True,
        project_id_aliases=_dispatch_project_aliases(context),
    )
    diag = _plugin_diag(snapshot.get("diagnostics"))
    include_cli = _dispatch_source_enabled(context, "cli_dispatch")
    include_watched = _dispatch_source_enabled(context, "watched_exec")
    pricing_table, public_prior, allow_prior_fallback = _trace_load_pricing_context(
        Path(context["project_root"]), effective=context.get("effective_config"),
        global_config_path=context.get("global_config_path"))
    effective_prior = public_prior if allow_prior_fallback else None
    spans: list[dict] = []
    tracks: dict[str, dict] = {}
    for index, record in enumerate(snapshot.get("records") or []):
        if not isinstance(record, Mapping):
            continue
        kind = _text(record.get("source_kind")) or "cli_dispatch"
        if kind == "mobile_turn":
            continue
        if kind == "watched_exec":
            if not include_watched:
                continue
            spans.append(_watched_exec_span(
                record, index, context["project_id"],
                catalog=context.get("semantic_catalog")))
            tracks["watched_exec"] = _track(
                "watched_exec", "Watched Exec", plugin_id,
                display_label="受控本地执行")
            continue
        if not include_cli:
            continue
        role = _text(record.get("role"))
        track_id, label, display = _dispatch_track(role)
        spans.append(_dispatch_span(
            record, index, context["project_id"], track_id=track_id,
            catalog=context.get("semantic_catalog"),
            pricing_table=pricing_table, prior=effective_prior))
        tracks[track_id] = _track(track_id, label, plugin_id, display_label=display)
    ordered_tracks = [
        tracks[key] for key in _DISPATCH_TRACK_ORDER if key in tracks
    ]
    return {
        "tracks": ordered_tracks,
        "spans": spans,
        "flows": [],
        "markers": [],
        "diagnostics": {diag_key: diag},
    }


def _mobile_status(value: object) -> str:
    text = _text(value)
    if text in TRACE_SPAN_STATUSES:
        return text
    return _MOBILE_STATUS.get(text or "", "unknown")


_MOBILE_TOKEN_FIELDS = (
    "input_tokens", "cached_input_tokens", "output_tokens",
    "reasoning_tokens", "total_tokens",
)


def _mobile_attempt_entries(payload: Mapping) -> list[tuple[int, Mapping]]:
    raw = payload.get("attempt_telemetry")
    if not isinstance(raw, list):
        return []
    entries: list[tuple[int, Mapping]] = []
    for position, item in enumerate(raw):
        if not isinstance(item, Mapping):
            continue
        index = item.get("attempt_index")
        if isinstance(index, bool) or not isinstance(index, int) or index < 1:
            index = position + 1
        entries.append((index, item))
    entries.sort(key=lambda pair: pair[0])
    return entries


def _mobile_attempt_status(attempt: Mapping) -> str:
    if attempt.get("cancelled") is True:
        return "cancelled"
    if attempt.get("timed_out") is True:
        return "timed_out"
    if attempt.get("ok") is True:
        return "ok"
    raw = (_text(attempt.get("status")) or "").lower()
    if raw in TRACE_SPAN_STATUSES:
        return raw
    if attempt.get("error_code") is not None or attempt.get("ok") is False:
        return "failed"
    return "unknown"


def _mobile_attempt_times(attempt: Mapping, fallback_ts_ms: object):
    started_ms = _optional_valid_ms(attempt.get("started_ts_ms"))
    finished_ms = _optional_valid_ms(attempt.get("finished_ts_ms"))
    started = attempt.get("attempt_started_at")
    finished = attempt.get("attempt_finished_at")
    duration = _duration_value(attempt.get("duration_ms"))
    if started_ms is not None:
        ts_ms = float(started_ms)
    elif _number(started) and float(started) >= 0:
        ts_ms = float(started) * 1000.0
    elif _number(finished) and float(finished) >= 0:
        ts_ms = float(finished) * 1000.0
    elif _number(fallback_ts_ms) and float(fallback_ts_ms) >= 0:
        ts_ms = fallback_ts_ms
    else:
        ts_ms = 0.0
    if finished_ms is None and _number(finished) and float(finished) >= 0:
        finished_ms = float(finished) * 1000.0
    if finished_ms is None and duration is not None:
        finished_ms = float(ts_ms) + float(duration)
    if (duration is not None and float(duration) > 0
            and finished_ms is not None
            and float(finished_ms) < float(ts_ms) + float(duration)):
        finished_ms = float(ts_ms) + float(duration)
    if duration is None and finished_ms is not None and finished_ms >= float(ts_ms):
        duration = finished_ms - float(ts_ms)
    return ts_ms, duration, finished_ms


def _mobile_is_model_call(payload: Mapping, status: str) -> bool:
    if payload.get("process_spawned") is False:
        return False
    raw = (_text(payload.get("status")) or "").lower()
    if raw in ("queued", "pending", "not_started"):
        return False
    started = payload.get("started_at")
    attempt_started = payload.get("attempt_started_at")
    if raw == "cancelled" and started is None and attempt_started is None:
        return False
    if status == "not_started":
        return False
    if status == "cancelled":
        return started is not None or attempt_started is not None
    if started is not None or attempt_started is not None:
        return True
    return status != "unknown"


def _mobile_token_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _mobile_executed_attempts(
    attempts: list[tuple[int, Mapping]],
) -> list[tuple[Mapping, Mapping]]:
    executed: list[tuple[Mapping, Mapping]] = []
    for _index, attempt in attempts:
        raw_usage = attempt.get("token_usage")
        usage = raw_usage if isinstance(raw_usage, Mapping) else {}
        if (attempt.get("process_spawned") is True
                or usage.get("usage_source") == "runtime_reported"):
            executed.append((attempt, usage))
    return executed


def _mobile_inclusion_semantics(
    executed: list[tuple[Mapping, Mapping]], count_field: str, flag: str,
) -> tuple[bool, bool]:
    states: list[bool | None] = []
    for _attempt, usage in executed:
        count = usage.get(count_field)
        if not (_mobile_token_int(count) and count > 0):
            continue
        known = usage.get(flag + "_known") is True
        value = usage.get(flag)
        states.append(value if known and isinstance(value, bool) else None)
    if not states or states[0] is None:
        return False, False
    if all(state == states[0] for state in states):
        return states[0], True
    return False, False


def _mobile_aggregate_token_usage(
    attempts: list[tuple[int, Mapping]],
) -> dict:
    executed = _mobile_executed_attempts(attempts)
    totals = {key: None for key in _MOBILE_TOKEN_FIELDS}
    usage_source = "unknown"
    for _attempt, usage in executed:
        if usage.get("usage_source") == "runtime_reported":
            usage_source = "runtime_reported"
        for key in _MOBILE_TOKEN_FIELDS:
            if key == "total_tokens":
                continue
            value = usage.get(key)
            if _mobile_token_int(value):
                totals[key] = value if totals[key] is None else totals[key] + value
    if executed:
        derived = [derive_usage_total_tokens(usage)
                   for _attempt, usage in executed]
        if all(_mobile_token_int(value) for value in derived):
            totals["total_tokens"] = sum(derived)
    cached, cached_known = _mobile_inclusion_semantics(
        executed, "cached_input_tokens", "input_includes_cached")
    reasoning, reasoning_known = _mobile_inclusion_semantics(
        executed, "reasoning_tokens", "output_includes_reasoning")
    return {
        "schema": _USAGE_SCHEMA,
        "usage_source": usage_source,
        **totals,
        "input_includes_cached": cached,
        "input_includes_cached_known": cached_known,
        "output_includes_reasoning": reasoning,
        "output_includes_reasoning_known": reasoning_known,
    }


def _mobile_cost_state(estimate: object) -> tuple[str, float | None]:
    if not isinstance(estimate, Mapping):
        return "unknown", None
    source = estimate.get("cost_source")
    cost = estimate.get("cost_usd")
    if source == "free_tier_policy":
        if _number(cost) and float(cost) == 0.0:
            return "free_tier_policy", 0.0
        return "unknown", None
    if source in ("pricing_table", "public_prior_pricing"):
        if _number(cost) and float(cost) >= 0:
            return source, float(cost)
        return "unknown", None
    if source == "total_tokens_unsplit" and cost is None:
        return "total_tokens_unsplit", None
    return "unknown", None


def _mobile_aggregate_cost_estimate(
    costs: list[object], usage_source: str,
) -> dict:
    items = list(costs) if isinstance(costs, (list, tuple)) else []
    states = [_mobile_cost_state(item) for item in items]
    sources = [source for source, _amount in states]
    known_values = [amount for _source, amount in states if amount is not None]

    def build(source: str, cost_usd: float | None) -> dict:
        return {
            "schema": COST_ESTIMATE_SCHEMA, "usage_source": usage_source,
            "cost_source": source, "cost_usd": cost_usd,
        }

    if not items:
        return build("unknown", None)
    for source in ("free_tier_policy", "pricing_table", "public_prior_pricing"):
        if all(item_source == source for item_source in sources):
            return build(source, round(sum(known_values), 8))
    if all(item_source == "total_tokens_unsplit" for item_source in sources):
        return build("total_tokens_unsplit", None)
    if known_values:
        return build("partial", round(sum(known_values), 8))
    if all(item_source == "unknown" for item_source in sources):
        return build("unknown", None)
    return build("partial", None)


def _mobile_turn_summary(
    attempts: list[tuple[int, Mapping]],
    pricing_table: Mapping | None,
    prior: Mapping | None,
) -> tuple[dict, dict, list[dict]]:
    costs = [
        resolve_effective_record_cost(
            attempt, pricing_table=pricing_table, prior=prior)
        for _index, attempt in attempts
    ]
    usage = _mobile_aggregate_token_usage(attempts)
    covered = [
        cost for (_index, attempt), cost in zip(attempts, costs)
        if attempt.get("process_spawned") is not False
    ]
    cost = _mobile_aggregate_cost_estimate(covered, usage["usage_source"])
    return usage, cost, costs


def _mobile_single_cost(
    payload: Mapping,
    pool: str | None,
    pricing_table: Mapping | None,
    prior: Mapping | None,
) -> dict:
    model = (_text(payload.get("model")) or _text(payload.get("selected_model"))
             or _text(payload.get("frozen_model_id")))
    record = dict(payload)
    record["pool"] = _text(payload.get("pool")) or pool
    record["model"] = model
    return resolve_effective_record_cost(
        record, pricing_table=pricing_table, prior=prior)


def _mobile_span(payload: Mapping, index: int, project_id: str, *,
                 pricing_table: Mapping | None = None,
                 prior: Mapping | None = None) -> dict:
    turn_id = _text(payload.get("turn_id")) or f"turn-{index + 1}"
    status = _mobile_status(payload.get("status"))
    pool = (
        _text(payload.get("selected_pool"))
        or _text(payload.get("preferred_pool"))
    )
    created = payload.get("created_at")
    started = payload.get("started_at")
    ts_ms = _seconds_to_ms(
        started if started is not None else created
    )
    finished = payload.get("finished_at")
    duration_ms = _duration_value(payload.get("duration_ms"))
    if (duration_ms is None and _number(started) and _number(finished)
            and float(started) >= 0 and float(finished) >= 0):
        duration_ms = max(0.0, (float(finished) - float(started)) * 1000.0)
    finished_ts_ms = (
        _seconds_to_ms(finished)
        if _number(finished) and float(finished) >= 0 else None
    )
    attempts = _mobile_attempt_entries(payload)
    if attempts:
        usage, cost_est, _costs = _mobile_turn_summary(
            attempts, pricing_table, prior)
        is_call = False
    else:
        usage = (
            payload.get("token_usage")
            if isinstance(payload.get("token_usage"), Mapping) else None
        )
        cost_est = _mobile_single_cost(payload, pool, pricing_table, prior)
        is_call = _mobile_is_model_call(payload, status)
    span = {
        "span_id": f"turn:{turn_id}",
        "track_id": "mobile_turns",
        "source_kind": "mobile_turn",
        "source_record_id": turn_id,
        "task_id": _text(payload.get("task_id")),
        "stage_id": _text(payload.get("stage_id")),
        "topology_node_id": _text(payload.get("topology_node_id")),
        "project_id": _text(payload.get("project_id")) or project_id,
        "label": f"Turn {turn_id} ({status})",
        "status": status,
        "ts_ms": ts_ms,
        "duration_ms": duration_ms,
        "finished_ts_ms": finished_ts_ms,
        "configured_model": (
            _text(payload.get("frozen_model_id"))
            or _text(payload.get("configured_model"))
        ),
        "selected_model": (
            _text(payload.get("selected_model"))
            or _text(payload.get("frozen_model_id"))
        ),
        "observed_model_id": _text(payload.get("observed_model_id")),
        "is_model_call": is_call,
        "pool": pool,
        "prompt": payload.get("prompt"),
        "scheduling_decision": {
            "reason_code": (
                _text(payload.get("stall_reason"))
                or _text(payload.get("pause_reason"))
            ),
            "pool": pool,
            "escalation_level": None,
        },
        "token_usage": usage,
        "cost_estimate": cost_est,
        "raw_detail": {
            "mode": payload.get("mode"),
            "error_code": payload.get("error_code"),
            "exit_code": payload.get("exit_code"),
            "attempt_count": len(attempts) if attempts else None,
        },
    }
    if finished_ts_ms is None:
        span.pop("finished_ts_ms", None)
    else:
        span["finished_ts_ms"] = finished_ts_ms
    return span


def _mobile_normalized_attempt_usage(attempt: Mapping) -> dict | None:
    raw = attempt.get("token_usage")
    if not isinstance(raw, Mapping):
        return None
    usage = copy.deepcopy(raw)
    total = derive_usage_total_tokens(usage)
    if total is not None:
        usage["total_tokens"] = total
    return usage


def _mobile_attempt_spans(
    payload: Mapping,
    turn_id: str,
    index: int,
    project_id: str,
    pricing_table: Mapping | None,
    prior: Mapping | None,
) -> list[dict]:
    attempts = _mobile_attempt_entries(payload)
    if not attempts:
        return []
    _usage, _cost, costs = _mobile_turn_summary(attempts, pricing_table, prior)
    pool_fallback = (
        _text(payload.get("selected_pool"))
        or _text(payload.get("preferred_pool"))
    )
    model_fallback = (
        _text(payload.get("selected_model"))
        or _text(payload.get("frozen_model_id"))
    )
    root_ts_ms = _seconds_to_ms(
        payload.get("started_at")
        if payload.get("started_at") is not None
        else payload.get("created_at")
    )
    spans: list[dict] = []
    for position, (idx, attempt) in enumerate(attempts):
        attempt_pool = _text(attempt.get("pool")) or pool_fallback
        attempt_model = _text(attempt.get("model")) or model_fallback
        ts_ms, duration_ms, finished_ts_ms = _mobile_attempt_times(
            attempt, root_ts_ms)
        span_id = f"turn:{turn_id}:attempt:{idx}"
        span = {
            "span_id": span_id,
            "track_id": "mobile_turns",
            "source_kind": "mobile_turn",
            "source_record_id": f"{turn_id}:attempt:{idx}",
            "task_id": _text(payload.get("task_id")),
            "stage_id": _text(payload.get("stage_id")),
            "topology_node_id": _text(payload.get("topology_node_id")),
            "project_id": _text(payload.get("project_id")) or project_id,
            "label": f"Attempt {idx}",
            "status": _mobile_attempt_status(attempt),
            "ts_ms": ts_ms,
            "duration_ms": duration_ms,
            "configured_model": attempt_model,
            "selected_model": attempt_model,
            "observed_model_id": _text(attempt.get("observed_model_id")),
            "is_model_call": attempt.get("process_spawned") is True,
            "pool": attempt_pool,
            "scheduling_decision": {
                "reason_code": None,
                "pool": attempt_pool,
                "escalation_level": None,
            },
            "token_usage": _mobile_normalized_attempt_usage(attempt),
            "cost_estimate": costs[position],
            "raw_detail": {
                "attempt_index": idx,
                "attempt_id": attempt.get("attempt_id"),
                "ok": attempt.get("ok"),
                "cancelled": attempt.get("cancelled"),
                "timed_out": attempt.get("timed_out"),
                "process_spawned": attempt.get("process_spawned"),
                "error_code": attempt.get("error_code"),
            },
        }
        if finished_ts_ms is not None:
            span["finished_ts_ms"] = finished_ts_ms
        spans.append(span)
    return spans


def _mobile_attempt_flows(
    turn_id: str, attempts: list[tuple[int, Mapping]],
) -> list[dict]:
    if not attempts:
        return []
    root_id = f"turn:{turn_id}"
    child_ids = [f"turn:{turn_id}:attempt:{idx}" for idx, _ in attempts]
    flows: list[dict] = []
    for child_id in child_ids:
        flows.append(_flow(
            f"turn:{turn_id}:attempt-trigger:{child_id}",
            "triggers", root_id, child_id, "mobile-turn-attempts/1",
        ))
    for prev_id, next_id in zip(child_ids, child_ids[1:]):
        flows.append(_flow(
            f"turn:{turn_id}:attempt-supersedes:{prev_id}:{next_id}",
            "supersedes", prev_id, next_id, "mobile-turn-attempts/1",
        ))
    return flows


def _collect_mobile_turns(context: Mapping) -> dict:
    plugin_id = "builtin.mobile_turns"
    diag_key = _plugin_diag_key(plugin_id)
    diag = _empty_diag()
    spans: list[dict] = []
    flows: list[dict] = []
    pricing_table, public_prior, allow_prior_fallback = _trace_load_pricing_context(
        Path(context["project_root"]), effective=context.get("effective_config"),
        global_config_path=context.get("global_config_path"))
    effective_prior = public_prior if allow_prior_fallback else None
    directory = resolve_turn_store_dir(Path(context["project_root"]))
    if directory.exists() and not directory.is_dir():
        diag["unreadable"] += 1
    elif directory.is_dir():
        for index, path in enumerate(sorted(directory.glob("*.json"))):
            if path.name.startswith("."):
                continue
            if not path.is_file():
                diag["corrupt"] += 1
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                diag["corrupt"] += 1
                continue
            if not isinstance(payload, Mapping) or not _text(payload.get("turn_id")):
                diag["corrupt"] += 1
                continue
            turn_project = _text(payload.get("project_id"))
            if turn_project is not None and turn_project != context["project_id"]:
                continue
            turn_id = _text(payload.get("turn_id"))
            spans.append(_mobile_span(
                payload, index, context["project_id"],
                pricing_table=pricing_table, prior=effective_prior))
            attempts = _mobile_attempt_entries(payload)
            if attempts:
                spans.extend(_mobile_attempt_spans(
                    payload, turn_id, index, context["project_id"],
                    pricing_table, effective_prior))
                flows.extend(_mobile_attempt_flows(turn_id, attempts))
    tracks = (
        [_track("mobile_turns", "Mobile Turns", plugin_id)] if spans else []
    )
    return {
        "tracks": tracks,
        "spans": spans,
        "flows": flows,
        "markers": [],
        "diagnostics": {diag_key: diag},
    }


def _session_span_status(session: Mapping) -> str:
    """Map a session ledger entry to a canonical, closed-set trace status."""
    if not isinstance(session, Mapping):
        return "unknown"
    for key in _SESSION_STATUS_FIELDS:
        value = session.get(key)
        if isinstance(value, str) and value.strip():
            token = value.strip().lower().replace("-", "_")
            return _SESSION_STATUS_TOKENS.get(token, "unknown")
    if session.get("failed") is True or session.get("error") is True:
        return "failed"
    if session.get("paused") is True or session.get("handoff_ready") is True:
        return "paused"
    if session.get("active") is True:
        return "running"
    return "unknown"


def _session_span(session_id: str, session: Mapping, project_id: str) -> dict:
    model = _text(session.get("model"))
    pool = _text(session.get("pool"))
    status = _session_span_status(session)
    return {
        "span_id": f"session:{session_id}",
        "track_id": "session_ledger",
        "source_kind": "session_ledger",
        "source_record_id": session_id,
        "project_id": project_id,
        "label": f"Session {session_id}",
        "status": status,
        "ts_ms": _seconds_to_ms(session.get("registered_at")),
        "duration_ms": None,
        "configured_model": model,
        "selected_model": model,
        "observed_model_id": _text(session.get("observed_model_id")),
        "pool": pool,
        "scheduling_decision": {
            "reason_code": None,
            "pool": pool,
            "escalation_level": None,
        },
        "raw_detail": {
            "pool": pool,
            "model": model,
            "permission_set": session.get("permission_set"),
            "revision": session.get("revision"),
            "session_status": status if status != "unknown" else None,
        },
    }


def _session_markers(ledger: Mapping, project_id: str) -> list[dict]:
    markers: list[dict] = []
    for message in ledger.get("messages") or []:
        if not isinstance(message, Mapping):
            continue
        if _text(message.get("project_id")) != project_id:
            continue
        message_id = _text(message.get("message_id"))
        if message_id is None:
            continue
        markers.append(_marker(
            f"session-message:{message_id}",
            f"message {_text(message.get('status')) or 'unknown'}",
            _seconds_to_ms(message.get("created_at")),
            "info",
            "session_ledger",
        ))
    for intent in ledger.get("intents") or []:
        if not isinstance(intent, Mapping):
            continue
        if _text(intent.get("project_id")) != project_id:
            continue
        intent_id = _text(intent.get("intent_id"))
        if intent_id is None:
            continue
        markers.append(_marker(
            f"session-intent:{intent_id}",
            f"intent {_text(intent.get('status')) or 'unknown'}",
            _seconds_to_ms(intent.get("created_at")),
            "info",
            "session_ledger",
        ))
    return markers


def _collect_session_ledger(context: Mapping) -> dict:
    plugin_id = "builtin.session_ledger"
    diag_key = _plugin_diag_key(plugin_id)
    diag = _empty_diag()
    spans: list[dict] = []
    markers: list[dict] = []
    ledger_path = context.get("session_ledger_path")
    if ledger_path:
        try:
            ledger = load_session_ledger(Path(ledger_path))
        except (SessionThreadLedgerCorruptError, OSError, ValueError):
            diag["corrupt"] += 1
            ledger = None
        if isinstance(ledger, Mapping):
            project_id = context["project_id"]
            sessions = ledger.get("sessions")
            if isinstance(sessions, Mapping):
                for session_id, session in sorted(
                        sessions.items(), key=lambda item: str(item[0])):
                    if not isinstance(session, Mapping):
                        continue
                    if _text(session.get("project_id")) != project_id:
                        continue
                    spans.append(_session_span(str(session_id), session, project_id))
            markers = _session_markers(ledger, project_id)
    tracks = []
    if spans or markers:
        tracks.append(_track("session_ledger", "Session Ledger", plugin_id))
    return {
        "tracks": tracks,
        "spans": spans,
        "flows": [],
        "markers": markers,
        "diagnostics": {diag_key: diag},
    }


def _safe_resolve(path: Path, root_real: Path | None) -> Path | None:
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if root_real is not None:
        try:
            if not resolved.is_relative_to(root_real):
                return None
        except (OSError, ValueError):
            return None
    return resolved


def _read_json_file(path: Path, root_real: Path | None, diagnostics: dict,
                    source_files: list, *, require_dict: bool = False) -> object:
    try:
        present = path.exists() or path.is_symlink()
    except OSError:
        present = True
    if not present:
        return None
    resolved = _safe_resolve(path, root_real)
    if resolved is None:
        diagnostics["unsafe_paths"].append(str(path))
        return None
    if not resolved.is_file():
        diagnostics["unreadable"] += 1
        return None
    try:
        payload = json.loads(resolved.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        diagnostics["corrupt"] += 1
        return None
    if require_dict and not isinstance(payload, dict):
        diagnostics["corrupt"] += 1
        return None
    source_files.append(str(resolved))
    return payload


def _sanitize_semantic_title(value: object, *, max_len: int = 120) -> str | None:
    """WP-S1 shared contract, with a compatible fallback before WP-S1 lands."""
    func = getattr(_dispatch_analytics, "sanitize_semantic_title", None)
    if func is not None:
        return func(value, max_len=max_len)
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    text = re.sub(r"^[#*\-\s]+", "", text)
    text = re.sub(r"[A-Za-z]:[\\/][^\s]+", "[path]", text)
    text = re.sub(r"(?:/(?:Users|home|tmp)/[^\s]+)", "[path]", text)
    text = re.sub(r"\bsk-[A-Za-z0-9_-]{6,}\b", "[redacted]", text)
    text = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [redacted]", text)
    text = re.sub(
        r"(?i)\b(api_key|token)\s*=\s*[^\s]+", r"\1=[redacted]", text)
    text = " ".join(text.split())
    if not text:
        return None
    if len(text) > max_len:
        text = text[: max(0, max_len - 1)].rstrip() + "…"
    return text or None


_DISPLAY_TITLE_BOILERPLATE_PREFIXES = (
    r"最终锚点关闭复核（[^）]*）[：:]\s*",
    r"最终锚点关闭复核[：:]\s*",
    r"冻结实施计划\s+v\d+(?:\.\d+)*[：:]\s*",
    r"P\d+\s*切片方案\s+v\d+(?:\.\d+)*[：:]\s*",
)
_INTEGRATION_DISPLAY_TITLE = "跨包集成验收"
_INTEGRATION_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])__integration__(?![A-Za-z0-9_])")
_AUDIT_ROLE_RE = re.compile(
    r"^(?:REVIEW|SUP(?:ERVISOR|ERVISION)?|ADVISORY)(?:[-_\d]|$)")


def _clean_display_title_text(value: object) -> str:
    """One-way clean of a display title; never returns the raw unsafe text."""
    text = _text(value)
    if text is None:
        return ""
    text = text.replace("`", "")
    stripped = True
    while stripped:
        stripped = False
        for pattern in _DISPLAY_TITLE_BOILERPLATE_PREFIXES:
            match = re.match(pattern, text)
            if match:
                text = text[match.end():]
                stripped = True
    text = _INTEGRATION_TOKEN_RE.sub(_INTEGRATION_DISPLAY_TITLE, text)
    text = " ".join(text.split())
    return _sanitize_semantic_title(text) or ""


def _format_concise_display_title(
    span: Mapping, record: Mapping, *, task_title: str | None,
    wp_title: str | None, slice_title: str | None,
) -> str:
    """Pick a concise, sanitized display title with exact audit boundaries."""
    clean_wp = _clean_display_title_text(wp_title)
    clean_task = _clean_display_title_text(task_title)
    clean_slice = _clean_display_title_text(slice_title)
    raw_wp_id = _text(span.get("wp_id")) or _text(record.get("wp_id"))
    clean_wp_id = _clean_display_title_text(raw_wp_id)
    raw_detail = span.get("raw_detail")
    rd = raw_detail if isinstance(raw_detail, Mapping) else {}
    role_str = str(
        span.get("role") or record.get("role") or rd.get("role") or ""
    ).strip().upper()
    track_str = str(span.get("track_id") or "").strip().lower()
    is_audit = (
        track_str in (
            "cli_dispatch:review", "cli_dispatch:supervision",
            "cli_dispatch:advisory",
        )
        or bool(_AUDIT_ROLE_RE.match(role_str))
    )
    if is_audit:
        if (raw_wp_id == "__integration__"
                or clean_wp == _INTEGRATION_DISPLAY_TITLE):
            candidate = _INTEGRATION_DISPLAY_TITLE
        elif clean_wp:
            if clean_wp_id and not re.match(
                    rf"^{re.escape(clean_wp_id)}(?![A-Za-z0-9_])", clean_wp):
                candidate = f"{clean_wp_id} · {clean_wp}"
            else:
                candidate = clean_wp
        elif clean_task:
            candidate = clean_task
        elif clean_slice:
            candidate = clean_slice
        else:
            candidate = _clean_display_title_text(span.get("label"))
    else:
        if clean_task and clean_task != clean_wp_id:
            candidate = clean_task
        elif (raw_wp_id == "__integration__"
              or clean_wp == _INTEGRATION_DISPLAY_TITLE):
            candidate = _INTEGRATION_DISPLAY_TITLE
        elif clean_wp:
            candidate = clean_wp
        elif clean_slice:
            candidate = clean_slice
        else:
            candidate = _clean_display_title_text(span.get("label"))
    return _clean_display_title_text(candidate)


def _decode_utf8_head_strict(raw: bytes, *, truncated: bool) -> str:
    func = getattr(_dispatch_analytics, "decode_utf8_head_strict", None)
    if func is not None:
        return func(raw, truncated=truncated)
    if truncated:
        decoder = codecs.getincrementaldecoder("utf-8")("strict")
        return decoder.decode(raw, final=False)
    return raw.decode("utf-8", "strict")


def _extract_markdown_heading_from_head(raw: bytes, *, truncated: bool,
                                        max_len: int = 120) -> str | None:
    """Shared 4KB-head heading parser; unclosed YAML frontmatter -> None."""
    func = getattr(_dispatch_analytics, "extract_markdown_heading_from_head", None)
    if func is not None:
        return func(raw, truncated=truncated, max_len=max_len)
    try:
        text = _decode_utf8_head_strict(raw, truncated=truncated)
    except UnicodeDecodeError:
        return None
    lines = text.splitlines()
    if lines and lines[0].lstrip("\ufeff").strip() == "---":
        close = next(
            (i for i, line in enumerate(lines[1:], 1)
             if line.strip() == "---"), None)
        if close is None:
            return None
        lines = lines[close + 1:]
    for line in lines:
        match = re.match(r"^#{1,6}\s+(.+?)\s*$", line)
        if match:
            return _sanitize_semantic_title(match.group(1), max_len=max_len)
    return None


def _dual_base_candidate_status(candidate: Path, root: Path):
    """Return (fingerprint status, eligible path entry) for one base candidate."""
    try:
        if not candidate.exists() and not candidate.is_symlink():
            return (str(candidate), None, None), None
        reject_reparse_chain(candidate)
        resolved = candidate.resolve()
        if resolved.exists():
            st = resolved.stat()
            status = (str(resolved), st.st_mtime_ns, st.st_size)
        else:
            status = (str(candidate), None, None)
            return status, None
    except (OSError, ValueError, RuntimeError):
        return (str(candidate), None, None), None
    if not resolved.is_relative_to(root) or not resolved.is_file():
        return status, None
    return status, (candidate, str(resolved))


def _resolve_dual_base_relpath(req_dir: Path, project_root: Path,
                               raw_path: object, *,
                               budget: dict | None = None) -> Path | None:
    """Resolve a relative manifest path against both bases; abstain on conflict."""
    text = _text(raw_path)
    if text is None:
        return None
    text = text.replace("\\", "/")
    if (not text or "\x00" in text or text.startswith("/")
            or re.match(r"^[A-Za-z]:", text)):
        return None
    try:
        rel_path = Path(text)
    except (OSError, ValueError):
        return None
    if rel_path.is_absolute() or ".." in text.split("/"):
        return None
    cache = budget.get("trace_json_cache") if budget is not None else None
    cache_key = ("_dual_rel", req_dir, project_root, text)
    if isinstance(cache, dict) and cache_key in cache:
        resolved, statuses = cache[cache_key]
        if budget is not None:
            budget["fingerprint"].extend(statuses)
        return resolved
    root = project_root.resolve()
    found: list[tuple[Path, str]] = []
    statuses: list[tuple] = []
    for base in (req_dir, project_root):
        path = base / rel_path
        status, entry = _dual_base_candidate_status(path, root)
        statuses.append(status)
        if entry is not None:
            found.append(entry)
    if budget is not None:
        budget["fingerprint"].extend(statuses)
    resolved = None
    if found and len({real for _, real in found}) == 1:
        resolved = found[0][0]
    if isinstance(cache, dict):
        cache[cache_key] = (resolved, statuses)
    return resolved


def _record_fingerprint(path: Path, project_root: Path, budget: dict) -> None:
    try:
        reject_reparse_chain(path)
        resolved = path.resolve()
        if not resolved.is_relative_to(project_root.resolve()):
            return
        st = resolved.stat()
    except (OSError, ValueError, RuntimeError):
        return
    budget["fingerprint"].append((str(resolved), st.st_mtime_ns, st.st_size))


def _safe_read_catalog_bytes(path: Path, project_root: Path, budget: dict,
                             *, max_bytes: int) -> tuple[bytes, bool] | None:
    """Fail-safe bounded read with a strict unbuffered physical byte cap."""
    try:
        reject_reparse_chain(path)
        resolved = path.resolve()
        if not resolved.is_relative_to(project_root.resolve()):
            return None
        if not resolved.is_file():
            return None
        parent = str(resolved.parent)
        used = budget["files_per_dir"].get(parent, 0)
        if used >= budget["max_files_per_dir"]:
            budget["truncated"] = True
            return None
        remaining = budget["max_total_bytes"] - budget["bytes_read"]
        st_pre = resolved.stat()
        preread = min(st_pre.st_size, max_bytes)
        if remaining <= 0 or preread > remaining:
            budget["truncated"] = True
            budget["exhausted"] = True
            return None
        budget["files_per_dir"][parent] = used + 1
    except (OSError, ValueError, RuntimeError):
        return None
    fd = None
    try:
        # os.open + os.read avoids BufferedReader's 8KB prefetch: each physical
        # read is capped by the still-available budget, so the OS can never
        # pull more than max_total_bytes across all catalog files.
        fd = os.open(resolved, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        st = os.fstat(fd)
        if not _stat_mod.S_ISREG(st.st_mode):
            return None
        truncated = st.st_size > max_bytes
        chunks: list[bytes] = []
        got = 0
        while got < preread:
            chunk = os.read(fd, min(preread - got, remaining - got))
            if not chunk:
                break
            chunks.append(chunk)
            got += len(chunk)
        raw = b"".join(chunks)
    except (OSError, ValueError, RuntimeError):
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    budget["bytes_read"] += len(raw)
    budget["fingerprint"].append((str(resolved), st.st_mtime_ns, st.st_size))
    return raw, truncated


_CATALOG_JSON_MISSING = object()


def _catalog_json_remember(cache: object, path: Path,
                           payload: Mapping | None) -> dict | None:
    if isinstance(cache, dict):
        cache[path] = _CATALOG_JSON_MISSING if payload is None else payload
    return None if payload is None else payload


def _read_catalog_json(path: Path, project_root: Path,
                       budget: dict) -> dict | None:
    cache = budget.get("trace_json_cache")
    if isinstance(cache, dict) and path in cache:
        cached = cache[path]
        return None if cached is _CATALOG_JSON_MISSING else cached
    got = _safe_read_catalog_bytes(
        path, project_root, budget, max_bytes=budget["max_plan_bytes"])
    if got is None:
        return _catalog_json_remember(cache, path, None)
    raw, truncated = got
    if truncated:
        budget["truncated"] = True
        return _catalog_json_remember(cache, path, None)
    try:
        payload = json.loads(raw.decode("utf-8", "strict"))
    except (UnicodeDecodeError, ValueError):
        return _catalog_json_remember(cache, path, None)
    if not isinstance(payload, Mapping):
        return _catalog_json_remember(cache, path, None)
    if isinstance(cache, dict):
        cache[path] = payload
    return payload


def _slice_identity_token_allowed(token: str) -> bool:
    """Only explicit slice identities count; versions and file/WP ids do not."""
    if re.match(r"(?i)^v\d", token):
        return False
    lowered = token.lower()
    if "plan-frozen" in lowered or lowered.startswith("plan-"):
        return False
    # Reject WP/round identifiers such as F2-R1-004 or TSR-S1-R1-003.
    if re.match(r"^[A-Za-z]{1,4}\d*(?:-[A-Za-z]{1,4}\d*)+-\d+$", token):
        return False
    return True


def _extract_slice_ids_from_text(text: str, *,
                                 allow_heading: bool = False) -> set:
    found: set = set()
    for line in text.splitlines():
        for match in _SLICE_ID_LABEL_RE.finditer(line):
            found.add(match.group(1))
        if allow_heading and re.match(r"^#\s+", line):
            for match in _SLICE_ID_HEADING_RE.finditer(line):
                token = match.group(1)
                if _slice_identity_token_allowed(token):
                    found.add(token)
    return found


def _parse_plan_markdown_titles(raw_bytes: bytes) -> dict:
    out = {
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "slice_title": None,
        "slice_ids": [],
        "wp_titles": {},
    }
    try:
        text = raw_bytes.decode("utf-8-sig", "strict")
    except UnicodeDecodeError:
        return out
    out["slice_ids"] = sorted(
        _extract_slice_ids_from_text(text, allow_heading=True))
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        close = next(
            (i for i, line in enumerate(lines[1:], 1)
             if line.strip() == "---"), None)
        if close is not None:
            lines = lines[close + 1:]
    for line in lines:
        match = re.match(r"^#\s+(.+?)\s*$", line)
        if match:
            out["slice_title"] = _sanitize_semantic_title(match.group(1))
            break
    parsed_wp_titles = parse_plan_wp_titles(text)
    if isinstance(parsed_wp_titles, Mapping):
        out["wp_titles"] = dict(parsed_wp_titles)
    return out


def _parse_implement_jsonl_titles(raw_bytes: bytes) -> dict[str, dict[str, str]]:
    """Extract optional sanitized title and summary per WP from implement.jsonl."""
    try:
        text = raw_bytes.decode("utf-8-sig", "strict")
    except UnicodeDecodeError:
        return {}
    out: dict[str, dict[str, str]] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(item, Mapping):
            continue
        raw_wp = _text(item.get("wp_id"))
        if not raw_wp:
            continue
        wp_key = "__integration__" if raw_wp.lower() == "__integration__" else raw_wp.upper()
        entry: dict[str, str] = {}
        title = _sanitize_semantic_title(item.get("title"))
        summary = _sanitize_semantic_title(item.get("summary"))
        if title:
            entry["title"] = title
        if summary:
            entry["summary"] = summary
        if entry:
            out[wp_key] = entry
    return out


_TASK_QUERY_STATUSES = frozenset(
    {
        "succeeded",
        "failed",
        "cancelled",
        "running",
        "queued",
        "paused",
        "blocked",
        "unknown",
    }
)
_VIEWER_HMAC_KEY = secrets.token_bytes(32)
_ISO_TZ_RE = re.compile(r"(?:Z|[+-]\d{2}:?\d{2})$", re.IGNORECASE)


def _trace_task_error(status: int, code: str) -> TraceTaskError:
    return TraceTaskError(status, code)


def _trace_actor_role(actor: object) -> str:
    if isinstance(actor, Mapping):
        role = _text(actor.get("role")) or "viewer"
    else:
        role = _text(getattr(actor, "role", None)) or _text(actor) or "viewer"
    low = role.lower()
    return low if low in {"owner", "operator", "viewer"} else "viewer"


def _trace_actor_scope_version(actor: object) -> str:
    if not isinstance(actor, Mapping):
        return ""
    for key in ("auth_version", "grant_version", "scope_version", "scope"):
        val = actor.get(key)
        if isinstance(val, (str, int, float)) and not isinstance(val, bool):
            text = str(val).strip()
            if text:
                return f"{key}={text}"
    return ""


def _trace_visibility_epoch(project_id: str, actor: object) -> str:
    role = _trace_actor_role(actor)
    actor_id = ""
    if isinstance(actor, Mapping):
        actor_id = _text(actor.get("actor_id")) or _text(actor.get("subject")) or ""
    else:
        actor_id = _text(getattr(actor, "actor_id", None)) or _text(getattr(actor, "subject", None)) or ""
    scope = _trace_actor_scope_version(actor)
    msg = f"vis-v1|{project_id}|{actor_id}|{role}|{scope}".encode("utf-8")
    digest = hmac.new(_VIEWER_HMAC_KEY, msg, hashlib.sha256).hexdigest()
    return f"epoch-{digest[:16]}"


def _trace_opaque_key(namespace: str, raw_value: str, salt: str) -> str:
    msg = f"{salt}|{namespace}|{raw_value}".encode("utf-8")
    digest = hmac.new(_VIEWER_HMAC_KEY, msg, hashlib.sha256).hexdigest()
    return f"{namespace}-{digest[:12]}"


def _trace_normalize_status(value: object) -> str:
    raw = (_text(value) or "").lower()
    if raw in {"completed", "ok", "success", "succeeded"}:
        return "succeeded"
    if raw in {"canceled", "cancelled"}:
        return "cancelled"
    if raw in {"awaiting_approval", "blocked"}:
        return "blocked"
    return raw if raw in _TASK_QUERY_STATUSES else "unknown"


def _trace_parse_ts_ms(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if not math.isfinite(num) or num < 0:
            return None
        return int(round(num * 1000))
    text = _text(value)
    if not text or not _ISO_TZ_RE.search(text):
        return None
    from datetime import datetime

    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        return None
    ms = int(round(dt.timestamp() * 1000))
    return ms if ms >= 0 else None


def _trace_encode_cursor(payload: Mapping) -> str:
    raw = json.dumps(dict(payload), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return codecs.encode(raw, "base64").decode("ascii").strip()


def _trace_decode_cursor(cursor: object, expected_scope: str) -> dict:
    text = _text(cursor)
    if not text:
        raise _trace_task_error(400, "invalid_trace_cursor")
    try:
        raw = codecs.decode(text.encode("ascii"), "base64")
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise _trace_task_error(400, "invalid_trace_cursor") from exc
    if not isinstance(data, Mapping) or data.get("scope") != expected_scope:
        raise _trace_task_error(400, "invalid_trace_cursor")
    return dict(data)


def _trace_turn_dir_is_project_exclusive(store_dir: Path, root: Path, project_id: str) -> bool:
    try:
        reject_reparse_chain(store_dir)
        expected = resolve_turn_store_dir(root).resolve()
        actual = store_dir.resolve()
    except (OSError, ValueError, RuntimeError):
        return False
    return actual == expected and expected.parent.name == ".runtime" and bool(project_id)


def _trace_turn_parent_binding(payload: Mapping) -> tuple[str, str | None] | None | tuple[()]:
    req_vals = {
        v for v in (_text(payload.get("parent_request_id")), _text(payload.get("request_id")))
        if v is not None
    }
    run_vals = {
        v for v in (_text(payload.get("parent_run_id")), _text(payload.get("run_id")))
        if v is not None
    }
    if not req_vals:
        return None
    if len(req_vals) > 1 or len(run_vals) > 1:
        return ()
    req_id = next(iter(req_vals))
    run_id = next(iter(run_vals)) if run_vals else None
    return (req_id, run_id)


def _trace_attach_turn_tasks_to_manifests(
    turn_tasks: list[dict],
    manifest_tasks: list[dict],
) -> list[dict]:
    roots: list[dict] = []
    manifests: list[dict] = []
    for task in manifest_tasks:
        task_copy = dict(task)
        req_id = _text(task_copy.pop("_request_id", None))
        if req_id is not None:
            task_copy["_request_id"] = req_id
        manifests.append(task_copy)
    for task in turn_tasks:
        task_copy = dict(task)
        parent = task_copy.pop("_parent", None)
        if parent is None:
            roots.append(task_copy)
            continue
        if not isinstance(parent, tuple) or len(parent) != 2:
            continue
        req_id, run_id = parent
        matches = [
            m for m in manifests
            if m.get("_request_id") == req_id
            and (run_id is None or m.get("run_version") == run_id)
        ]
        if len(matches) == 1:
            target = matches[0]
            spans = list(target.get("spans") or [])
            spans.extend(task_copy.get("spans") or [])
            target["spans"] = spans
            edges = list(target.get("edges") or [])
            seen = {
                (
                    edge.get("from_endpoint_id"),
                    edge.get("to_endpoint_id"),
                    edge.get("relation_type"),
                    edge.get("flow_id"),
                )
                for edge in edges if isinstance(edge, Mapping)
            }
            for edge in task_copy.get("edges") or []:
                if not isinstance(edge, Mapping):
                    continue
                key = (
                    edge.get("from_endpoint_id"),
                    edge.get("to_endpoint_id"),
                    edge.get("relation_type"),
                    edge.get("flow_id"),
                )
                if key in seen:
                    continue
                seen.add(key)
                edges.append(dict(edge))
            target["edges"] = edges
    for m in manifests:
        m.pop("_request_id", None)
    return roots + manifests


def _trace_process_matches(pid: object, created_ns: object) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if isinstance(created_ns, bool) or not isinstance(created_ns, int) or created_ns <= 0:
        return False
    from .watchdog_runtime_telemetry import _pid_create_time_ns, is_pid_alive

    if not is_pid_alive(pid):
        return False
    actual = _pid_create_time_ns(pid)
    if isinstance(actual, bool) or not isinstance(actual, int) or actual <= 0:
        return False
    return actual == created_ns


def _trace_turn_time_ms(value: object) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        num = float(value)
        if math.isfinite(num) and num >= 100000000000:
            return int(round(num))
    return _trace_parse_ts_ms(value)


def _trace_turn_has_valid_running_lease(
    payload: Mapping,
    root: Path,
    store_dir: Path,
    project_id: str,
) -> bool:
    import time

    if not isinstance(payload, Mapping):
        return False
    pid_text = _text(project_id)
    if not pid_text:
        return False
    attempt_id = _text(payload.get("attempt_id"))
    session_id = _text(payload.get("session_id"))
    if not attempt_id or not session_id:
        return False
    if payload.get("finished_at") is not None:
        return False
    try:
        from .scheduler_instance_lease import (
            LeaseError,
            lease_journal_dir,
            lease_state_path,
            peek_lease_state,
        )
        from .mobile_task_executor_process import (
            load_registered_attempt_launch,
            resolve_attempt_launch_path,
        )
        from .watchdog_runtime_telemetry import (
            _pid_create_time_ns,
            is_pid_alive,
        )

        root_real = root.resolve()
        state_path = lease_state_path(store_dir)
        epochs_path = lease_journal_dir(store_dir) / "epochs.json"
        launch_path = resolve_attempt_launch_path(root, attempt_id)
        for path in (state_path, epochs_path, launch_path):
            reject_reparse_chain(path)
            if not path.is_file():
                return False
        lease = peek_lease_state(store_dir, project_id=pid_text)
        if not isinstance(lease, Mapping):
            return False
        if lease.get("state") != "active" or _text(lease.get("project_id")) != pid_text:
            return False
        if lease.get("released_at") is not None or lease.get("revoked_at") is not None:
            return False
        if lease.get("lease_clock_source") != "wall_utc_epoch_sec":
            return False
        expires = lease.get("lease_expires_at")
        if not _number(expires) or float(expires) <= time.time():
            return False
        lease_epoch = lease.get("epoch")
        if isinstance(lease_epoch, bool) or not isinstance(lease_epoch, int) or lease_epoch <= 0:
            return False
        launch = load_registered_attempt_launch(root, attempt_id)
        if not isinstance(launch, Mapping):
            return False
        if _text(launch.get("attempt_id")) != attempt_id or _text(launch.get("session_id")) != session_id:
            return False
        wt_raw = _text(launch.get("worktree_path"))
        if not wt_raw or Path(wt_raw).resolve() != root_real:
            return False
        if launch.get("terminated") is True or launch.get("finished_at") is not None or launch.get("exit_code") is not None:
            return False
        launch_epoch = launch.get("lease_epoch")
        if isinstance(launch_epoch, bool) or not isinstance(launch_epoch, int) or launch_epoch != lease_epoch:
            return False
        if not _trace_process_matches(launch.get("owner_pid"), launch.get("create_time_ns")):
            return False
        if not _trace_process_matches(lease.get("owner_pid"), lease.get("owner_create_time_ns")):
            return False
        raw_launch_started = launch.get("started_at")
        if isinstance(raw_launch_started, bool) or not isinstance(raw_launch_started, int) or raw_launch_started <= 0:
            return False
        launch_started_ms = raw_launch_started
        attempt_started_ms = _trace_turn_time_ms(payload.get("attempt_started_at"))
        started_ms = _trace_turn_time_ms(payload.get("started_at"))
        floor_ms = attempt_started_ms if attempt_started_ms is not None else started_ms
        if floor_ms is None or launch_started_ms < floor_ms:
            return False
        return True
    except (LeaseError, OSError, ValueError, TypeError, RuntimeError, KeyError, ImportError):
        return False


def _trace_turn_status_and_finish(
    payload: Mapping, raw_state: str, started_at_ms: int | None
) -> tuple[str, int | None, str | None]:
    finished_at_ms = _trace_turn_time_ms(payload.get("finished_at"))
    if raw_state in TERMINAL_TURN_STATES:
        if finished_at_ms is not None and (started_at_ms is None or finished_at_ms >= started_at_ms):
            return _trace_normalize_status(raw_state), finished_at_ms, "turn_store"
        return "unknown", None, None
    if raw_state == "awaiting_approval":
        return "blocked", None, None
    if raw_state in {"paused", "blocked", "queued"}:
        return raw_state, None, None
    if raw_state == "running":
        return "unknown", None, None
    return "unknown", None, None


def _trace_turn_store_dir(root: Path) -> Path | None:
    store_dir = resolve_turn_store_dir(root)
    try:
        reject_reparse_chain(store_dir)
    except (OSError, ValueError, RuntimeError) as exc:
        raise _trace_task_error(503, "trace_source_unavailable") from exc
    try:
        store_stat = store_dir.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _trace_task_error(503, "trace_source_unavailable") from exc
    if not _stat_mod.S_ISDIR(store_stat.st_mode):
        raise _trace_task_error(503, "trace_source_unavailable")
    return store_dir


def _trace_list_turn_store_paths(store_dir: Path) -> list[Path]:
    try:
        return sorted(store_dir.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        raise _trace_task_error(503, "trace_source_unavailable") from exc


def _trace_load_turn_payload(path: Path, diag: dict) -> Mapping | None:
    try:
        reject_reparse_chain(path)
    except (OSError, ValueError, RuntimeError):
        diag["corrupt"] += 1
        return None
    try:
        path_stat = path.stat()
    except OSError as exc:
        raise _trace_task_error(503, "trace_source_unavailable") from exc
    if not _stat_mod.S_ISREG(path_stat.st_mode):
        diag["corrupt"] += 1
        return None
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise _trace_task_error(503, "trace_source_unavailable") from exc
    except UnicodeError:
        diag["corrupt"] += 1
        return None
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError:
        diag["corrupt"] += 1
        return None
    if not isinstance(payload, Mapping) or payload.get("schema") != TURN_SCHEMA:
        diag["corrupt"] += 1
        return None
    turn_id = _text(payload.get("turn_id"))
    if not turn_id or path.name != f"{turn_id}.json":
        diag["corrupt"] += 1
        return None
    return payload


def _trace_mobile_task_edges(
    turn_id: str, attempts: list[tuple[int, Mapping]],
) -> list[dict]:
    edges: list[dict] = []
    for flow in _mobile_attempt_flows(turn_id, attempts):
        edge = dict(flow)
        edge["state"] = "satisfied"
        edges.append(edge)
    return edges


def _trace_turn_root_span(
    payload: Mapping,
    turn_id: str,
    project_id: str,
    span_id: str,
    span_status: str,
    ts_ms: object,
    duration_ms: object,
    finished_at_ms: object,
    title: str,
    pool: str | None,
    usage: object,
    cost_est: object,
    is_call: bool,
    attempt_count: int,
) -> dict:
    span = {
        "span_id": span_id,
        "node_id": span_id,
        "track_id": "mobile_turns",
        "source_kind": "mobile_turn",
        "source_record_id": turn_id,
        "project_id": project_id,
        "status": span_status,
        "ts_ms": ts_ms,
        "duration_ms": duration_ms,
        "label": title,
        "is_model_call": is_call,
        "pool": pool,
        "configured_model": (
            _text(payload.get("frozen_model_id"))
            or _text(payload.get("configured_model"))
        ),
        "selected_model": (
            _text(payload.get("selected_model"))
            or _text(payload.get("frozen_model_id"))
        ),
        "observed_model_id": _text(payload.get("observed_model_id")),
        "token_usage": usage,
        "cost_estimate": cost_est,
        "scheduling_decision": {
            "reason_code": (
                _text(payload.get("stall_reason"))
                or _text(payload.get("pause_reason"))
            ),
            "pool": pool,
            "escalation_level": None,
        },
        "raw_detail": {
            "error_code": payload.get("error_code"),
            "attempt_count": attempt_count if attempt_count else None,
        },
    }
    if finished_at_ms is not None:
        span["finished_ts_ms"] = finished_at_ms
    return span


def _trace_turn_store_task(
    payload: Mapping,
    turn_id: str,
    root: Path,
    store_dir: Path,
    project_id: str,
    diag: dict,
    *,
    pricing_table: Mapping | None = None,
    prior: Mapping | None = None,
) -> dict:
    parent_binding = _trace_turn_parent_binding(payload)
    raw_state = (_text(payload.get("status")) or "").lower()
    started_at_ms = _trace_turn_time_ms(payload.get("started_at"))
    status, finished_at_ms, term_src = _trace_turn_status_and_finish(payload, raw_state, started_at_ms)
    if raw_state == "running" and status == "unknown" and _trace_turn_has_valid_running_lease(
        payload, root, store_dir, project_id
    ):
        status = "running"
    salt = f"{project_id}:turn-store"
    task_key = _trace_opaque_key("task", f"{project_id}:{turn_id}", salt)
    run_version = _trace_opaque_key("run", f"{project_id}:{turn_id}", salt)
    ts_ms = started_at_ms if started_at_ms is not None else finished_at_ms
    duration_ms = (
        max(0, finished_at_ms - started_at_ms)
        if finished_at_ms is not None and started_at_ms is not None
        else None
    )
    span_status = _mobile_status(status if status != "succeeded" else "completed")
    span_id = f"turn:{turn_id}"
    title = _clean_display_title_text(payload.get("title")) or f"Turn {turn_id}"
    attempts = _mobile_attempt_entries(payload)
    pool = (
        _text(payload.get("selected_pool"))
        or _text(payload.get("preferred_pool"))
    )
    if attempts:
        usage, cost_est, _costs = _mobile_turn_summary(
            attempts, pricing_table, prior)
        is_call = False
        attempt_spans = _mobile_attempt_spans(
            payload, turn_id, 0, project_id, pricing_table, prior)
        edges = _trace_mobile_task_edges(turn_id, attempts)
    else:
        usage = (
            payload.get("token_usage")
            if isinstance(payload.get("token_usage"), Mapping) else None
        )
        cost_est = _mobile_single_cost(payload, pool, pricing_table, prior)
        is_call = _mobile_is_model_call(payload, span_status)
        attempt_spans = []
        edges = []
    root_span = _trace_turn_root_span(
        payload, turn_id, project_id, span_id, span_status, ts_ms,
        duration_ms, finished_at_ms, title, pool, usage, cost_est,
        is_call, len(attempts))
    return {
        "task_key": task_key,
        "run_version": run_version,
        "title": title,
        "status": status,
        "started_at_ms": started_at_ms,
        "finished_at_ms": finished_at_ms,
        "terminal_source": term_src,
        "source_kind": "mobile_turn",
        "_parent": parent_binding,
        "spans": [root_span] + attempt_spans,
        "edges": edges,
        "by_source": {"mobile_turns": diag},
    }


def _trace_collect_turn_store_tasks(
    root: Path, project_id: str, *, global_config_path=None,
) -> list[dict]:
    tasks: list[dict] = []
    store_dir = _trace_turn_store_dir(root)
    if store_dir is None:
        return tasks
    exclusive_dir = _trace_turn_dir_is_project_exclusive(store_dir, root, project_id)
    pricing_table, public_prior, allow_prior_fallback = _trace_load_pricing_context(
        root, global_config_path=global_config_path)
    effective_prior = public_prior if allow_prior_fallback else None
    diag = _empty_diag()
    for path in _trace_list_turn_store_paths(store_dir):
        if path.name.startswith(".") or not path.name.endswith(".json"):
            continue
        payload = _trace_load_turn_payload(path, diag)
        if payload is None:
            continue
        rec_proj = _text(payload.get("project_id"))
        if rec_proj is None:
            if not exclusive_dir:
                continue
        elif rec_proj != project_id:
            continue
        turn_id = _text(payload.get("turn_id"))
        if not turn_id:
            diag["corrupt"] += 1
            continue
        tasks.append(_trace_turn_store_task(
            payload, turn_id, root, store_dir, project_id, diag,
            pricing_table=pricing_table, prior=effective_prior))
    return tasks


def _trace_parse_terminal_at_ms(value: object) -> int | None:
    parsed = _trace_parse_ts_ms(value)
    if parsed is not None:
        return parsed
    text = _text(value)
    if not text:
        return None
    from datetime import datetime

    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        return None
    ms = int(dt.timestamp() * 1000)
    return ms if ms >= 0 else None


def _trace_index_telemetry(root: Path, project_id: str) -> tuple[dict[str, list[dict]], dict]:
    snapshot = read_dispatch_telemetry_records(
        root,
        project_id=project_id,
        include_watched_exec=True,
    )
    raw_records = snapshot.get("records") if isinstance(snapshot, Mapping) else []
    raw_diag = snapshot.get("diagnostics") if isinstance(snapshot, Mapping) else {}
    diag = _plugin_diag(raw_diag)
    if diag.get("unreadable", 0) > 0:
        raise _trace_task_error(503, "trace_source_unavailable")
    by_source = {"dispatch_telemetry": diag}
    deduped: dict[tuple[str, str, int], dict] = {}
    conflicts: set[tuple[str, str, int]] = set()
    for rec in raw_records if isinstance(raw_records, list) else []:
        if not isinstance(rec, Mapping) or _text(rec.get("project_id")) != project_id:
            continue
        did, attempt = _text(rec.get("dispatch_id")), rec.get("attempt_index")
        if not did or not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
            continue
        key = (_text(rec.get("source_kind")) or "cli_dispatch", did, attempt)
        if key in deduped and deduped[key] != rec:
            conflicts.add(key)
            continue
        deduped[key] = {**dict(rec), "source_kind": key[0], "dispatch_id": did, "attempt_index": attempt}
    for key in conflicts:
        deduped.pop(key, None)
    by_did: dict[str, list[dict]] = {}
    for rec in deduped.values():
        by_did.setdefault(rec["dispatch_id"], []).append(rec)
    for recs in by_did.values():
        recs.sort(key=lambda r: (r["source_kind"], r["attempt_index"]))
    return by_did, by_source


def _trace_has_valid_running_lease(
    res: Mapping,
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    telemetry: dict[str, list[dict]],
    slice_id: str,
    run_id: str,
) -> bool:
    import time

    attempt = res.get("attempt_index")
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        return False
    did = _text(res.get("dispatch_id"))
    if not did:
        return False
    commits = manifest.get("commits")
    if not isinstance(commits, list):
        return False
    if not any(
        isinstance(c, Mapping)
        and _manifest_commit_dispatch_id(req_dir, root, c, budget) == did
        for c in commits
    ):
        return False
    cli_recs = [
        rec for rec in telemetry.get(did, ())
        if rec.get("source_kind") == "cli_dispatch"
        and _text(rec.get("slice_id")) == slice_id
        and _text(rec.get("run_id")) == run_id
    ]
    if not cli_recs:
        return False
    latest_attempt = max(rec["attempt_index"] for rec in cli_recs)
    if latest_attempt != attempt:
        return False
    exact = [rec for rec in cli_recs if rec.get("attempt_index") == attempt]
    if len(exact) != 1:
        return False
    rec = exact[0]
    if rec.get("task_terminal") is not False:
        return False
    if (
        rec.get("exit_code") is not None
        or rec.get("ok") is False
        or bool(rec.get("timed_out"))
    ):
        return False
    expires = rec.get("lease_expires_at")
    if not _number(expires):
        return False
    return float(expires) > time.time()


def _trace_manifest_unique_run(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    telemetry: dict[str, list[dict]],
    project_id: str,
    slice_id: str,
) -> str | None:
    """Return the sole run_id bound to every manifest commit, else None.

    A result without any run_id is trusted only when the manifest's own
    commits each resolve to same-project/same-slice telemetry that all name
    one explicit run. Reruns, conflicts and missing bindings abstain.
    """
    commits = manifest.get("commits")
    if not isinstance(commits, list) or not commits:
        return None
    run_ids: set[str] = set()
    for commit in commits:
        if not isinstance(commit, Mapping) or budget.get("exhausted"):
            return None
        did = _manifest_commit_dispatch_id(req_dir, root, commit, budget)
        if not did:
            return None
        recs = telemetry.get(did) or []
        if not recs:
            return None
        for rec in recs:
            if not isinstance(rec, Mapping):
                return None
            if _text(rec.get("project_id")) != project_id:
                return None
            if _text(rec.get("slice_id")) != slice_id:
                return None
            rid = _text(rec.get("run_id"))
            if not rid:
                return None
            run_ids.add(rid)
    if len(run_ids) != 1:
        return None
    return next(iter(run_ids))


_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_RESULT_MD_MERGED_FALSE_RE = re.compile(
    r"^\s*(?:[-*]\s+|\|\s*)?(?:\*\*|`)?(?:merged_to_local_main|merged_to_main|merged)"
    r"(?:\*\*|`)?\s*(?::|：|\|)\s*(?:\*\*|`)?false(?:\*\*|`)?"
    r"(?:\s*\||\s*$|\s*[（(])",
    re.IGNORECASE,
)
_RESULT_MD_SUPERSEDED_RE = re.compile(
    r"^\s*(?:[-*]\s+|\|\s*)?(?:\*\*|`)?superseded_by(?:\*\*|`)?\s*(?::|：|\|)",
    re.IGNORECASE,
)
_RESULT_MD_MERGED_TRUE_RE = re.compile(
    r"^\s*(?:[-*]\s+|\|\s*)?(?:\*\*|`)?(?:merged_to_local_main|merged_to_main|merged)"
    r"(?:\*\*|`)?\s*(?::|：|\|)\s*(?:\*\*|`)?true(?:\*\*|`)?"
    r"(?:\s*\||\s*$|\s*[（(])",
    re.IGNORECASE,
)
_RESULT_MD_STATUS_MERGED_RE = re.compile(
    r"^\s*(?:[-*]\s+|\|\s*)?(?:\*\*|`)?status(?:\*\*|`)?\s*(?::|：|\|)"
    r"\s*(?:\*\*|`)?merged_to_main(?:\*\*|`)?(?:\s*\||\s*$|\s*[（(])",
    re.IGNORECASE,
)
_RESULT_MD_COMMIT_FIELD_RE = re.compile(
    r"^\s*(?:[-*]\s+|\|\s*)?(?:\*\*|`)?"
    r"(?:candidate|merge_commit_sha|code_anchor_commit|最终代码锚点)"
    r"(?:\*\*|`)?\s*(?::|：|\|)\s*(?P<rest>.+)$",
    re.IGNORECASE,
)
_RESULT_MD_MAIN_FF_RE = re.compile(
    r"^\s*(?:[-*]\s+|\|\s*)?(?:\*\*|`)?"
    r"(?:(?:状态|当前状态|status|merged_to_local_main|merged_to_main|merged)"
    r"(?:\*\*|`)?\s*(?::|：|\|)\s*)?本地\s*`?main`?\s*快进至\s*(?P<rest>.+)$",
    re.IGNORECASE,
)
_RESULT_MD_DIRECT_SHA_RE = re.compile(
    r"^\s*(?:提交\s*)?(?:\*\*|`)?([0-9a-fA-F]{7,40})(?:\*\*|`)?(?![0-9a-fA-F])"
)
_RESULT_MD_EXPLICIT_COMMIT_KV_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])(?:\*\*|`)?"
    r"(?:candidate|merge_commit_sha|code_anchor_commit|最终代码锚点)"
    r"(?:\*\*|`)?\s*(?::|：|\|)"
    r"|本地\s*`?main`?\s*快进至)"
    r"\s*(?:提交\s*)?(?:\*\*|`)?([0-9a-fA-F]{7,40})(?:\*\*|`)?(?![0-9a-fA-F])",
    re.IGNORECASE,
)


_TRACE_GIT_SCAN_MAX_COUNT = 10000
_TRACE_GIT_BFS_MAX_NODES = 10000


def _trace_git_fn():
    from . import runtime_lifecycle_scanner as _rl_scanner

    git_fn = getattr(_rl_scanner, "_git", None)
    return git_fn if callable(git_fn) else None


def _trace_parse_parents_lines(raw: object) -> tuple[dict[str, list[str]], bool, int]:
    if not isinstance(raw, str):
        return {}, False, 0
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        return {}, False, 0
    parents_map: dict[str, list[str]] = {}
    for line in lines:
        parts = line.split()
        sha = parts[0] if parts else ""
        if not _HEX40_RE.match(sha) or sha.lower() in parents_map:
            return {}, False, len(lines)
        parents = parts[1:]
        if any(not _HEX40_RE.match(parent) for parent in parents):
            return {}, False, len(lines)
        parents_map[sha.lower()] = [parent.lower() for parent in parents]
    return parents_map, True, len(lines)


def _trace_parse_rev_list_ancestors(raw: object) -> tuple[set[str], int]:
    if not isinstance(raw, str):
        return set(), 0
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines or any(not _HEX40_RE.match(line) for line in lines):
        return set(), len(lines)
    return {line.lower() for line in lines}, len(lines)


def _trace_build_scan_git_cache(root: Path) -> dict:
    cache: dict = {
        "parents_map": {},
        "parents_ok": False,
        "parents_truncated": True,
        "main_sha": None,
        "main_resolved": False,
        "main_ancestors": set(),
        "main_truncated": True,
    }
    git_fn = _trace_git_fn()
    if git_fn is None:
        return cache
    try:
        raw_parents = git_fn(
            root, "rev-list", "--parents",
            f"--max-count={_TRACE_GIT_SCAN_MAX_COUNT}", "--all",
        )
        parents_map, parents_ok, parents_count = _trace_parse_parents_lines(raw_parents)
        cache["parents_map"] = parents_map
        cache["parents_ok"] = parents_ok
        cache["parents_truncated"] = (
            (not parents_ok) or parents_count >= _TRACE_GIT_SCAN_MAX_COUNT
        )
        raw_main = git_fn(
            root, "rev-parse", "--verify", "refs/heads/main^{commit}",
        )
        main_text = _text(raw_main)
        if not main_text or not _HEX40_RE.match(main_text):
            return cache
        main_sha = main_text.lower()
        cache["main_sha"] = main_sha
        cache["main_resolved"] = True
        raw_ancestors = git_fn(
            root, "rev-list", f"--max-count={_TRACE_GIT_SCAN_MAX_COUNT}", main_sha,
        )
        ancestors, ancestors_count = _trace_parse_rev_list_ancestors(raw_ancestors)
        cache["main_ancestors"] = ancestors
        cache["main_truncated"] = (
            (not ancestors) or ancestors_count >= _TRACE_GIT_SCAN_MAX_COUNT
        )
    except Exception:
        cache.update({
            "parents_map": {},
            "parents_ok": False,
            "parents_truncated": True,
            "main_sha": None,
            "main_resolved": False,
            "main_ancestors": set(),
            "main_truncated": True,
        })
    return cache


def _trace_resolve_md_sha(
    root: Path, raw_sha: str, git_fn, git_cache: Mapping | None
) -> str | None:
    if isinstance(git_cache, Mapping):
        parents_map = git_cache.get("parents_map")
        if (
            isinstance(parents_map, Mapping)
            and _HEX40_RE.match(raw_sha)
            and raw_sha.lower() in parents_map
        ):
            return raw_sha.lower()
    rev = git_fn(root, "rev-parse", "--verify", f"{raw_sha}^{{commit}}")
    parsed = _text(rev)
    if not parsed or not _HEX40_RE.match(parsed):
        return None
    return parsed.lower()


def _trace_bfs_contains_all(
    bound_sha: str,
    commit_shas: list[str],
    parents_map: Mapping[str, list[str]],
) -> bool:
    targets = set(commit_shas)
    reachable = {bound_sha}
    queue = deque([bound_sha])
    while queue and len(reachable) < _TRACE_GIT_BFS_MAX_NODES:
        current = queue.popleft()
        for parent in parents_map.get(current) or ():
            if parent in reachable:
                continue
            if len(reachable) >= _TRACE_GIT_BFS_MAX_NODES:
                break
            reachable.add(parent)
            if parent in parents_map:
                queue.append(parent)
    return targets <= reachable


def _trace_result_commits_contained(
    root: Path,
    manifest_shas: list[str],
    bound_sha: str,
    git_fn,
    git_cache: Mapping | None,
) -> bool:
    parents_map = None
    if isinstance(git_cache, Mapping):
        raw_map = git_cache.get("parents_map")
        if isinstance(raw_map, Mapping):
            parents_map = raw_map
    if parents_map is not None and bound_sha in parents_map:
        if _trace_bfs_contains_all(bound_sha, manifest_shas, parents_map):
            return True
    for commit_sha in manifest_shas:
        if git_fn(root, "merge-base", "--is-ancestor", commit_sha, bound_sha) is None:
            return False
    return True


def _trace_result_bound_on_main(
    root: Path, bound_sha: str, git_fn, git_cache: Mapping | None
) -> bool:
    if git_cache is None:
        return git_fn(
            root, "merge-base", "--is-ancestor", bound_sha, "refs/heads/main"
        ) is not None
    if not isinstance(git_cache, Mapping) or not git_cache.get("main_resolved"):
        return False
    ancestors = git_cache.get("main_ancestors")
    if isinstance(ancestors, (set, frozenset)) and bound_sha in ancestors:
        return True
    if not git_cache.get("main_truncated"):
        return False
    main_sha = git_cache.get("main_sha")
    if not isinstance(main_sha, str) or not _HEX40_RE.match(main_sha):
        return False
    return git_fn(
        root, "merge-base", "--is-ancestor", bound_sha, main_sha
    ) is not None


def _trace_result_md_git_verified(
    root: Path,
    manifest_shas: list[str],
    raw_shas: list[str],
    git_cache: Mapping | None = None,
) -> bool:
    git_fn = _trace_git_fn()
    if git_fn is None:
        return False
    resolved_shas: set[str] = set()
    for raw_sha in raw_shas:
        resolved = _trace_resolve_md_sha(root, raw_sha, git_fn, git_cache)
        if resolved is None:
            return False
        resolved_shas.add(resolved)
    if len(resolved_shas) != 1:
        return False
    bound_sha = next(iter(resolved_shas))
    if not _trace_result_commits_contained(
        root, manifest_shas, bound_sha, git_fn, git_cache,
    ):
        return False
    return _trace_result_bound_on_main(root, bound_sha, git_fn, git_cache)


def _trace_result_md_parse(text: str) -> tuple[bool, list[str]]:
    merged_declared = False
    commit_shas: list[str] = []
    for line in text.splitlines():
        if _RESULT_MD_MERGED_FALSE_RE.match(line) or _RESULT_MD_SUPERSEDED_RE.match(line):
            return False, []
        merged_match = _RESULT_MD_MERGED_TRUE_RE.match(line) or _RESULT_MD_STATUS_MERGED_RE.match(line)
        if merged_match is not None:
            merged_declared = True
        match = _RESULT_MD_COMMIT_FIELD_RE.match(line) or _RESULT_MD_MAIN_FF_RE.match(line)
        if match is not None:
            rest = match.group("rest")
            sha_match = _RESULT_MD_DIRECT_SHA_RE.match(rest)
            tail = rest
            if sha_match is not None:
                commit_shas.append(sha_match.group(1))
                tail = rest[sha_match.end():]
            for kv_match in _RESULT_MD_EXPLICIT_COMMIT_KV_RE.finditer(tail):
                commit_shas.append(kv_match.group(1))
        elif merged_match is not None:
            for kv_match in _RESULT_MD_EXPLICIT_COMMIT_KV_RE.finditer(line[merged_match.end():]):
                commit_shas.append(kv_match.group(1))
    return merged_declared, commit_shas


def _read_result_md_cached(req_dir: Path, root: Path,
                           budget: dict) -> bytes | None:
    md_path = req_dir / "result.md"
    cache = budget.get("trace_json_cache")
    cache_key = ("_result_md", md_path)
    if isinstance(cache, dict) and cache_key in cache:
        return cache[cache_key]
    try:
        present = md_path.exists() or md_path.is_symlink()
    except OSError:
        present = True
    raw: bytes | None = None
    if present:
        got = _safe_read_catalog_bytes(md_path, root, budget, max_bytes=65536)
        if got is not None and not got[1]:
            raw = got[0]
    if isinstance(cache, dict):
        cache[cache_key] = raw
    return raw


def _trace_preread_manifest_result(req_dir: Path, root: Path,
                                   budget: dict) -> None:
    res_path = req_dir / "result.json"
    try:
        res_present = res_path.exists() or res_path.is_symlink()
    except OSError:
        res_present = True
    if res_present:
        _read_catalog_json(res_path, root, budget)
    else:
        _read_result_md_cached(req_dir, root, budget)


def _trace_result_md_outcome(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    *,
    git_cache: Mapping | None = None,
) -> tuple[str, int | None, str | None]:
    raw = _read_result_md_cached(req_dir, root, budget)
    if raw is None:
        return "unknown", None, None
    try:
        text = _decode_utf8_head_strict(raw, truncated=False)
    except UnicodeDecodeError:
        return "unknown", None, None
    merged_declared, raw_shas = _trace_result_md_parse(text)
    if not merged_declared or not raw_shas:
        return "unknown", None, None
    commits = manifest.get("commits")
    if not isinstance(commits, list) or not commits:
        return "unknown", None, None
    manifest_shas: list[str] = []
    for item in commits:
        sha = _text(item.get("commit")) if isinstance(item, Mapping) else None
        if not sha or not _HEX40_RE.match(sha):
            return "unknown", None, None
        manifest_shas.append(sha.lower())
    if not _trace_result_md_git_verified(root, manifest_shas, raw_shas, git_cache):
        return "unknown", None, None
    return "succeeded", None, "result_md_declared"


def _trace_manifest_outcome(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    telemetry: dict[str, list[dict]],
    project_id: str,
    slice_id: str,
    run_id: str,
    *,
    git_cache: Mapping | None = None,
) -> tuple[str, int | None, str | None]:
    status, finished_at_ms, term_src = "unknown", None, None
    res_path = req_dir / "result.json"
    try:
        res_present = res_path.exists() or res_path.is_symlink()
    except OSError:
        res_present = True
    if not res_present:
        if git_cache is None:
            return _trace_result_md_outcome(req_dir, root, manifest, budget)
        return _trace_result_md_outcome(
            req_dir, root, manifest, budget, git_cache=git_cache,
        )
    res = _read_catalog_json(res_path, root, budget)
    if not isinstance(res, Mapping) or _text(res.get("request_id")) != req_dir.name:
        return status, finished_at_ms, term_src
    if "superseded" in res or "superseded_by" in res:
        return status, finished_at_ms, term_src
    if _text(res.get("project_id")) not in (None, project_id):
        return status, finished_at_ms, term_src
    if "run_id" in res:
        # Explicit mismatch or empty value is always rejected.
        if _text(res.get("run_id")) != run_id:
            return status, finished_at_ms, term_src
    elif _trace_manifest_unique_run(
        req_dir, root, manifest, budget, telemetry, project_id, slice_id
    ) != run_id:
        # No run_id at all: only the manifest's own unique, fully bound run qualifies.
        return status, finished_at_ms, term_src
    raw_status, ts_ms = (
        (_text(res.get("status")) or "").lower(),
        _trace_parse_terminal_at_ms(res.get("terminal_at")),
    )
    start_ms = _trace_parse_terminal_at_ms(manifest.get("started_at"))
    if (
        raw_status in {"completed", "failed", "cancelled"}
        and ts_ms is not None
        and (start_ms is None or ts_ms >= start_ms)
    ):
        status, finished_at_ms, term_src = _trace_normalize_status(raw_status), ts_ms, "task_receipt"
    elif (
        raw_status in {"queued", "blocked", "paused", "awaiting_approval"}
        and res.get("terminal_at") is None
    ):
        status = _trace_normalize_status(raw_status)
    elif (
        raw_status == "running"
        and res.get("terminal_at") is None
        and _trace_has_valid_running_lease(
            res, req_dir, root, manifest, budget, telemetry, slice_id, run_id
        )
    ):
        status = "running"
    return status, finished_at_ms, term_src


def _trace_bind_commit_records(
    commit: Mapping,
    req_dir: Path,
    root: Path,
    budget: dict,
    telemetry: dict[str, list[dict]],
    run_id: str,
    slice_id: str,
    anchor: str | None,
    *,
    conflicted_dispatch_ids: set[str] | frozenset[str] | None = None,
) -> list[dict]:
    did = _manifest_commit_dispatch_id(req_dir, root, commit, budget)
    if not did:
        return []
    conflicted = conflicted_dispatch_ids or ()
    c_wp = _text(commit.get("wp_id")) or _text(commit.get("work_package"))
    matched: list[dict] = []
    for rec in telemetry.get(did, ()):
        r_wp = _text(rec.get("wp_id"))
        if c_wp and r_wp and c_wp != r_wp:
            continue
        r_slice = _text(rec.get("slice_id"))
        if r_slice is None:
            if did in conflicted:
                continue
        elif r_slice != slice_id:
            continue
        r_run = _text(rec.get("run_id"))
        if r_run and r_run != run_id:
            continue
        r_anchor = _text(rec.get("plan_anchor_digest"))
        if anchor and r_anchor and r_anchor != anchor:
            continue
        matched.append({**rec, "dispatch_id": did, "wp_id": r_wp or c_wp})
    return matched


def _trace_manifest_observed_bounds(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    telemetry: dict[str, list[dict]],
    run_id: str,
    slice_id: str,
    *,
    conflicted_dispatch_ids: set[str] | frozenset[str] | None = None,
) -> tuple[int | None, int | None, int | None, str | None]:
    commits = manifest.get("commits") if isinstance(manifest.get("commits"), list) else []
    anchor = _text(manifest.get("plan_sha256"))
    starts: list[float] = []
    ends: list[float] = []
    for commit in commits:
        if not isinstance(commit, Mapping) or budget.get("exhausted"):
            continue
        for rec in _trace_bind_commit_records(
            commit, req_dir, root, budget, telemetry, run_id, slice_id, anchor,
            conflicted_dispatch_ids=conflicted_dispatch_ids,
        ):
            norm = _dispatch_analytics.normalize_telemetry_timestamps(rec)
            start = norm.get("started_at_ms")
            end = norm.get("finished_at_ms")
            if start is None and end is None:
                display = norm.get("display_ts_ms")
                if display is None:
                    continue
                start = end = display
            elif start is None:
                start = end
            elif end is None:
                end = start
            starts.append(float(start))
            ends.append(float(end))
    if not starts:
        return None, None, None, None
    obs_start = int(round(min(starts)))
    obs_end = int(round(max(ends)))
    return obs_start, obs_end, max(0, obs_end - obs_start), "telemetry_bounds"


_IMPLEMENT_MATERIAL_RE = re.compile(r"^\.trellis/tasks/[^/]+/implement\.jsonl$")


def _trace_record_diag_note(by_source: dict, key: str, value: object) -> None:
    diag = by_source.setdefault("dispatch_telemetry", _empty_diag())
    bucket = diag.setdefault(key, [])
    if isinstance(bucket, list) and value not in bucket:
        bucket.append(value)


def _trace_parse_work_packages(raw: bytes) -> dict:
    try:
        from .trellis_dispatch_context import parse_trellis_work_packages
    except ImportError:
        return {}
    if not callable(parse_trellis_work_packages):
        return {}
    try:
        parsed = parse_trellis_work_packages(raw)
    except Exception:
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def _trace_collect_depends_on_edges(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    span_by_wp: dict[str, list[dict]],
    by_source: dict,
) -> list[dict]:
    commits = manifest.get("commits") if isinstance(manifest.get("commits"), list) else []
    wp_materials: dict[str, tuple[str, dict]] = {}
    conflicted_wps: set[str] = set()
    for commit in commits:
        if not isinstance(commit, Mapping) or budget.get("exhausted"):
            continue
        rel_receipt = commit.get("receipt_path")
        if not rel_receipt:
            continue
        receipt_path = _resolve_dual_base_relpath(req_dir, root, rel_receipt, budget=budget)
        if receipt_path is None:
            _trace_record_diag_note(by_source, "unsafe_paths", str(rel_receipt))
            continue
        receipt = _read_catalog_json(receipt_path, root, budget)
        if not isinstance(receipt, Mapping):
            _trace_record_diag_note(by_source, "receipt_mismatches", str(rel_receipt))
            continue
        materials = receipt.get("materials")
        if not isinstance(materials, list):
            continue
        for mat in materials:
            if not isinstance(mat, Mapping) or budget.get("exhausted"):
                continue
            m_rel = _text(mat.get("path"))
            m_sha = (_text(mat.get("sha256")) or "").lower()
            if not m_rel or not _IMPLEMENT_MATERIAL_RE.match(m_rel) or len(m_sha) != 64:
                continue
            mat_path = _resolve_dual_base_relpath(req_dir, root, m_rel, budget=budget)
            if mat_path is None:
                _trace_record_diag_note(by_source, "unsafe_paths", m_rel)
                continue
            got = _safe_read_catalog_bytes(mat_path, root, budget, max_bytes=budget["max_plan_bytes"])
            if got is None:
                _trace_record_diag_note(by_source, "warnings", f"unreadable_material:{m_rel}")
                continue
            raw, truncated = got
            if truncated or hashlib.sha256(raw).hexdigest().lower() != m_sha:
                _trace_record_diag_note(by_source, "receipt_mismatches", f"sha_mismatch:{m_rel}")
                continue
            wps = _trace_parse_work_packages(raw)
            for wp_id, spec in wps.items():
                wp_key = _text(wp_id)
                if not wp_key or not isinstance(spec, Mapping):
                    continue
                if wp_key in conflicted_wps:
                    continue
                prev = wp_materials.get(wp_key)
                if prev is not None and prev[0] != m_sha:
                    _trace_record_diag_note(by_source, "version_conflicts", f"conflict:{wp_key}")
                    wp_materials.pop(wp_key, None)
                    conflicted_wps.add(wp_key)
                    continue
                wp_materials[wp_key] = (m_sha, spec)
    for wp in sorted(wp_materials):
        if wp not in span_by_wp:
            span_by_wp[wp] = [{"span_id": "pending-wp:" + wp, "_pending_wp": True}]
    edges: list[dict] = []
    seen_pairs: set[tuple[str, str]] = set()
    for dst_wp, (m_sha, spec) in sorted(wp_materials.items()):
        deps = spec.get("depends_on")
        if not isinstance(deps, list):
            continue
        dst_spans = span_by_wp.get(dst_wp) or []
        if not dst_spans:
            continue
        dst_node = dst_spans[0]["span_id"]
        for raw_dep in deps:
            src_wp = _text(raw_dep)
            if not src_wp or src_wp == dst_wp or src_wp in conflicted_wps:
                continue
            src_spans = span_by_wp.get(src_wp) or []
            if not src_spans:
                continue
            src_node = src_spans[-1]["span_id"]
            pair = (src_node, dst_node)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            edges.append(
                {
                    "flow_id": f"dep:{src_wp}->{dst_wp}",
                    "from_endpoint_id": src_node,
                    "to_endpoint_id": dst_node,
                    "relation_type": "depends_on",
                    "state": _trace_depends_on_state(src_spans, dst_spans),
                    "evidence_version": f"trellis-implement-jsonl/1:{m_sha[:12]}",
                }
            )
    return edges


def _trace_load_pricing_context(
    root: Path,
    *,
    global_config_path: str | Path | None = None,
    effective: Mapping | None = None,
) -> tuple[Mapping | None, Mapping | None, bool]:
    """Fail-safe load of merged local pricing table, public prior and prior gate."""
    eff: Mapping | None = effective if isinstance(effective, Mapping) else None
    if eff is None:
        try:
            from .layered_config_manager import load_effective_config
            view = load_effective_config(
                root, global_config_path=global_config_path)
            candidate = view.get("effective") if isinstance(view, Mapping) else None
            if isinstance(candidate, Mapping):
                eff = candidate
        except Exception:
            eff = None
    try:
        ctx = _dispatch_analytics.resolve_local_pricing_context(
            root, effective=eff, global_config_path=global_config_path)
    except Exception:
        ctx = {"pricing_table": None, "allow_prior_fallback": False}
    table = ctx.get("pricing_table") if isinstance(ctx, Mapping) else None
    if not isinstance(table, Mapping) or not table:
        table = None
    public_prior: Mapping | None = None
    if isinstance(eff, Mapping) and eff.get("public_prior_path") is not None:
        try:
            from .cost_quota_policy import load_public_prior
            prior = load_public_prior(
                Path(root), eff.get("public_prior_path"),
                allowed_import_roots=eff.get("allowed_import_roots") or ())
            if isinstance(prior, Mapping):
                public_prior = prior
        except Exception:
            public_prior = None
    allow_prior = bool(ctx.get("allow_prior_fallback")) if isinstance(ctx, Mapping) else False
    return table, public_prior, allow_prior


def _explicit_attempt_index(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return None


def _filter_explicit_attempt(
    records: list, attempt_index: int | None,
) -> list:
    if attempt_index is None:
        return records
    return [
        rec for rec in records
        if _explicit_attempt_index(rec.get("attempt_index")) in (None, attempt_index)
    ]


def _trace_match_audit_telemetry(
    telemetry: Mapping[str, list[dict]] | None,
    receipt: Mapping,
    slice_id: str,
    wp_key: str,
    receipt_role: str,
) -> dict | None:
    """Strictly match a unique same-project audit telemetry record."""
    if not isinstance(telemetry, Mapping) or not telemetry:
        return None
    receipt_did = _trace_receipt_dispatch_id(receipt)
    if receipt_did:
        records = [
            rec for rec in (telemetry.get(receipt_did) or ())
            if isinstance(rec, Mapping) and rec.get("source_kind") != "watched_exec"
        ]
        attempt = _explicit_attempt_index(receipt.get("attempt_index"))
        records = _filter_explicit_attempt(records, attempt)
        return records[0] if len(records) == 1 else None
    matches = []
    for recs in telemetry.values():
        for rec in recs or ():
            if not isinstance(rec, Mapping) or rec.get("source_kind") == "watched_exec":
                continue
            if (
                _text(rec.get("slice_id")) == slice_id
                and _text(rec.get("wp_id")) == wp_key
                and _text(rec.get("role")) == receipt_role
            ):
                matches.append(rec)
    if len(matches) <= 1:
        return matches[0] if matches else None
    scored = [
        (_trace_audit_candidate_score(rec, receipt), rec) for rec in matches
    ]
    best = max(item[0] for item in scored)
    if best == (False, False, False):
        return None
    top = [rec for score, rec in scored if score == best]
    return top[0] if len(top) == 1 else None


def _trace_apply_review_telemetry(
    span: dict,
    matched: Mapping | None,
    *,
    receipt_role: str,
    wp_key: str,
    slice_id: str,
    verdict: str | None,
    pool: str | None,
    model: str | None,
    observed_model: str | None,
    pricing_table: Mapping | None,
    public_prior: Mapping | None,
    allow_prior_fallback: bool = True,
) -> dict:
    """Attach matched audit telemetry and cost fields to a review span."""
    if matched is None:
        return {"role": receipt_role, "wp_id": wp_key, "slice_id": slice_id, "verdict": verdict}
    m_pool = _text(matched.get("pool")) or pool
    m_model = _text(matched.get("model"))
    effective_prior = public_prior if allow_prior_fallback else None
    cost_est = resolve_effective_record_cost(
        matched, pricing_table=pricing_table, prior=effective_prior,
    )
    credit = matched.get("credit_multiplier")
    norm = _dispatch_analytics.normalize_telemetry_timestamps(matched)
    span.update({
        "ts_ms": norm["display_ts_ms"],
        "duration_ms": norm["duration_ms"],
        "pool": m_pool,
        "configured_model": _text(matched.get("configured_model")) or m_model or model,
        "selected_model": _text(matched.get("selected_model")) or m_model or model,
        "observed_model_id": _text(matched.get("observed_model_id")) or observed_model,
        "token_usage": (
            copy.deepcopy(matched.get("token_usage"))
            if isinstance(matched.get("token_usage"), Mapping) else None
        ),
        "cost_estimate": cost_est,
        "cost_source": _text(cost_est.get("cost_source")),
        "credit_multiplier": credit if (_number(credit) and float(credit) >= 0) else None,
        "scheduling_decision": _dispatch_scheduling(
            matched, m_pool, matched.get("attempt_index") or 1,
        ),
    })
    if norm["finished_at_ms"] is not None:
        span["finished_ts_ms"] = norm["finished_at_ms"]
    else:
        span.pop("finished_ts_ms", None)
    enrich_rec = {**matched, "role": receipt_role, "wp_id": wp_key, "slice_id": slice_id}
    if verdict:
        enrich_rec["verdict"] = verdict
    return enrich_rec


def _trace_failover_attempt_entries(
    receipt: Mapping,
) -> list[tuple[int, Mapping]]:
    raw = receipt.get("failover_attempts")
    if not isinstance(raw, list):
        return []
    entries: list[tuple[int, Mapping]] = []
    for position, item in enumerate(raw):
        if not isinstance(item, Mapping):
            continue
        index = item.get("attempt_index")
        if isinstance(index, bool) or not isinstance(index, int) or index < 1:
            index = item.get("attempt")
        if isinstance(index, bool) or not isinstance(index, int) or index < 1:
            index = position + 1
        entries.append((index, item))
    entries.sort(key=lambda pair: pair[0])
    return entries


def _trace_failover_matched_telemetry(
    telemetry: Mapping[str, list[dict]] | None,
    item: Mapping,
) -> dict | None:
    if not isinstance(telemetry, Mapping):
        return None
    did = _text(item.get("dispatch_id"))
    if not did:
        return None
    records = [
        rec for rec in (telemetry.get(did) or ())
        if isinstance(rec, Mapping) and rec.get("source_kind") != "watched_exec"
    ]
    attempt = _explicit_attempt_index(item.get("attempt_index"))
    if attempt is None:
        attempt = _explicit_attempt_index(item.get("attempt"))
    records = _filter_explicit_attempt(records, attempt)
    return records[0] if len(records) == 1 else None


def _trace_failover_span_status(item: Mapping) -> str:
    raw = (_text(item.get("status")) or "").lower()
    if raw in TRACE_SPAN_STATUSES:
        return raw
    if "timeout" in raw:
        return "timed_out"
    return "failed"


def _trace_build_failover_span(
    item: Mapping,
    attempt_idx: int,
    meta: Mapping,
    matched: Mapping | None,
    pricing_table: Mapping | None,
    prior: Mapping | None,
) -> dict:
    base = matched if isinstance(matched, Mapping) else item
    norm = _dispatch_analytics.normalize_telemetry_timestamps(base)
    record_id = meta["record_id"]
    span_id = (
        f"manifest:{meta['task_key']}:audit:{record_id}"
        f":failover:{attempt_idx}"
    )
    pool = _text(item.get("pool")) or _text(base.get("pool"))
    model = (
        _text(item.get("model"))
        or _text(item.get("model_id"))
        or _text(base.get("model"))
    )
    duration_ms = _duration_value(item.get("duration_ms"))
    if duration_ms is None:
        duration_ms = norm["duration_ms"]
    cost_est = resolve_effective_record_cost(
        base, pricing_table=pricing_table, prior=prior)
    if matched is not None:
        is_call = bool(matched.get("is_model_call", True))
    else:
        is_call = item.get("process_spawned") is True
    span = {
        "span_id": span_id,
        "node_id": span_id,
        "track_id": meta["track_id"],
        "source_kind": "cli_dispatch",
        "source_record_id": (
            _text(item.get("dispatch_id"))
            or f"{record_id}:failover:{attempt_idx}"
        ),
        "wp_id": meta["wp_key"],
        "slice_id": meta["slice_id"],
        "plan_id": meta["plan_id"],
        "plan_anchor_digest": meta["plan_anchor_digest"],
        "ts_ms": norm["display_ts_ms"],
        "duration_ms": duration_ms,
        "status": _trace_failover_span_status(item),
        "label": f"Audit {meta['receipt_role']} failover #{attempt_idx}",
        "is_model_call": is_call,
        "pool": pool,
        "configured_model": model,
        "selected_model": model,
        "observed_model_id": _text(base.get("observed_model_id")),
        "token_usage": (
            copy.deepcopy(base.get("token_usage"))
            if isinstance(base.get("token_usage"), Mapping) else None
        ),
        "cost_estimate": cost_est,
        "scheduling_decision": {
            "reason_code": None,
            "pool": pool,
            "escalation_level": None,
        },
        "raw_detail": {
            "error_code": item.get("error_code"),
            "attempt_index": attempt_idx,
            "dispatch_id": item.get("dispatch_id"),
            "status": item.get("status"),
        },
    }
    if norm["finished_at_ms"] is not None:
        span["finished_ts_ms"] = norm["finished_at_ms"]
    return span


def _trace_append_audit_failover_nodes(
    receipt: Mapping,
    receipt_role: str,
    wp_key: str,
    anchor_sha: str,
    task_key: str,
    final_span_id: str,
    track_id: str,
    spans: list[dict],
    edges: list[dict],
    existing_edges: set[tuple[object, object, object]],
    *,
    slice_id: str = "",
    plan_id: str | None = None,
    plan_anchor_digest: str | None = None,
    telemetry: Mapping[str, list[dict]] | None = None,
    pricing_table: Mapping | None = None,
    public_prior: Mapping | None = None,
    allow_prior_fallback: bool = True,
) -> None:
    entries = _trace_failover_attempt_entries(receipt)
    if not entries:
        return
    meta = {
        "receipt_role": receipt_role,
        "wp_key": wp_key,
        "anchor_sha": anchor_sha,
        "task_key": task_key,
        "record_id": _trace_audit_record_id(
            receipt_role, wp_key, anchor_sha, receipt),
        "track_id": track_id,
        "slice_id": slice_id or _text(receipt.get("slice_id")),
        "plan_id": plan_id,
        "plan_anchor_digest": plan_anchor_digest,
    }
    effective_prior = public_prior if allow_prior_fallback else None
    node_ids: list[str] = []
    for attempt_idx, item in entries:
        matched = _trace_failover_matched_telemetry(telemetry, item)
        span = _trace_build_failover_span(
            item, attempt_idx, meta, matched, pricing_table, effective_prior)
        if span["span_id"] in node_ids:
            continue
        spans.append(span)
        node_ids.append(span["span_id"])
    for index, span_id in enumerate(node_ids):
        to_id = node_ids[index + 1] if index + 1 < len(node_ids) else final_span_id
        key = (span_id, to_id, "supersedes")
        if key in existing_edges:
            continue
        existing_edges.add(key)
        edges.append({
            "flow_id": f"sup:{span_id}->{to_id}",
            "from_endpoint_id": span_id,
            "to_endpoint_id": to_id,
            "relation_type": "supersedes",
            "state": "satisfied",
            "evidence_version": "wp-audit-failover/1",
        })


def _trace_append_review_edge(
    target_id: str, span_id: str, edges: list[dict],
    existing_edges: set[tuple[object, object, object]],
) -> None:
    key = (target_id, span_id, "reviews")
    if key not in existing_edges:
        existing_edges.add(key)
        edges.append({
            "flow_id": f"rev:{target_id}->{span_id}",
            "from_endpoint_id": target_id,
            "to_endpoint_id": span_id,
            "relation_type": "reviews",
            "state": "satisfied",
            "evidence_version": "wp-audit-receipt/1",
        })


def _trace_add_review_node(
    receipt: Mapping,
    receipt_role: str,
    wp_key: str,
    anchor_sha: str,
    task_key: str,
    target_span: Mapping,
    spans: list[dict],
    edges: list[dict],
    existing_edges: set[tuple[object, object, object]],
    *,
    advisory: bool = False,
    telemetry: Mapping[str, list[dict]] | None = None,
    slice_id: str = "",
    plan_id: str | None = None,
    plan_anchor_digest: str | None = None,
    catalog: object = None,
    pricing_table: Mapping | None = None,
    public_prior: Mapping | None = None,
    allow_prior_fallback: bool = True,
    seat: Mapping | None = None,
    req_dir: Path | None = None,
    root: Path | None = None,
    budget: dict | None = None,
) -> None:
    record_id = _trace_audit_record_id(
        receipt_role, wp_key, anchor_sha, receipt)
    span_id = _trace_audit_span_id(
        task_key, receipt_role, wp_key, anchor_sha, receipt)
    is_advisory = advisory or _is_advisory_role(receipt_role)
    if is_advisory:
        track_id = "cli_dispatch:advisory"
    elif receipt_role.upper().startswith("SUP-"):
        track_id = "cli_dispatch:supervision"
    else:
        track_id = "cli_dispatch:review"
    verdict = _text(receipt.get("verdict"))
    status = _trace_audit_verdict_status(verdict)
    seat_obj = receipt.get("seat") if isinstance(receipt.get("seat"), Mapping) else {}
    pool = _text(seat_obj.get("pool"))
    model = _text(seat_obj.get("model_id")) or _text(seat_obj.get("model"))
    observed_model = _text(seat_obj.get("observed_model_id"))
    span: dict = {
        "span_id": span_id,
        "node_id": span_id,
        "track_id": track_id,
        "source_kind": "cli_dispatch",
        "source_record_id": record_id,
        "wp_id": wp_key,
        "slice_id": slice_id or _text(receipt.get("slice_id")),
        "plan_id": plan_id,
        "plan_anchor_digest": plan_anchor_digest,
        "receipt_role": receipt_role,
        "ts_ms": None,
        "duration_ms": None,
        "status": status,
        "label": f"Advisory {receipt_role}" if is_advisory else f"Audit {receipt_role}",
        "is_model_call": True,
        "pool": pool,
        "configured_model": model,
        "selected_model": model,
        "observed_model_id": observed_model,
    }
    if verdict:
        span["audit_verdict"] = verdict
    matched = _trace_match_audit_telemetry(telemetry, receipt, slice_id, wp_key, receipt_role)
    _trace_attach_review_evidence(
        span, matched, receipt=receipt, seat=seat, receipt_role=receipt_role,
        wp_key=wp_key, slice_id=slice_id, verdict=verdict, pool=pool,
        model=model, observed_model=observed_model, catalog=catalog,
        pricing_table=pricing_table, public_prior=public_prior,
        allow_prior_fallback=allow_prior_fallback, req_dir=req_dir,
        root=root, budget=budget, is_advisory=is_advisory)
    if is_advisory:
        span["role_label"] = "顾问席（0 票权）"
        _apply_advisory_span_fields(span, receipt_role, force=True)
    spans.append(span)
    _trace_append_audit_failover_nodes(
        receipt, receipt_role, wp_key, anchor_sha, task_key,
        span_id, track_id, spans, edges, existing_edges,
        slice_id=slice_id, plan_id=plan_id,
        plan_anchor_digest=plan_anchor_digest, telemetry=telemetry,
        pricing_table=pricing_table, public_prior=public_prior,
        allow_prior_fallback=allow_prior_fallback,
    )
    _trace_append_review_edge(target_span["span_id"], span_id, edges, existing_edges)


def _trace_unique_tip_commit(
    root: Path,
    matched_commits: list[Mapping],
) -> Mapping | None:
    if len(matched_commits) < 2:
        return matched_commits[0] if len(matched_commits) == 1 else None
    pairs: list[tuple[Mapping, str]] = []
    for item in matched_commits:
        sha = (_text(item.get("commit")) or "").lower()
        if not _HEX40_RE.match(sha):
            return None
        pairs.append((item, sha))
    git_fn = _trace_git_fn()
    if git_fn is None:
        return None
    tips: list[Mapping] = []
    for idx, (commit, cand_sha) in enumerate(pairs):
        if all(
            git_fn(root, "merge-base", "--is-ancestor", other_sha, cand_sha) is not None
            for other_idx, (_, other_sha) in enumerate(pairs)
            if other_idx != idx
        ):
            tips.append(commit)
    return tips[0] if len(tips) == 1 else None


def _trace_audit_target(
    req_dir: Path,
    root: Path,
    budget: dict,
    commits: list,
    wp_key: str,
    anchor_sha: str,
    candidates: list[dict],
    *,
    manifest_code_anchor: str | None = None,
) -> dict | None:
    norm_anchor = (anchor_sha or "").strip().lower()
    if not norm_anchor:
        return None
    matched_commits: list[Mapping] = []
    for c in commits:
        if not isinstance(c, Mapping):
            continue
        wp = _text(c.get("wp_id")) or _text(c.get("work_package"))
        sha = (_text(c.get("commit")) or "").lower()
        if wp == wp_key and sha == norm_anchor:
            matched_commits.append(c)
    if len(matched_commits) > 1:
        return None
    commit: Mapping | None = matched_commits[0] if matched_commits else None
    if commit is None:
        manifest_anchor = (_text(manifest_code_anchor) or "").lower()
        if not (_HEX40_RE.match(manifest_anchor) and norm_anchor == manifest_anchor):
            return None
        for c in commits:
            if not isinstance(c, Mapping):
                continue
            if wp_key == "__integration__":
                sha = (_text(c.get("commit")) or "").lower()
                if sha == manifest_anchor:
                    matched_commits.append(c)
            else:
                wp = _text(c.get("wp_id")) or _text(c.get("work_package"))
                if wp == wp_key:
                    matched_commits.append(c)
        if wp_key == "__integration__":
            commit = matched_commits[0] if len(matched_commits) == 1 else None
        else:
            commit = _trace_unique_tip_commit(root, matched_commits)
        if commit is None:
            return None
    did = _manifest_commit_dispatch_id(req_dir, root, commit, budget)
    if not did:
        return None
    filtered = [sp for sp in candidates if _text(sp.get("source_record_id")) == did]
    if "attempt_index" in commit:
        attempt = commit.get("attempt_index")
        if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
            return None
        suffix = f":{attempt}"
        filtered = [
            sp for sp in filtered
            if isinstance(_text(sp.get("span_id")), str) and _text(sp.get("span_id")).endswith(suffix)
        ]
    if len(filtered) != 1:
        return None
    return filtered[0]


def _trace_audit_visible(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    seat: Mapping,
) -> bool:
    if seat.get("disclosed") is False:
        return False
    if not bool(seat.get("blind")):
        return True
    if seat.get("disclosed") is not True:
        return False
    plan_id = _text(manifest.get("plan_id"))
    plan_sha256 = _text(manifest.get("plan_sha256"))
    if not plan_id or not plan_sha256:
        return False
    ledger = _read_catalog_json(req_dir / "plan-review-ledger.json", root, budget)
    if not isinstance(ledger, Mapping):
        return False
    if ledger.get("schema") != "plan-cross-review-ledger/1":
        return False
    plans = ledger.get("plans")
    if not isinstance(plans, Mapping):
        return False
    record = plans.get(plan_id)
    if not isinstance(record, dict):
        return False
    if _text(record.get("plan_id")) != plan_id:
        return False
    if _text(record.get("superseded_by")):
        return False
    anchor = record.get("anchor")
    if not isinstance(anchor, Mapping):
        return False
    if _text(anchor.get("plan_sha256")) != plan_sha256:
        return False
    sealed_at = record.get("r1_sealed_at")
    if isinstance(sealed_at, bool) or not isinstance(sealed_at, int) or sealed_at <= 0:
        return False
    try:
        visibility = round_visibility(record, actor_role="viewer")
    except PlanCrossReviewPolicyError:
        return False
    if not isinstance(visibility, Mapping):
        return False
    return visibility.get("blind_isolated") is False


def _trace_wp_review_seats(
    wp_cfg: Mapping,
) -> list[tuple[Mapping, bool]]:
    out: list[tuple[Mapping, bool]] = []
    formal = wp_cfg.get("audit_seats")
    if isinstance(formal, list):
        out.extend((seat, False) for seat in formal if isinstance(seat, Mapping))
    advisory = wp_cfg.get("advisory_audit_seats")
    if isinstance(advisory, list):
        out.extend((seat, True) for seat in advisory if isinstance(seat, Mapping))
    return out


def _trace_load_visible_audit_receipt(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    by_source: dict,
    seat: Mapping,
    advisory: bool,
    *,
    slice_id: str,
    wp_key: str,
    policy_digest: str,
    superseded_paths: set[str],
) -> tuple[Mapping, str, str] | None:
    """Validate and load one non-superseded audit receipt bound to the manifest seat."""
    if not _trace_audit_visible(req_dir, root, manifest, budget, seat):
        return None
    if bool(seat.get("absent")) or seat.get("present") is False:
        return None
    rel_path = seat.get("audit_receipt_path")
    if not rel_path:
        return None
    norm_rel = str(rel_path).replace("\\", "/").strip()
    if norm_rel in superseded_paths:
        return None
    r_path = _resolve_dual_base_relpath(req_dir, root, rel_path, budget=budget)
    if r_path is None:
        _trace_record_diag_note(by_source, "unsafe_paths", str(rel_path))
        return None
    receipt = _read_catalog_json(r_path, root, budget)
    if not isinstance(receipt, Mapping) or receipt.get("schema") != "wp-audit-receipt/1":
        return None
    if receipt.get("superseded") or _text(receipt.get("superseded_by")):
        return None
    if _text(receipt.get("slice_id")) != slice_id or _text(receipt.get("wp_id")) != wp_key:
        return None
    seat_role = _text(seat.get("role")) or (_text(seat.get("seat")) if advisory else None)
    seat_obj = receipt.get("seat")
    receipt_role = _text(seat_obj.get("role")) if isinstance(seat_obj, Mapping) else None
    if not seat_role or not receipt_role or receipt_role != seat_role:
        return None
    if _text(receipt.get("effective_policy_digest")) != policy_digest:
        return None
    anchor_sha = (_text(receipt.get("code_anchor_commit")) or "").lower()
    return receipt, receipt_role, anchor_sha


def _trace_manifest_review_entries(
    manifest: Mapping,
) -> list[tuple[str, list[tuple[Mapping, bool]]]]:
    entries: list[tuple[str, list[tuple[Mapping, bool]]]] = []
    integration_seats: list[tuple[Mapping, bool]] = []
    wps = manifest.get("work_packages")
    if isinstance(wps, Mapping):
        for wp_id, wp_cfg in sorted(wps.items()):
            if not isinstance(wp_cfg, Mapping):
                continue
            wp_key = _text(wp_id)
            seats = _trace_wp_review_seats(wp_cfg)
            if not wp_key or not seats:
                continue
            if wp_key == "__integration__":
                integration_seats.extend(seats)
            else:
                entries.append((wp_key, seats))
    top_integration = manifest.get("integration_audit_seats")
    if isinstance(top_integration, list):
        integration_seats.extend(
            (seat, False) for seat in top_integration if isinstance(seat, Mapping)
        )
    for adv_key in ("integration_advisory_audit_seats", "advisory_audit_seats"):
        top_adv = manifest.get(adv_key)
        if isinstance(top_adv, list):
            integration_seats.extend(
                (seat, True) for seat in top_adv if isinstance(seat, Mapping)
            )
    if integration_seats:
        entries.append(("__integration__", integration_seats))
    return entries


def _trace_index_review_targets(spans: list[dict]) -> tuple[dict, set[str]]:
    spans_by_wp: dict[str, list[dict]] = {}
    seen_span_ids: set[str] = set()
    for span in spans:
        span_id = _text(span.get("span_id"))
        if span_id:
            seen_span_ids.add(span_id)
        wp = _text(span.get("wp_id"))
        if wp:
            spans_by_wp.setdefault(wp, []).append(span)
    return spans_by_wp, seen_span_ids


def _trace_append_audit_reviews(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    slice_id: str,
    task_key: str,
    spans: list[dict],
    edges: list[dict],
    by_source: dict,
    *,
    telemetry: Mapping[str, list[dict]] | None = None,
    catalog: object = None,
    pricing_table: Mapping | None = None,
    public_prior: Mapping | None = None,
    allow_prior_fallback: bool = True,
) -> None:
    review_entries = _trace_manifest_review_entries(manifest)
    if not review_entries:
        return
    policy_digest = _text(manifest.get("effective_policy_digest"))
    if not policy_digest:
        return
    superseded_paths = {
        p.replace("\\", "/").strip()
        for p in (manifest.get("superseded_audit_receipt_paths") or [])
        if isinstance(p, str) and p.strip()
    }
    commits = manifest.get("commits") if isinstance(manifest.get("commits"), list) else []
    manifest_code_anchor = _text(manifest.get("code_anchor_commit"))
    plan_id = _text(manifest.get("plan_id"))
    plan_sha = _text(manifest.get("plan_sha256"))
    exec_spans = list(spans)
    spans_by_wp, seen_span_ids = _trace_index_review_targets(exec_spans)
    existing_edges = {
        (e.get("from_endpoint_id"), e.get("to_endpoint_id"), e.get("relation_type")) for e in edges
    }
    for wp_key, seats in review_entries:
        if budget.get("exhausted"):
            continue
        candidates = exec_spans if wp_key == "__integration__" else (spans_by_wp.get(wp_key) or [])
        for seat, advisory in seats:
            loaded = _trace_load_visible_audit_receipt(
                req_dir,
                root,
                manifest,
                budget,
                by_source,
                seat,
                advisory,
                slice_id=slice_id,
                wp_key=wp_key,
                policy_digest=policy_digest,
                superseded_paths=superseded_paths,
            )
            if loaded is None:
                continue
            receipt, receipt_role, anchor_sha = loaded
            audit_span_id = _trace_audit_span_id(
                task_key, receipt_role, wp_key, anchor_sha, receipt)
            if audit_span_id in seen_span_ids:
                continue
            target_span = _trace_audit_target(
                req_dir,
                root,
                budget,
                commits,
                wp_key,
                anchor_sha,
                candidates,
                manifest_code_anchor=manifest_code_anchor,
            )
            if not target_span:
                continue
            seen_span_ids.add(audit_span_id)
            _trace_add_review_node(
                receipt,
                receipt_role,
                wp_key,
                anchor_sha,
                task_key,
                target_span,
                spans,
                edges,
                existing_edges,
                advisory=advisory,
                telemetry=telemetry,
                slice_id=slice_id,
                plan_id=plan_id,
                plan_anchor_digest=plan_sha,
                catalog=catalog,
                pricing_table=pricing_table,
                public_prior=public_prior,
                allow_prior_fallback=allow_prior_fallback,
                seat=seat, req_dir=req_dir, root=root, budget=budget,
            )


def _trace_manifest_span_from_record(
    rec: Mapping,
    task_key: str,
    slice_id: str,
    plan_id: str | None,
    anchor: str | None,
    *,
    catalog: object = None,
    pricing_table: Mapping | None = None,
    public_prior: Mapping | None = None,
    allow_prior_fallback: bool = True,
) -> dict:
    kind, did, attempt = rec["source_kind"], rec["dispatch_id"], rec["attempt_index"]
    role = _text(rec.get("role"))
    pool = _text(rec.get("pool"))
    model = _text(rec.get("model"))
    is_watched = kind == "watched_exec"
    is_model_call = (
        False if is_watched
        else (bool(rec.get("is_model_call")) if "is_model_call" in rec else True)
    )
    track_id = "watched_exec" if is_watched else _dispatch_track(role)[0]
    span_id = f"manifest:{task_key}:{kind}:{did}:{attempt}"
    effective_prior = public_prior if allow_prior_fallback else None
    cost_est = resolve_effective_record_cost(
        rec, pricing_table=pricing_table, prior=effective_prior,
    )
    credit = rec.get("credit_multiplier")
    norm = _dispatch_analytics.normalize_telemetry_timestamps(rec)
    span_item: dict = {
        "span_id": span_id,
        "node_id": span_id,
        "track_id": track_id,
        "source_kind": kind,
        "source_record_id": did,
        "wp_id": rec.get("wp_id"),
        "slice_id": _text(rec.get("slice_id")) or slice_id,
        "plan_id": _text(rec.get("plan_id")) or plan_id,
        "plan_anchor_digest": _text(rec.get("plan_anchor_digest")) or anchor,
        "ts_ms": norm["display_ts_ms"],
        "duration_ms": norm["duration_ms"],
        "status": _dispatch_status(rec),
        "label": f"{role or kind} #{attempt}",
        "pool": pool,
        "configured_model": None if is_watched else (_text(rec.get("configured_model")) or model),
        "selected_model": None if is_watched else (_text(rec.get("selected_model")) or model),
        "observed_model_id": None if is_watched else _text(rec.get("observed_model_id")),
        "is_model_call": is_model_call,
        "token_usage": (
            copy.deepcopy(rec.get("token_usage"))
            if isinstance(rec.get("token_usage"), Mapping) else None
        ),
        "cost_estimate": cost_est,
        "cost_source": _text(cost_est.get("cost_source")) or _text(rec.get("cost_source")) or "unknown",
        "scheduling_decision": _dispatch_scheduling(rec, pool, attempt),
        "credit_multiplier": credit if (_number(credit) and float(credit) >= 0) else None,
        "raw_detail": {
            "role": rec.get("role"),
            "ok": rec.get("ok"),
            "semantic_state": rec.get("semantic_state"),
            "error_code": rec.get("error_code"),
        },
    }
    if norm["finished_at_ms"] is not None:
        span_item["finished_ts_ms"] = norm["finished_at_ms"]
    if _is_advisory_role(role):
        span_item["role_label"] = "顾问席（0 票权）"
    _apply_advisory_span_fields(span_item, role)
    return _enrich_span_semantics(span_item, rec, catalog)


def _trace_build_manifest_spans_and_edges(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    telemetry: dict[str, list[dict]],
    run_id: str,
    slice_id: str,
    task_key: str,
    *,
    conflicted_dispatch_ids: set[str] | frozenset[str] | None = None,
    catalog: object = None,
    pricing_table: Mapping | None = None,
    public_prior: Mapping | None = None,
    allow_prior_fallback: bool = True,
) -> tuple[list[dict], list[dict]]:
    commits = manifest.get("commits") if isinstance(manifest.get("commits"), list) else []
    anchor = _text(manifest.get("plan_sha256"))
    plan_id = _text(manifest.get("plan_id"))
    bound: list[tuple[str, str, int, dict]] = []
    seen: set[tuple[str, str, int]] = set()
    for commit in commits:
        if not isinstance(commit, Mapping) or budget.get("exhausted"):
            continue
        for rec in _trace_bind_commit_records(
            commit, req_dir, root, budget, telemetry, run_id, slice_id, anchor,
            conflicted_dispatch_ids=conflicted_dispatch_ids,
        ):
            kind, did, attempt = rec["source_kind"], rec["dispatch_id"], rec["attempt_index"]
            if (kind, did, attempt) in seen:
                continue
            seen.add((kind, did, attempt))
            span_item = _trace_manifest_span_from_record(
                rec, task_key, slice_id, plan_id, anchor,
                catalog=catalog, pricing_table=pricing_table, public_prior=public_prior,
                allow_prior_fallback=allow_prior_fallback,
            )
            bound.append((kind, did, attempt, span_item))
    ordered = sorted(bound, key=lambda x: (x[0], x[1], x[2]))
    edges = [
        {
            "flow_id": f"sup:{p[1]}:{p[2]}->{c[2]}",
            "from_endpoint_id": p[3]["span_id"],
            "to_endpoint_id": c[3]["span_id"],
            "relation_type": "supersedes",
            "state": "satisfied",
            "evidence_version": "dispatch-governance-manifest/1",
        }
        for p, c in zip(ordered, ordered[1:])
        if p[0] == c[0] and p[1] == c[1] and c[2] - p[2] == 1
    ]
    return [item[3] for item in bound], edges


def _trace_git_parents(
    root: Path, shas: list[str], hex40: re.Pattern[str], *,
    git_cache: Mapping | None = None,
) -> dict[str, list[str]] | None:
    if not shas:
        return None
    unique_shas: list[str] = []
    seen: set[str] = set()
    total_len = 0
    for sha in shas:
        if not isinstance(sha, str) or not hex40.match(sha):
            return None
        low = sha.lower()
        if low in seen:
            return None
        seen.add(low)
        unique_shas.append(low)
        total_len += len(low) + 1
    if total_len > 24000:
        return None
    if isinstance(git_cache, Mapping):
        parents_map = git_cache.get("parents_map")
        if isinstance(parents_map, Mapping) and all(
            s in parents_map for s in unique_shas
        ):
            cached: dict[str, list[str]] = {}
            for sha_low in unique_shas:
                parents = parents_map.get(sha_low)
                if (
                    not isinstance(parents, (list, tuple))
                    or not parents
                    or any(
                        not isinstance(p, str) or not hex40.match(p)
                        for p in parents
                    )
                ):
                    return None
                cached[sha_low] = [p.lower() for p in parents]
            return cached
    from . import runtime_lifecycle_scanner as _rl_scanner

    git_fn = getattr(_rl_scanner, "_git", None)
    if not callable(git_fn):
        return None
    raw = git_fn(
        root, "log", "--no-walk=unsorted", "--format=%H %P", *unique_shas, "--"
    )
    if not isinstance(raw, str) or not raw.strip():
        return None
    parents_by_sha: dict[str, list[str]] = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split()
        sha_low = parts[0].lower()
        if not hex40.match(sha_low) or sha_low not in seen or sha_low in parents_by_sha:
            return None
        parents = [p.lower() for p in parts[1:]]
        if not parents or any(not hex40.match(p) for p in parents):
            return None
        parents_by_sha[sha_low] = parents
    if set(parents_by_sha.keys()) != seen:
        return None
    return parents_by_sha


def _trace_validate_history_dag(
    base_low: str,
    parents_by_sha: Mapping[str, list[str]],
    commit_did: Mapping[str, str],
) -> str | None:
    exec_set = set(parents_by_sha.keys())
    if not exec_set or base_low in exec_set:
        return None
    children: dict[str, list[str]] = {}
    for sha_low, parents in parents_by_sha.items():
        if not parents:
            return None
        for parent in parents:
            if parent != base_low and parent not in exec_set:
                return None
            children.setdefault(parent, []).append(sha_low)
    state: dict[str, int] = {}
    for start in sorted(exec_set):
        if state.get(start, 0) != 0:
            continue
        stack: list[tuple[str, int]] = [(start, 0)]
        state[start] = 1
        while stack:
            node, idx = stack[-1]
            nxt_list = children.get(node) or ()
            if idx >= len(nxt_list):
                state[node] = 2
                stack.pop()
                continue
            stack[-1] = (node, idx + 1)
            nxt = nxt_list[idx]
            nxt_state = state.get(nxt, 0)
            if nxt_state == 1:
                return None
            if nxt_state == 0:
                state[nxt] = 1
                stack.append((nxt, 0))
    direct_children = children.get(base_low) or []
    if not direct_children:
        return None
    reachable: set[str] = set()
    queue = list(direct_children)
    while queue:
        cur = queue.pop()
        if cur in reachable:
            continue
        reachable.add(cur)
        for nxt in children.get(cur) or ():
            if nxt not in reachable:
                queue.append(nxt)
    if reachable != exec_set:
        return None
    is_single_chain = (
        len(direct_children) == 1
        and all(
            len(parents_by_sha[node]) == 1 and len(children.get(node) or ()) <= 1
            for node in exec_set
        )
    )
    if is_single_chain:
        return commit_did.get(direct_children[0])
    digest = hashlib.sha256(
        "|".join(sorted(commit_did.values())).encode("utf-8")
    ).hexdigest()[:12]
    return f"hist-{digest}"


def _trace_history_run(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    telemetry: dict[str, list[dict]],
    *,
    project_id: str | None = None,
    conflicted_dispatch_ids: set[str] | frozenset[str] | None = None,
    git_cache: Mapping | None = None,
) -> str | None:
    hex40 = _HEX40_RE
    hex64 = _HEX64_RE
    base_sha = _text(manifest.get("base_commit"))
    raw_plan_sha = manifest.get("plan_sha256")
    plan_sha = _text(raw_plan_sha)
    if raw_plan_sha is not None and (not plan_sha or not hex64.match(plan_sha)):
        return None
    slice_id = _text(manifest.get("slice_id"))
    if not base_sha or not hex40.match(base_sha) or not slice_id:
        return None
    commits = manifest.get("commits") if isinstance(manifest.get("commits"), list) else []
    if not commits:
        return None
    conflicted = conflicted_dispatch_ids or ()
    commit_did: dict[str, str] = {}
    validated_shas: list[str] = []
    for item in commits:
        if not isinstance(item, Mapping) or budget.get("exhausted"):
            return None
        sha = _text(item.get("commit"))
        if not sha or not hex40.match(sha) or sha.lower() in commit_did:
            return None
        did = _manifest_commit_dispatch_id(req_dir, root, item, budget)
        if not did:
            return None
        wp_id = _text(item.get("wp_id")) or _text(item.get("work_package"))
        proj_recs = [
            r for r in telemetry.get(did, ())
            if isinstance(r, Mapping)
            and (project_id is None or _text(r.get("project_id")) == project_id)
        ]
        if not proj_recs:
            return None
        if any(_text(r.get("slice_id")) not in (None, slice_id) for r in proj_recs):
            return None
        matched = []
        for r in proj_recs:
            r_wp = _text(r.get("wp_id"))
            if wp_id and r_wp and r_wp != wp_id:
                continue
            r_did = _text(r.get("dispatch_id")) or did
            if r_did != did:
                continue
            matched.append(r)
        if not matched:
            return None
        for r in matched:
            if did in conflicted and _text(r.get("slice_id")) is None:
                return None
            r_anchor = _text(r.get("plan_anchor_digest"))
            if plan_sha is None:
                if r_anchor is not None:
                    return None
            elif r_anchor != plan_sha:
                return None
        sha_low = sha.lower()
        commit_did[sha_low] = did
        validated_shas.append(sha_low)
    if git_cache is None:
        parents_by_sha = _trace_git_parents(root, validated_shas, hex40)
    else:
        parents_by_sha = _trace_git_parents(
            root, validated_shas, hex40, git_cache=git_cache,
        )
    if parents_by_sha is None:
        return None
    return _trace_validate_history_dag(base_sha.lower(), parents_by_sha, commit_did)


def _trace_scan_one_manifest(
    root: Path,
    project_id: str,
    telemetry: Mapping,
    req_dir: Path,
    git_cache: Mapping | None,
    *,
    raise_on_budget: bool = True,
) -> dict | None:
    trace_json_cache: dict = {}
    owner_budget = _semantic_budget()
    owner_budget["trace_json_cache"] = trace_json_cache
    manifest = _read_catalog_json(req_dir / "dispatch-manifest.json", root, owner_budget)
    if owner_budget.get("exhausted") or owner_budget.get("truncated"):
        if raise_on_budget:
            raise _trace_task_error(503, "trace_source_unavailable")
        return None
    if not isinstance(manifest, Mapping) or manifest.get("schema") != "dispatch-governance-manifest/1":
        return None
    proj = _text(manifest.get("project_id"))
    if proj is not None and proj != project_id:
        return None
    slice_id = _text(manifest.get("slice_id"))
    if not slice_id:
        return None
    explicit_run = _text(manifest.get("run_id"))
    if explicit_run is not None and proj is None:
        return None
    task_budget = _semantic_budget()
    task_budget["trace_json_cache"] = trace_json_cache
    task_budget["fingerprint"] = owner_budget["fingerprint"]
    run_id = explicit_run
    if run_id is None:
        run_id = _trace_history_run(
            req_dir, root, manifest, owner_budget, telemetry,
            project_id=project_id, git_cache=git_cache,
        )
    elif explicit_run is not None:
        _trace_preread_manifest_result(req_dir, root, task_budget)
    commit_dids: set[str] = set()
    commits = manifest.get("commits") if isinstance(manifest.get("commits"), list) else []
    if run_id:
        for commit in commits:
            if not isinstance(commit, Mapping) or owner_budget.get("exhausted"):
                continue
            did = _manifest_commit_dispatch_id(req_dir, root, commit, owner_budget)
            if did:
                commit_dids.add(did)
    return {
        "req_dir": req_dir,
        "manifest": manifest,
        "commit_dids": frozenset(commit_dids),
        "run_id": run_id,
        "budget": task_budget,
        "trace_json_cache": trace_json_cache,
        "slice_id": slice_id,
    }


def _trace_scan_manifest_entries(
    root: Path,
    project_id: str,
    telemetry: Mapping,
    *,
    git_cache: Mapping | None = None,
    raise_on_budget: bool = True,
) -> tuple[dict[str, str], set[str], list[dict]]:
    req_root = root / "coordination" / "requests"
    if not req_root.is_dir():
        return {}, set(), []
    owners: dict[str, set[str]] = {}
    entries: list[dict] = []
    for req_dir in sorted(req_root.iterdir()):
        if not req_dir.is_dir():
            continue
        entry = _trace_scan_one_manifest(
            root, project_id, telemetry, req_dir, git_cache,
            raise_on_budget=raise_on_budget,
        )
        if entry is None:
            continue
        entries.append(entry)
        if entry["run_id"]:
            for did in entry["commit_dids"]:
                owners.setdefault(did, set()).add(entry["slice_id"])
    conflicted = {did for did, slices in owners.items() if len(slices) >= 2}
    unique_map = {
        did: next(iter(slices))
        for did, slices in owners.items() if len(slices) == 1
    }
    return unique_map, conflicted, entries


def _trace_collect_verified_manifest_dispatch_owners(
    root: Path,
    project_id: str,
    telemetry: Mapping,
) -> tuple[dict[str, str], set[str]]:
    unique_map, conflicted, _entries = _trace_scan_manifest_entries(
        root, project_id, telemetry,
    )
    return unique_map, conflicted


def build_verified_dispatch_slice_map(root: Path, project_id: str) -> dict[str, str]:
    """Return unique verified dispatch_id -> slice_id bindings for analytics."""
    proj = _text(project_id)
    if not proj:
        return {}
    try:
        telemetry, _by_source = _trace_index_telemetry(Path(root), proj)
    except (TraceTaskError, OSError, ValueError):
        return {}
    git_cache = _trace_build_scan_git_cache(Path(root))
    unique_map, _conflicted, _entries = _trace_scan_manifest_entries(
        Path(root), proj, telemetry, git_cache=git_cache,
        raise_on_budget=False,
    )
    return unique_map


def _trace_manifest_plan_title(
    req_dir: Path, root: Path, manifest: Mapping, budget: dict,
) -> str | None:
    plan_sha = _text(manifest.get("plan_sha256"))
    candidates = _semantic_plan_candidates(req_dir, root, manifest, {}, budget)
    fallback_title: str | None = None
    for path in candidates:
        if budget.get("exhausted"):
            break
        got = _safe_read_catalog_bytes(
            path, root, budget, max_bytes=budget["max_plan_bytes"],
        )
        if got is None or got[1]:
            continue
        info = _parse_plan_markdown_titles(got[0])
        title = _clean_display_title_text(info.get("slice_title"))
        if not title:
            continue
        if plan_sha and info.get("sha256") == plan_sha:
            return title
        if fallback_title is None:
            fallback_title = title
    return fallback_title


def _trace_count_manifest_spans(
    req_dir, root, manifest, budget, telemetry, run_id, slice_id, task_key,
    conflicted_dids,
):
    spans, edges = _trace_build_manifest_spans_and_edges(
        req_dir, root, manifest, budget, telemetry, run_id, slice_id, task_key,
        conflicted_dispatch_ids=conflicted_dids,
    )
    _trace_append_audit_reviews(
        req_dir, root, manifest, budget, slice_id, task_key, spans, edges, {},
        telemetry=telemetry, allow_prior_fallback=False,
    )
    _trace_append_produces_edges(manifest, spans, edges)
    _trace_append_plan_stage(
        req_dir, root, manifest, budget, spans, edges)
    return len(spans)


def _trace_build_manifest_root_task(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    telemetry: dict[str, list[dict]],
    project_id: str,
    slice_id: str,
    run_id: str,
    task_key: str,
    req_by_source: dict,
    conflicted_dids: set[str],
    *,
    git_cache: Mapping | None = None,
) -> dict:
    """Build the summary task entry for one validated dispatch manifest."""
    status, finished_at_ms, term_src = _trace_manifest_outcome(
        req_dir, root, manifest, budget, telemetry, project_id, slice_id, run_id,
        git_cache=git_cache,
    )
    obs_start, obs_end, obs_dur, time_src = _trace_manifest_observed_bounds(
        req_dir, root, manifest, budget, telemetry, run_id, slice_id,
        conflicted_dispatch_ids=conflicted_dids,
    )
    started_at_ms = _trace_parse_terminal_at_ms(manifest.get("started_at"))
    if term_src == "result_md_declared":
        if started_at_ms is None and obs_start is not None:
            started_at_ms = obs_start
        if finished_at_ms is None and obs_end is not None:
            finished_at_ms = obs_end
    if status == "unknown":
        finished_at_ms = None
    title = (
        _clean_display_title_text(manifest.get("title"))
        or _trace_manifest_plan_title(req_dir, root, manifest, budget)
        or slice_id
    )
    duration_ms = _trace_task_duration_ms(started_at_ms, finished_at_ms, obs_dur)
    span_count = _trace_count_manifest_spans(
        req_dir, root, manifest, budget, telemetry, run_id, slice_id,
        task_key, conflicted_dids)
    s5_evidence = _trace_manifest_s5_evidence(req_dir, root, manifest, budget)
    root_task = {
        "task_key": task_key,
        "run_version": run_id,
        "_request_id": req_dir.name,
        "title": title,
        "status": status,
        "started_at_ms": started_at_ms,
        "finished_at_ms": finished_at_ms,
        "terminal_source": term_src,
        "observed_started_at_ms": obs_start,
        "observed_finished_at_ms": obs_end,
        "observed_duration_ms": obs_dur,
        "duration_ms": duration_ms,
        "span_count": span_count,
        "time_source": time_src,
        "source_kind": "dispatch_manifest",
        "spans": [],
        "edges": [],
        "by_source": req_by_source,
    }
    if s5_evidence is not None:
        root_task["s5_evidence"] = s5_evidence
    return root_task


def _trace_populate_selected_manifest_task(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    telemetry: dict[str, list[dict]],
    run_id: str,
    slice_id: str,
    task_key: str,
    root_task: dict,
    req_by_source: dict,
    *,
    conflicted_dids: set[str],
    pricing_table: Mapping | None,
    public_prior: Mapping | None,
    allow_prior_fallback: bool = True,
) -> None:
    """Populate spans, pending WP markers, and dependency/review edges for a selected task."""
    plan_id = _text(manifest.get("plan_id"))
    catalog = _load_semantic_work_package_catalog(
        root,
        target_dispatch_ids=list(telemetry.keys())[:_SEMANTIC_RECENT_TARGET_LIMIT],
        target_plan_ids=[plan_id] if plan_id else [],
        target_slice_ids=[slice_id],
    )
    spans, edges = _trace_build_manifest_spans_and_edges(
        req_dir, root, manifest, budget, telemetry, run_id, slice_id, task_key,
        conflicted_dispatch_ids=conflicted_dids,
        catalog=catalog, pricing_table=pricing_table, public_prior=public_prior,
        allow_prior_fallback=allow_prior_fallback,
    )
    span_by_wp: dict[str, list[dict]] = {}
    for sp in spans:
        wp = _text(sp.get("wp_id"))
        if wp:
            span_by_wp.setdefault(wp, []).append(sp)
    edges.extend(
        _trace_collect_depends_on_edges(req_dir, root, manifest, budget, span_by_wp, req_by_source)
    )
    _trace_append_audit_reviews(
        req_dir, root, manifest, budget, slice_id, task_key, spans, edges, req_by_source,
        telemetry=telemetry, catalog=catalog,
        pricing_table=pricing_table, public_prior=public_prior,
        allow_prior_fallback=allow_prior_fallback,
    )
    _trace_append_produces_edges(manifest, spans, edges)
    _trace_append_plan_stage(
        req_dir, root, manifest, budget, spans, edges,
        catalog=catalog, project_id=_text(manifest.get("project_id")),
    )
    s5_evidence = _trace_public_s5_evidence(root_task.get("s5_evidence"))
    if s5_evidence is not None:
        for span in spans:
            if isinstance(span, dict) and not isinstance(span.get("s5_evidence"), Mapping):
                span["s5_evidence"] = copy.deepcopy(s5_evidence)
    if budget.get("exhausted") or budget.get("truncated"):
        raise _trace_task_error(503, "trace_source_unavailable")
    root_task["spans"] = spans
    root_task["_pending_wps"] = [
        wp for wp, entries in span_by_wp.items()
        if any(isinstance(e, Mapping) and e.get("_pending_wp") for e in entries)
    ]
    root_task["edges"] = edges


def _trace_collect_manifest_tasks(
    root: Path,
    project_id: str,
    *,
    selected_runs: set[tuple[str, str]] | None = None,
    is_viewer: bool = False,
    salt: str = "",
    global_config_path=None,
) -> list[dict]:
    req_root = root / "coordination" / "requests"
    if not req_root.is_dir():
        return []
    telemetry, by_source = _trace_index_telemetry(root, project_id)
    git_cache = _trace_build_scan_git_cache(root)
    _unique_owners, conflicted_dids, entries = _trace_scan_manifest_entries(
        root, project_id, telemetry, git_cache=git_cache,
    )
    pricing_loaded = False
    pricing_table: Mapping | None = None
    public_prior: Mapping | None = None
    allow_prior_fallback = False
    tasks, seen_keys = [], set()
    selected = selected_runs or set()
    for entry in entries:
        req_dir = entry["req_dir"]
        manifest = entry["manifest"]
        budget = entry["budget"]
        slice_id = _text(manifest.get("slice_id"))
        run_id = entry["run_id"]
        if (
            _text(manifest.get("run_id")) is None
            and (entry["commit_dids"] & conflicted_dids)
        ):
            run_id = _trace_history_run(
                req_dir, root, manifest, budget, telemetry,
                project_id=project_id, conflicted_dispatch_ids=conflicted_dids,
                git_cache=git_cache,
            )
        task_key = f"{req_dir.name}:{slice_id}" if slice_id else ""
        if not slice_id or not run_id or task_key in seen_keys:
            continue
        seen_keys.add(task_key)
        req_by_source = copy.deepcopy(by_source)
        root_task = _trace_build_manifest_root_task(
            req_dir, root, manifest, budget, telemetry, project_id,
            slice_id, run_id, task_key, req_by_source, conflicted_dids,
            git_cache=git_cache,
        )
        dto = _trace_project_public_dto(root_task, project_id, is_viewer, salt)
        is_selected = (dto.get("task_key"), dto.get("run_version")) in selected or (
            task_key,
            run_id,
        ) in selected
        if is_selected:
            if not pricing_loaded:
                pricing_table, public_prior, allow_prior_fallback = (
                    _trace_load_pricing_context(
                        root, global_config_path=global_config_path))
                pricing_loaded = True
            _trace_populate_selected_manifest_task(
                req_dir, root, manifest, budget, telemetry, run_id, slice_id,
                task_key, root_task, req_by_source,
                conflicted_dids=conflicted_dids,
                pricing_table=pricing_table, public_prior=public_prior,
                allow_prior_fallback=allow_prior_fallback,
            )
        tasks.append(root_task)
    return tasks


def _trace_viewer_item(item: Mapping, project_id: str, salt: str) -> dict:
    key = _trace_opaque_key("task", str(item.get("task_key") or ""), salt)
    run = _trace_opaque_key("run", str(item.get("run_version") or ""), salt)
    return {
        "task_key": key,
        "run_version": run,
        "title": "任务",
        "status": item.get("status") or "unknown",
        "started_at_ms": item.get("started_at_ms"),
        "finished_at_ms": item.get("finished_at_ms"),
        "terminal_source": None,
    }


def _trace_filter_acyclic_edges(raw_edges: list, valid_nodes: set[str]) -> tuple[list[dict], dict]:
    adj: dict[str, list[str]] = {nid: [] for nid in valid_nodes}
    seen_keys: set[tuple[str, str, str, str]] = set()
    candidates: list[tuple[str, str, str, str, str, str]] = []
    stats = {"edges_total": len(raw_edges), "missing_endpoints": 0, "duplicate_edges": 0, "cycle_edges": 0}
    for idx, edge in enumerate(raw_edges):
        if not isinstance(edge, Mapping):
            stats["missing_endpoints"] += 1
            continue
        src = _text(edge.get("from_endpoint_id") or edge.get("source") or edge.get("from"))
        dst = _text(edge.get("to_endpoint_id") or edge.get("target") or edge.get("to"))
        if not src or not dst or src not in valid_nodes or dst not in valid_nodes or src == dst:
            stats["missing_endpoints"] += 1
            continue
        raw_flow_id = _text(edge.get("flow_id")) or ""
        rel = _text(edge.get("relation_type")) or "depends_on"
        dedup_key = (src, dst, rel, raw_flow_id)
        if dedup_key in seen_keys:
            stats["duplicate_edges"] += 1
            continue
        seen_keys.add(dedup_key)
        adj[src].append(dst)
        flow_id = raw_flow_id or f"flow-{idx + 1}"
        ev = _text(edge.get("evidence_version")) or "trace/1"
        state = _text(edge.get("state")) or "satisfied"
        candidates.append((flow_id, src, dst, rel, ev, state))
    state_map: dict[str, int] = {}
    back_edges: set[tuple[str, str]] = set()
    for start in sorted(valid_nodes):
        if state_map.get(start, 0) != 0:
            continue
        stack: list[tuple[str, int]] = [(start, 0)]
        state_map[start] = 1
        while stack:
            node, pos = stack[-1]
            neighbors = adj.get(node) or ()
            if pos >= len(neighbors):
                state_map[node] = 2
                stack.pop()
                continue
            stack[-1] = (node, pos + 1)
            nxt = neighbors[pos]
            nxt_state = state_map.get(nxt, 0)
            if nxt_state == 1:
                back_edges.add((node, nxt))
            elif nxt_state == 0:
                state_map[nxt] = 1
                stack.append((nxt, 0))
    accepted: list[dict] = []
    for flow_id, src, dst, rel, ev, state in candidates:
        if (src, dst) in back_edges:
            stats["cycle_edges"] += 1
            continue
        accepted.append(
            {
                "flow_id": flow_id,
                "from_endpoint_id": src,
                "to_endpoint_id": dst,
                "relation_type": rel,
                "state": state,
                "evidence_version": ev,
            }
        )
    return accepted, stats


_TRACE_GLOBAL_DIAG_KEYS = frozenset({"corrupt", "unlinked", "unreadable"})


def _trace_revision_by_source(by_source: Mapping) -> dict:
    """Keep run-bound diagnostics only; global volatile counts stay in the response."""
    out: dict = {}
    for key, value in by_source.items():
        if isinstance(value, Mapping):
            out[key] = {
                sub_key: sub_value
                for sub_key, sub_value in value.items()
                if sub_key not in _TRACE_GLOBAL_DIAG_KEYS
            }
        else:
            out[key] = value
    return out


def _trace_projection_revision(
    epoch: str,
    task_dto: Mapping,
    tracks: list,
    spans: list,
    dag: Mapping,
    diag_task: Mapping,
    diag_page: Mapping,
    by_source: Mapping,
) -> str:
    payload = {
        "epoch": epoch,
        "task": dict(task_dto),
        "tracks": tracks,
        "spans": spans,
        "dag": dag,
        "task_diag": dict(diag_task),
        "page_diag": dict(diag_page),
        "by_source": _trace_revision_by_source(by_source),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return f"rev-{hashlib.sha256(raw).hexdigest()[:16]}"


def _trace_merge_pending_wp_nodes(
    task: Mapping,
    nodes: list[dict],
    valid_node_ids: set[str],
    is_viewer: bool,
    salt: str,
) -> None:
    raw_pending = task.get("_pending_wps")
    if not isinstance(raw_pending, list) or not raw_pending:
        return
    pending_wps: list[str] = []
    seen_wps: set[str] = set()
    for wp in raw_pending:
        text = _text(wp)
        if text and text not in seen_wps:
            seen_wps.add(text)
            pending_wps.append(text)
    if not pending_wps:
        return
    if len(nodes) + len(pending_wps) > 10000:
        raise _trace_task_error(413, "trace_scope_too_large")
    for idx, wp in enumerate(pending_wps, start=len(nodes) + 1):
        raw_node_id = "pending-wp:" + wp
        raw_group_id = "group:" + wp
        valid_node_ids.add(raw_node_id)
        if is_viewer:
            nodes.append({
                "node_id": _trace_opaque_key("node", raw_node_id, salt),
                "span_ids": [],
                "label": f"Node {idx}",
                "status": "not_started",
                "group_id": _trace_opaque_key("group", raw_group_id, salt),
                "group_kind": "restricted",
                "group_label": f"Group {idx}",
            })
        else:
            nodes.append({
                "node_id": raw_node_id,
                "span_ids": [],
                "label": wp,
                "status": "not_started",
                "group_id": raw_group_id,
                "group_kind": "wp",
                "group_label": "WP " + wp,
            })


def _trace_append_detail_span(
    sp: Mapping,
    idx: int,
    *,
    is_viewer: bool,
    salt: str,
    nodes: list[dict],
    spans_out: list[dict],
    track_map: dict[str, dict],
    valid_node_ids: set[str],
) -> int:
    """Project one raw span into detail nodes/spans/tracks; return 1 on node conflict."""
    span_id = _text(sp.get("span_id")) or f"span-{idx + 1}"
    node_id = _text(sp.get("node_id")) or span_id
    if node_id in valid_node_ids:
        return 1
    valid_node_ids.add(node_id)
    raw_wp = _text(sp.get("wp_id"))
    group_id, group_kind, group_label = _trace_detail_group_fields(
        sp, raw_wp, is_viewer)
    track_id = _text(sp.get("track_id")) or "default"
    label = _text(sp.get("label")) or span_id
    status = _text(sp.get("status")) or "unknown"
    ts_ms = _optional_valid_ms(sp.get("ts_ms"))
    dur_ms = _duration_value(sp.get("duration_ms"))
    if is_viewer:
        m_span_id = _trace_opaque_key("span", span_id, salt)
        m_node_id = _trace_opaque_key("node", node_id, salt)
        m_track_id = _trace_opaque_key("track", track_id, salt)
        m_group_id = _trace_opaque_key("group", group_id, salt)
        n_idx = len(nodes) + 1
        viewer_span = {
            "span_id": m_span_id,
            "node_id": m_node_id,
            "track_id": m_track_id,
            "label": f"Item {n_idx}",
            "status": status,
            "ts_ms": ts_ms,
            "duration_ms": dur_ms,
        }
        if sp.get("advisory_only") is True:
            viewer_span["advisory_only"] = True
            viewer_span["voting_weight"] = 0
        spans_out.append(viewer_span)
        nodes.append(
            {
                "node_id": m_node_id,
                "span_ids": [m_span_id],
                "label": f"Node {n_idx}",
                "status": status,
                "group_id": m_group_id,
                "group_kind": "restricted",
                "group_label": f"Group {n_idx}",
            }
        )
        track_map.setdefault(m_track_id, {"track_id": m_track_id, "label": f"Track {len(track_map) + 1}"})
        return 0
    sp_copy = dict(sp)
    sp_copy.update(
        {
            "span_id": span_id,
            "node_id": node_id,
            "track_id": track_id,
            "label": label,
            "status": status,
            "ts_ms": ts_ms,
        }
    )
    spans_out.append(sp_copy)
    node_label = _text(sp.get("display_title")) or label
    node_item: dict = {
        "node_id": node_id,
        "span_ids": [span_id],
        "label": node_label,
        "status": status,
        "group_id": group_id,
        "group_kind": group_kind,
        "group_label": group_label,
    }
    meta_keys = ("wp_id", "display_title", "role_label", "audit_verdict",
                 "stage_id", "stage_label")
    for meta_key in meta_keys:
        meta_val = _text(sp.get(meta_key))
        if meta_val is not None:
            node_item[meta_key] = meta_val
    if sp.get("advisory_only") is True:
        node_item["advisory_only"] = True
        node_item["voting_weight"] = 0
    nodes.append(node_item)
    track_map.setdefault(track_id, _track(track_id, track_id, "trace_detail"))
    return 0


def _trace_build_detail(task: Mapping, project_id: str, epoch: str, is_viewer: bool, salt: str) -> dict:
    raw_edges = [e for e in (task.get("edges") or []) if isinstance(e, Mapping)]
    raw_spans = [s for s in (task.get("spans") or []) if isinstance(s, Mapping)]
    if len(raw_spans) > 10000 or len(raw_edges) > 50000:
        raise _trace_task_error(413, "trace_scope_too_large")
    nodes: list[dict] = []
    spans_out: list[dict] = []
    track_map: dict[str, dict] = {}
    valid_node_ids: set[str] = set()
    conflicts = 0
    for idx, sp in enumerate(raw_spans):
        conflicts += _trace_append_detail_span(
            sp,
            idx,
            is_viewer=is_viewer,
            salt=salt,
            nodes=nodes,
            spans_out=spans_out,
            track_map=track_map,
            valid_node_ids=valid_node_ids,
        )
    _trace_merge_pending_wp_nodes(task, nodes, valid_node_ids, is_viewer, salt)
    return _trace_finish_detail(
        task,
        project_id,
        epoch,
        is_viewer,
        salt,
        raw_edges,
        raw_spans,
        valid_node_ids,
        conflicts,
        nodes,
        spans_out,
        track_map,
    )


def _trace_finish_detail(
    task: Mapping,
    project_id: str,
    epoch: str,
    is_viewer: bool,
    salt: str,
    raw_edges: list[Mapping],
    raw_spans: list[Mapping],
    valid_node_ids: set[str],
    conflicts: int,
    nodes: list[dict],
    spans_out: list[dict],
    track_map: dict[str, dict],
) -> dict:
    accepted_edges, estats = _trace_filter_acyclic_edges(raw_edges, valid_node_ids)
    if is_viewer:
        task_dto = _trace_viewer_item(task, project_id, salt)
        dag_edges = [
            {
                "flow_id": _trace_opaque_key("flow", e["flow_id"], salt),
                "from_endpoint_id": _trace_opaque_key("node", e["from_endpoint_id"], salt),
                "to_endpoint_id": _trace_opaque_key("node", e["to_endpoint_id"], salt),
                "relation_type": e["relation_type"],
                "state": e["state"],
                "evidence_version": "[redacted]",
            }
            for e in accepted_edges
        ]
        flows = [dict(e) for e in dag_edges]
        by_source: dict = {}
        unlinked = 0
    else:
        task_dto = {
            k: task.get(k)
            for k in (
                "task_key",
                "run_version",
                "title",
                "status",
                "started_at_ms",
                "finished_at_ms",
                "terminal_source",
                "observed_started_at_ms",
                "observed_finished_at_ms",
                "observed_duration_ms",
                "time_source",
            )
        }
        task_dto["usage_summary"] = summarize_task_usage_and_cost(spans_out)
        task_dto["duration_ms"] = _trace_task_duration_ms(
            task.get("started_at_ms"), task.get("finished_at_ms"),
            task.get("observed_duration_ms"))
        task_dto["span_count"] = len(spans_out)
        s5_evidence = _trace_public_s5_evidence(task.get("s5_evidence"))
        if s5_evidence is not None:
            task_dto["s5_evidence"] = s5_evidence
        dag_edges = accepted_edges
        flows = [dict(e) for e in accepted_edges]
        by_source = copy.deepcopy(task.get("by_source") if isinstance(task.get("by_source"), Mapping) else {})
        unlinked = sum(1 for s in raw_spans if bool(s.get("unlinked", False)))
    dag = {"nodes": nodes, "edges": dag_edges, "tentative_links": []}
    tracks = [track_map[k] for k in sorted(track_map)]
    task_diag = {
        "nodes_total": len(valid_node_ids),
        "edges_total": estats["edges_total"],
        "nodes_returned": len(nodes),
        "edges_returned": len(dag_edges),
        "truncated": False,
        "missing_endpoints": estats["missing_endpoints"],
        "duplicate_edges": estats["duplicate_edges"],
        "cycle_edges": estats["cycle_edges"],
        "conflicts": conflicts,
    }
    page_diag = {"span_count": len(spans_out), "unlinked": unlinked}
    if is_viewer:
        task_diag = {
            "nodes_total": len(nodes),
            "edges_total": len(dag_edges),
            "nodes_returned": len(nodes),
            "edges_returned": len(dag_edges),
            "truncated": False,
        }
        page_diag = {"span_count": len(spans_out)}
    diag = {"by_source": by_source, "task": task_diag, "page": page_diag}
    rev = _trace_projection_revision(epoch, task_dto, tracks, spans_out, dag, task_diag, page_diag, by_source)
    return {
        "schema": TRACE_TIMELINE_SCHEMA,
        "project_id": project_id,
        "visibility_epoch": epoch,
        "task": task_dto,
        "projection_revision": rev,
        "dag": dag,
        "tracks": tracks,
        "spans": spans_out,
        "flows": flows,
        "markers": [],
        "diagnostics": diag,
    }


def _trace_parse_bound_ms(value: object) -> int:
    if isinstance(value, bool) or value is None:
        raise _trace_task_error(400, "invalid_trace_query")
    if isinstance(value, (int, float)):
        num = float(value)
        if not math.isfinite(num) or num < 0:
            raise _trace_task_error(400, "invalid_trace_query")
        return int(round(num))
    parsed = _trace_parse_ts_ms(value)
    if parsed is None:
        raise _trace_task_error(400, "invalid_trace_query")
    return parsed


def _trace_project_public_dto(task: Mapping, project_id: str, is_viewer: bool, salt: str) -> dict:
    if is_viewer:
        return _trace_viewer_item(task, project_id, salt)
    dto = {
        k: task.get(k)
        for k in (
            "task_key",
            "run_version",
            "title",
            "status",
            "started_at_ms",
            "finished_at_ms",
            "terminal_source",
            "observed_started_at_ms",
            "observed_finished_at_ms",
            "observed_duration_ms",
            "time_source",
        )
    }
    dto["duration_ms"] = (
        task.get("duration_ms") if task.get("duration_ms") is not None
        else task.get("observed_duration_ms")
    )
    span_count = task.get("span_count")
    if not (isinstance(span_count, int) and not isinstance(span_count, bool) and span_count >= 0):
        spans = task.get("spans")
        span_count = len(spans) if isinstance(spans, list) else 0
    dto["span_count"] = span_count
    s5_evidence = _trace_public_s5_evidence(task.get("s5_evidence"))
    if s5_evidence is not None:
        dto["s5_evidence"] = s5_evidence
    return dto


def _trace_encode_list_cursor(payload: Mapping) -> str:
    import base64

    raw = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _trace_decode_list_cursor(cursor: object) -> dict:
    import base64

    text = _text(cursor)
    if not text or any(ch in text for ch in ("+", "/", "=")):
        raise _trace_task_error(400, "invalid_trace_cursor")
    padded = text + ("=" * ((4 - len(text) % 4) % 4))
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise _trace_task_error(400, "invalid_trace_cursor") from exc
    if not isinstance(data, Mapping) or data.get("scope") != "tasks":
        raise _trace_task_error(400, "invalid_trace_cursor")
    return dict(data)


def _trace_list_revision(epoch: str, items: list[dict]) -> str:
    payload = {"epoch": epoch, "items": items}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return f"list-{hashlib.sha256(raw).hexdigest()[:16]}"


def _trace_collect_snapshot(
    root: Path,
    project_id: str,
    *,
    selected_runs: set[tuple[str, str]] | None = None,
    is_viewer: bool = False,
    salt: str = "",
    global_config_path=None,
) -> list[dict]:
    turn_tasks = _trace_collect_turn_store_tasks(
        root, project_id, global_config_path=global_config_path)
    manifest_tasks = _trace_collect_manifest_tasks(
        root,
        project_id,
        selected_runs=selected_runs,
        is_viewer=is_viewer,
        salt=salt,
        global_config_path=global_config_path,
    )
    return _trace_attach_turn_tasks_to_manifests(turn_tasks, manifest_tasks)


def _trace_read_consistent_tasks(
    root: Path,
    project_id: str,
    epoch: str,
    is_viewer: bool,
    salt: str,
    selected_runs: set[tuple[str, str]] | None = None,
    *,
    global_config_path=None,
) -> tuple[list[tuple[dict, dict]], str]:
    if selected_runs:
        snapshot = _trace_collect_snapshot(
            root,
            project_id,
            selected_runs=selected_runs,
            is_viewer=is_viewer,
            salt=salt,
            global_config_path=global_config_path,
        )
        projected = [(_trace_project_public_dto(t, project_id, is_viewer, salt), t) for t in snapshot]
        rev = _trace_list_revision(epoch, [dto for dto, _ in projected])
        return projected, rev
    prev_rev: str | None = None
    for _ in range(3):
        snapshot = _trace_collect_snapshot(
            root,
            project_id,
            selected_runs=selected_runs,
            is_viewer=is_viewer,
            salt=salt,
            global_config_path=global_config_path,
        )
        projected = [(_trace_project_public_dto(t, project_id, is_viewer, salt), t) for t in snapshot]
        rev = _trace_list_revision(epoch, [dto for dto, _ in projected])
        if prev_rev is not None and rev == prev_rev:
            return projected, rev
        prev_rev = rev
    raise _trace_task_error(503, "trace_source_unavailable")


def _trace_task_list_sort_key(dto: Mapping, descending: bool) -> tuple:
    finished = dto.get("finished_at_ms")
    if finished is not None:
        value = -(finished or 0) if descending else (finished or 0)
        return (
            0,
            value,
            str(dto.get("task_key") or ""),
            str(dto.get("run_version") or ""),
        )
    observed = dto.get("observed_finished_at_ms") or 0
    value = -observed if descending else observed
    return (
        1,
        value,
        str(dto.get("task_key") or ""),
        str(dto.get("run_version") or ""),
    )


def _trace_filter_and_sort_dtos(entries: list[tuple[dict, dict]], params: Mapping) -> list[tuple[dict, dict]]:
    status_filter = _text(params.get("status")) or "all"
    if status_filter != "all":
        if status_filter not in _TASK_QUERY_STATUSES:
            raise _trace_task_error(400, "invalid_trace_query")
        entries = [(dto, raw) for dto, raw in entries if dto.get("status") == status_filter]
    from_ms = _trace_parse_bound_ms(params.get("from_ms")) if params.get("from_ms") is not None else None
    to_ms = _trace_parse_bound_ms(params.get("to_ms")) if params.get("to_ms") is not None else None
    if from_ms is not None or to_ms is not None:
        entries = [
            (dto, raw)
            for dto, raw in entries
            if dto.get("finished_at_ms") is not None
            and (from_ms is None or dto["finished_at_ms"] >= from_ms)
            and (to_ms is None or dto["finished_at_ms"] < to_ms)
        ]
    q = (_text(params.get("q")) or "").casefold()
    if q:
        entries = [
            (dto, raw)
            for dto, raw in entries
            if q in str(dto.get("title") or "").casefold() or q in str(dto.get("task_key") or "").casefold()
        ]
    order = (_text(params.get("order")) or "desc").lower()
    if order not in {"asc", "desc"}:
        raise _trace_task_error(400, "invalid_trace_query")
    entries.sort(
        key=lambda pair: _trace_task_list_sort_key(pair[0], order == "desc")
    )
    return entries


def _trace_query_tasks_mode(
    project_id: str, epoch: str, rev: str, entries: list[tuple[dict, dict]], params: Mapping
) -> dict:
    check_key = params.get("check_task_key")
    check_run = params.get("check_run_version")
    if (check_key is None) != (check_run is None):
        raise _trace_task_error(400, "invalid_trace_task_selector")
    if check_key is not None and params.get("cursor") is not None:
        raise _trace_task_error(400, "invalid_trace_task_selector")
    if check_key is not None:
        matches = [
            dto
            for dto, _ in entries
            if dto.get("task_key") == check_key and dto.get("run_version") == check_run
        ]
        if len(matches) != 1:
            raise _trace_task_error(404, "trace_task_not_found")
    filtered = _trace_filter_and_sort_dtos(entries, params)
    raw_limit = params.get("limit")
    limit = 20 if raw_limit is None else int(raw_limit)
    if isinstance(raw_limit, bool) or limit < 1 or limit > 100:
        raise _trace_task_error(400, "invalid_trace_query")
    status_norm = _text(params.get("status")) or "all"
    from_ms = _trace_parse_bound_ms(params.get("from_ms")) if params.get("from_ms") is not None else None
    to_ms = _trace_parse_bound_ms(params.get("to_ms")) if params.get("to_ms") is not None else None
    q_digest = hashlib.sha256((_text(params.get("q")) or "").encode("utf-8")).hexdigest()[:16]
    order = (_text(params.get("order")) or "desc").lower()
    filter_sig = hashlib.sha256(
        json.dumps(
            {
                "status": status_norm,
                "from_ms": from_ms,
                "to_ms": to_ms,
                "q": q_digest,
            },
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()[:16]
    offset = 0
    if params.get("cursor") is not None:
        cur = _trace_decode_list_cursor(params["cursor"])
        if (
            cur.get("project_id") != project_id
            or cur.get("epoch") != epoch
            or cur.get("purpose") != "tasks_list"
            or cur.get("order") != order
            or cur.get("filters") != filter_sig
            or cur.get("limit") != limit
        ):
            raise _trace_task_error(400, "invalid_trace_cursor")
        if cur.get("revision") != rev:
            raise _trace_task_error(409, "trace_projection_drift")
        raw_offset = cur.get("offset")
        if (
            isinstance(raw_offset, bool)
            or not isinstance(raw_offset, int)
            or raw_offset < 0
            or (raw_offset != 0 and raw_offset >= len(filtered))
        ):
            raise _trace_task_error(400, "invalid_trace_cursor")
        offset = raw_offset
    dtos = [dto for dto, _ in filtered]
    page = dtos[offset : offset + limit]
    has_more = offset + limit < len(dtos)
    next_cur = (
        _trace_encode_list_cursor(
            {
                "scope": "tasks",
                "purpose": "tasks_list",
                "project_id": project_id,
                "epoch": epoch,
                "order": order,
                "filters": filter_sig,
                "limit": limit,
                "revision": rev,
                "offset": offset + limit,
            }
        )
        if has_more
        else None
    )
    return {
        "schema": "synodx-trace-tasks/1",
        "project_id": project_id,
        "visibility_epoch": epoch,
        "projection_revision": rev,
        "items": page,
        "pagination": {
            "limit": limit,
            "offset": offset,
            "total": len(dtos),
            "next_cursor": next_cur,
            "has_more": has_more,
            "drifted": False,
            "drift_reason": None,
        },
    }


def query_trace_tasks(
    project_root, *, project_id: str, actor: object, mode: str = "tasks",
    global_config_path=None, **params,
) -> dict:
    from .trace_timeline_contract import (
        export_chrome_trace_from_task_graph,
        paginate_trace_task_graph,
    )

    root = Path(project_root)
    role = _trace_actor_role(actor)
    is_viewer = role == "viewer"
    epoch = _trace_visibility_epoch(project_id, actor)
    salt = f"{project_id}:{epoch}"
    sources = params.get("sources")
    if is_viewer and sources is not None:
        raise _trace_task_error(400, "invalid_trace_query")
    if mode == "tasks":
        entries, rev = _trace_read_consistent_tasks(
            root, project_id, epoch, is_viewer, salt,
            global_config_path=global_config_path)
        return _trace_query_tasks_mode(project_id, epoch, rev, entries, params)
    task_key = _text(params.get("task_key"))
    run_version = _text(params.get("run_version"))
    if not task_key or not run_version:
        raise _trace_task_error(400, "invalid_trace_task_selector")
    selected = {(task_key, run_version)}
    detail: dict | None = None
    prev_rev: str | None = None
    for attempt in range(3):
        entries, _ = _trace_read_consistent_tasks(
            root,
            project_id,
            epoch,
            is_viewer,
            salt,
            selected_runs=selected,
            global_config_path=global_config_path,
        )
        matched_raw = [
            raw
            for dto, raw in entries
            if dto.get("task_key") == task_key and dto.get("run_version") == run_version
        ]
        if len(matched_raw) != 1:
            raise _trace_task_error(404, "trace_task_not_found")
        candidate = _trace_build_detail(matched_raw[0], project_id, epoch, is_viewer, salt)
        cand_rev = candidate.get("projection_revision")
        if attempt > 0 and cand_rev == prev_rev:
            detail = candidate
            break
        prev_rev = cand_rev
        detail = candidate
    else:
        raise _trace_task_error(503, "trace_source_unavailable")
    order = _text(params.get("order")) or "asc"
    if mode == "export":
        return export_chrome_trace_from_task_graph(
            detail, projection_revision=params.get("projection_revision"),
            order=order, actor_role=role, source_filter=sources,
        )
    if mode == "timeline":
        return paginate_trace_task_graph(
            detail, limit=params.get("limit", 50), cursor=params.get("cursor"),
            order=order, actor_role=role, source_filter=sources,
        )
    raise _trace_task_error(400, "invalid_trace_query")


def _manifest_commit_dispatch_id(req_dir: Path, project_root: Path,
                                 commit: Mapping, budget: dict) -> str | None:
    receipt = _resolve_dual_base_relpath(
        req_dir, project_root, commit.get("receipt_path"), budget=budget)
    if receipt is None:
        return None
    data = _read_catalog_json(receipt, project_root, budget)
    if data is None:
        return None
    dispatch_id = _text(data.get("dispatch_id"))
    if dispatch_id:
        return dispatch_id
    execution = data.get("execution")
    if isinstance(execution, Mapping):
        return _text(execution.get("dispatch_id"))
    return None


def _index_request_manifest_dispatches(req_dir: Path, project_root: Path,
                                       manifest: Mapping, budget: dict,
                                       target_dispatch_ids) -> dict:
    """Read real dispatch-governance-manifest/1 commits; bad entries abstain."""
    titles: dict = {}
    commits = manifest.get("commits")
    if not isinstance(commits, list):
        return titles
    targets = set(target_dispatch_ids or ())
    entries: list[tuple[str, object]] = []
    for commit in commits:
        if not isinstance(commit, Mapping):
            continue
        if budget["exhausted"]:
            break
        dispatch_id = _manifest_commit_dispatch_id(
            req_dir, project_root, commit, budget)
        if not dispatch_id:
            continue
        entries.append((dispatch_id, commit.get("task_file")))
    entries.sort(key=lambda item: (0 if item[0] in targets else 1, item[0]))
    for dispatch_id, task_rel in entries:
        if dispatch_id in titles:
            continue
        if budget["exhausted"]:
            break
        task_path = _resolve_dual_base_relpath(
            req_dir, project_root, task_rel, budget=budget)
        if task_path is None:
            continue
        got = _safe_read_catalog_bytes(
            task_path, project_root, budget,
            max_bytes=budget["max_task_head_bytes"])
        if got is None:
            continue
        title = _extract_markdown_heading_from_head(
            got[0], truncated=got[1], max_len=120)
        if title:
            titles[dispatch_id] = title
    return titles


def _semantic_budget() -> dict:
    return {
        "max_dirs": _SEMANTIC_BUDGET_TUPLE[0],
        "max_files_per_dir": _SEMANTIC_BUDGET_TUPLE[1],
        "max_plan_bytes": _SEMANTIC_BUDGET_TUPLE[2],
        "max_task_head_bytes": _SEMANTIC_BUDGET_TUPLE[3],
        "max_total_bytes": _SEMANTIC_BUDGET_TUPLE[4],
        "bytes_read": 0,
        "files_per_dir": {},
        "truncated": False,
        "exhausted": False,
        "fingerprint": [],
    }


def _semantic_cache_fingerprint(budget: dict, targets: dict) -> tuple:
    return (
        tuple(budget["fingerprint"]),
        bool(budget["truncated"]),
        bool(budget["exhausted"]),
        tuple(targets["dispatch_ids"]),
        tuple(targets["plan_ids"]),
        tuple(targets["slice_ids"]),
    )


def _semantic_fingerprint_current(entries: tuple) -> tuple:
    """Re-stat recorded files/dirs so any external change invalidates cache."""
    current = []
    for realpath, mtime_ns, size in entries:
        try:
            st = os.stat(realpath)
            current.append((realpath, st.st_mtime_ns, st.st_size))
        except OSError:
            current.append((realpath, None, None))
    return tuple(current)


def _semantic_cache_put(key: tuple, value: tuple) -> None:
    if key in _SEMANTIC_CATALOG_CACHE:
        _SEMANTIC_CATALOG_CACHE_ORDER.remove(key)
    elif len(_SEMANTIC_CATALOG_CACHE_ORDER) >= _SEMANTIC_CATALOG_MAX_ENTRIES:
        _SEMANTIC_CATALOG_CACHE.pop(
            _SEMANTIC_CATALOG_CACHE_ORDER.pop(0), None)
    _SEMANTIC_CATALOG_CACHE[key] = value
    _SEMANTIC_CATALOG_CACHE_ORDER.append(key)


def _semantic_child_request_dirs(requests: Path) -> dict:
    children: dict = {}
    try:
        items = list(requests.iterdir())
    except OSError:
        return children
    for candidate in items:
        try:
            reject_reparse_chain(candidate)
            if not candidate.is_dir():
                continue
            mtime_ns = candidate.stat().st_mtime_ns
        except (OSError, ValueError, RuntimeError):
            continue
        children[candidate.name] = (candidate, mtime_ns)
    return children


_GENERIC_SLICE_PREFIXES = frozenset({"ac", "prod", "slice"})


def _strip_generic_slice_prefix(parts: list) -> list:
    """Drop leading generic scope tokens when enough core tokens remain."""
    stripped = list(parts)
    while stripped and stripped[0] in _GENERIC_SLICE_PREFIXES:
        stripped.pop(0)
    return stripped if len(stripped) >= 2 else list(parts)


def _slice_id_dir_match_score(slice_id: object, dir_name: str) -> int:
    """Count leading dash-delimited core tokens shared by slice_id and dir."""
    sid_parts = [
        part for part in re.split(r"[-_\s]+", str(slice_id).strip().lower())
        if part
    ]
    name_parts = [
        part for part in re.split(r"[-_]+", str(dir_name).lower()) if part
    ]
    sid_parts = _strip_generic_slice_prefix(sid_parts)
    name_parts = _strip_generic_slice_prefix(name_parts)
    if len(sid_parts) < 2 or not name_parts:
        return 0
    best = 0
    for start in range(len(sid_parts)):
        for end in range(len(sid_parts), start + 1, -1):
            core = sid_parts[start:end]
            if len(core) < 2 or len(core) > len(name_parts):
                continue
            if name_parts[:len(core)] == core:
                best = max(best, len(core))
                break
    return best


def _semantic_request_dirs(root: Path, targets: dict, budget: dict) -> list:
    requests = root / "coordination" / "requests"
    try:
        reject_reparse_chain(requests)
        if not requests.is_dir():
            return []
    except (OSError, ValueError, RuntimeError):
        return []
    _record_fingerprint(requests, root, budget)
    children = _semantic_child_request_dirs(requests)
    preferred: list[str] = []
    for plan_id in targets["plan_ids"]:
        base = re.sub(r"-v\d+(?:\.\d+)*$", "", plan_id)
        if base:
            preferred.append(base)
    preferred.extend(targets["slice_ids"])
    # A slice_id often carries a project prefix (AC-PROD-) while the request
    # directory keeps only the hyphenated core plus a date suffix. Match the
    # longest dash-delimited core prefix so slice_id + dispatch_id alone still
    # puts the right directory first even when no plan_id is available.
    slice_matches: list[tuple[int, str]] = []
    for name in children:
        score = max(
            (_slice_id_dir_match_score(sid, name)
             for sid in targets["slice_ids"]),
            default=0)
        if score >= 2:
            slice_matches.append((score, name))
    slice_matches.sort(key=lambda item: (-item[0], item[1]))
    preferred.extend(name for _score, name in slice_matches)
    ordered: list[tuple[str, Path, int]] = []
    seen: set[str] = set()
    for name in dict.fromkeys(preferred):
        if name in seen or name not in children:
            continue
        if len(ordered) >= budget["max_dirs"]:
            budget["truncated"] = True
            break
        seen.add(name)
        path, mtime_ns = children[name]
        ordered.append((name, path, mtime_ns))
    remaining = [
        (name, path, mtime_ns)
        for name, (path, mtime_ns) in children.items() if name not in seen
    ]
    remaining.sort(key=lambda item: (-item[2], item[0]))
    for name, path, mtime_ns in remaining:
        if len(ordered) >= budget["max_dirs"]:
            budget["truncated"] = True
            break
        seen.add(name)
        ordered.append((name, path, mtime_ns))
    paths = [path for _name, path, _mtime in ordered]
    for candidate in paths:
        _record_fingerprint(candidate, root, budget)
    return paths


def _link_plan_id_to_sha(catalog: dict, plan_id: str, sha: str) -> None:
    catalog["plan_id_shas"].setdefault(plan_id, set()).add(sha)
    info = catalog["plan_sha_index"].get(sha)
    if isinstance(info, dict):
        info.setdefault("plan_ids", set()).add(plan_id)


def _semantic_index_plan_file(path: Path, project_root: Path, budget: dict,
                              catalog: dict, dir_slice_ids) -> None:
    got = _safe_read_catalog_bytes(
        path, project_root, budget, max_bytes=budget["max_plan_bytes"])
    if got is None:
        return
    raw, truncated = got
    if truncated:
        budget["truncated"] = True
        return
    info = _parse_plan_markdown_titles(raw)
    sha = info["sha256"]
    try:
        real = str(path.resolve())
    except (OSError, ValueError, RuntimeError):
        real = str(path)
    entry = catalog["plan_sha_index"].get(sha)
    if not isinstance(entry, dict):
        entry = {
            "sha256": sha,
            "slice_title": info["slice_title"],
            "slice_ids": set(info.get("slice_ids") or ()),
            "wp_titles": dict(info["wp_titles"]),
            "plan_ids": set(),
            "files": set(),
        }
        catalog["plan_sha_index"][sha] = entry
    entry.setdefault("files", set()).add(real)
    for pid, shas in catalog["plan_id_shas"].items():
        if sha in shas:
            entry.setdefault("plan_ids", set()).add(pid)
    all_slices = {
        key for key in (
            set(dir_slice_ids) | set(info.get("slice_ids") or ()))
        if key
    }
    slice_title = info["slice_title"]
    if slice_title:
        for key in all_slices:
            catalog["slice_title_index"].setdefault(key, set()).add(slice_title)
    for wp_id, title in info["wp_titles"].items():
        catalog["wp_title_index"].setdefault(wp_id, set()).add(title)
        for key in all_slices:
            catalog["pair_wp_title_index"].setdefault(
                (key, wp_id), set()).add(title)


def _semantic_anchor_pids(catalog: dict, dir_name: str, dir_plan_ids: set,
                          explicit_pid: str | None, sha: str | None,
                          fallback_pid: str | None) -> set:
    pids: set = set()
    if explicit_pid:
        pids.add(explicit_pid)
    if sha:
        for pid, shas in catalog["plan_id_shas"].items():
            if sha in shas:
                pids.add(pid)
    if not pids:
        if fallback_pid:
            pids.add(fallback_pid)
        elif len(dir_plan_ids) == 1:
            pids |= dir_plan_ids
        else:
            pids.add(dir_name)
    return pids


def _semantic_read_core_metadata(req_dir: Path, project_root: Path,
                                 budget: dict, catalog: dict):
    ledger = _read_catalog_json(
        req_dir / "plan-review-ledger.json", project_root, budget)
    dir_plan_ids: set = set()
    if isinstance(ledger, Mapping) and isinstance(ledger.get("plans"), Mapping):
        for plan_key, item in ledger["plans"].items():
            if not isinstance(item, Mapping):
                continue
            pid = _text(item.get("plan_id")) or _text(plan_key)
            if not pid:
                continue
            dir_plan_ids.add(pid)
            anchor = item.get("anchor")
            sha = anchor.get("plan_sha256") if isinstance(anchor, Mapping) else None
            if isinstance(sha, str) and sha.strip():
                _link_plan_id_to_sha(catalog, pid, sha.strip())
    receipt = _read_catalog_json(
        req_dir / "plan-approval-receipt.json", project_root, budget)
    receipt_pid = receipt_sha = None
    if (isinstance(receipt, Mapping)
            and receipt.get("status") == "approved"):
        receipt_pid = _text(receipt.get("plan_id"))
        receipt_sha = _text(receipt.get("plan_sha256"))
    manifest = _read_catalog_json(
        req_dir / "dispatch-manifest.json", project_root, budget)
    manifest = manifest if isinstance(manifest, Mapping) else None
    manifest_pid = manifest_sha = None
    if manifest is not None:
        manifest_pid = _text(manifest.get("plan_id"))
        manifest_sha = _text(manifest.get("plan_sha256"))
    pids_receipt = _semantic_anchor_pids(
        catalog, req_dir.name, dir_plan_ids, receipt_pid, receipt_sha,
        manifest_pid)
    pids_manifest = _semantic_anchor_pids(
        catalog, req_dir.name, dir_plan_ids, manifest_pid, manifest_sha,
        receipt_pid)
    if receipt_sha and manifest_sha and receipt_sha != manifest_sha:
        pids_both = pids_receipt | pids_manifest
        pids_receipt = pids_manifest = pids_both
    for pid in pids_receipt:
        if receipt_sha:
            catalog["approved_shas"].setdefault(pid, set()).add(receipt_sha)
    for pid in pids_manifest:
        if manifest_sha:
            catalog["approved_shas"].setdefault(pid, set()).add(manifest_sha)
    dir_anchors = catalog.setdefault("dir_anchor_shas", {})
    for sha in (receipt_sha, manifest_sha):
        if sha:
            dir_anchors.setdefault(req_dir.name, set()).add(sha)
    if manifest_sha:
        catalog["manifest_anchors"].append((req_dir.name, manifest_sha))
    return manifest


def _semantic_result_slice_ids(req_dir: Path, project_root: Path,
                               budget: dict) -> set:
    path = req_dir / "result.md"
    got = _safe_read_catalog_bytes(
        path, project_root, budget, max_bytes=budget["max_task_head_bytes"])
    if got is None:
        return set()
    raw, truncated = got
    try:
        text = _decode_utf8_head_strict(raw, truncated=truncated)
    except UnicodeDecodeError:
        return set()
    return _extract_slice_ids_from_text(text)


def _semantic_plan_candidates(req_dir: Path, project_root: Path,
                              manifest: object, targets: dict,
                              budget: dict) -> list:
    preferred_names: set = set()
    for plan_id in targets.get("plan_ids") or ():
        text = str(plan_id)
        base = re.sub(r"-v\d+(?:\.\d+)*$", "", text)
        match = re.search(r"-v\d+(?:\.\d+)*$", text)
        if base == req_dir.name and match:
            preferred_names.add(f"plan-frozen-{match.group(0).lstrip('-')}.md")
    candidates: list[Path] = []
    if isinstance(manifest, Mapping):
        plan_rel = _text(manifest.get("plan_file_path"))
        if plan_rel:
            plan_path = _resolve_dual_base_relpath(
                req_dir, project_root, plan_rel, budget=budget)
            if plan_path is not None:
                candidates.append(plan_path)
    try:
        frozen = sorted(
            req_dir.glob("plan-frozen-*.md"),
            key=lambda path: (
                0 if path.name in preferred_names else 1, path.name))
    except OSError:
        frozen = []
    candidates.extend(frozen)
    return candidates


def _semantic_scan_request_dir(req_dir: Path, project_root: Path,
                               budget: dict, catalog: dict,
                               targets: dict) -> None:
    manifest = _semantic_read_core_metadata(
        req_dir, project_root, budget, catalog)
    dir_slice_ids: set = set()
    if isinstance(manifest, Mapping):
        slice_id = _text(manifest.get("slice_id"))
        if slice_id:
            dir_slice_ids.add(slice_id)
    if not dir_slice_ids:
        dir_slice_ids |= _semantic_result_slice_ids(
            req_dir, project_root, budget)
    candidates = _semantic_plan_candidates(
        req_dir, project_root, manifest, targets, budget)
    seen: set[str] = set()
    for path in candidates:
        if budget["exhausted"]:
            break
        try:
            reject_reparse_chain(path)
            real = str(path.resolve())
        except (OSError, ValueError, RuntimeError):
            continue
        if real in seen:
            continue
        seen.add(real)
        _semantic_index_plan_file(
            path, project_root, budget, catalog, dir_slice_ids)
    _record_fingerprint(req_dir / "result.md", project_root, budget)
    if isinstance(manifest, Mapping) and not budget["exhausted"]:
        titles = _index_request_manifest_dispatches(
            req_dir, project_root, manifest, budget,
            targets.get("dispatch_ids") or ())
        for dispatch_id, title in titles.items():
            catalog["dispatch_titles"].setdefault(dispatch_id, title)
    _semantic_index_implement_jsonl(req_dir, project_root, budget, catalog, dir_slice_ids)


def _semantic_index_implement_jsonl(
    req_dir: Path,
    project_root: Path,
    budget: dict,
    catalog: dict,
    dir_slice_ids: set,
) -> None:
    """Index optional WP title/summary from Trellis implement.jsonl files."""
    if budget.get("exhausted"):
        return
    paths = [req_dir / "implement.jsonl"]
    for sid in sorted(dir_slice_ids):
        if sid:
            paths.append(project_root / ".trellis" / "tasks" / sid / "implement.jsonl")
    paths.append(project_root / ".trellis" / "tasks" / req_dir.name / "implement.jsonl")
    seen: set[str] = set()
    for path in paths:
        if budget.get("exhausted"):
            break
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        got = _safe_read_catalog_bytes(
            path, project_root, budget, max_bytes=budget["max_plan_bytes"],
        )
        if got is None or got[1]:
            continue
        for wp_id, entry in _parse_implement_jsonl_titles(got[0]).items():
            title = entry.get("title") or entry.get("summary")
            if not title:
                continue
            catalog["wp_title_index"].setdefault(wp_id, set()).add(title)
            for sid in dir_slice_ids:
                if sid:
                    catalog["pair_wp_title_index"].setdefault(
                        (sid, wp_id), set()).add(title)


def _semantic_role_label(role: object) -> str:
    upper = str(role or "").strip().upper()
    if _ADVISORY_ROLE_RE.match(upper):
        return "顾问席（0 票权）"
    if upper.startswith("EXEC"):
        return "开发实现"
    if _REVIEW_ROLE_RE.match(upper):
        return "代码评审"
    if _SUP_ROLE_RE.match(upper):
        return "独立监督"
    if upper.startswith("WATCHED"):
        return "受控本地执行"
    return "任务派发"


def _merge_missing(base: dict, extra: Mapping) -> dict:
    for key, value in extra.items():
        if value and not base.get(key):
            base[key] = value
    return base


def _semantic_title_from_info(info: Mapping, wp_id: str | None) -> str | None:
    wp_titles = info.get("wp_titles") or {}
    if wp_id is not None:
        return wp_titles.get(wp_id)
    values = set(wp_titles.values())
    return next(iter(values)) if len(values) == 1 else None


def _semantic_titles_from_sha(catalog: Mapping, plan_id: str, digest: str,
                              wp_id: str | None, *,
                              require_ledger_plan: bool = True) -> dict:
    info = (catalog.get("plan_sha_index") or {}).get(digest)
    if not isinstance(info, Mapping):
        return {}
    files = info.get("files")
    if isinstance(files, (set, list, tuple)) and len(files) != 1:
        return {}
    if plan_id and require_ledger_plan and "plan_ids" in info:
        if plan_id not in (info.get("plan_ids") or set()):
            return {}
    out = {}
    if info.get("slice_title"):
        out["slice_title"] = info["slice_title"]
    wp_title = _semantic_title_from_info(info, wp_id)
    if wp_title:
        out["wp_title"] = wp_title
    return out


def _semantic_conflicted_dirs(catalog: Mapping) -> set:
    """Request dirs holding >1 anchor digest are conflicts even if truncated."""
    return {
        dir_name
        for dir_name, shas in (catalog.get("dir_anchor_shas") or {}).items()
        if len(shas or ()) > 1
    }


def _semantic_slice_approved_shas(catalog: Mapping) -> dict:
    """Map a slice_id to its sole approved sha, abstaining on ambiguity."""
    plan_index = catalog.get("plan_sha_index") or {}
    conflicted = _semantic_conflicted_dirs(catalog)
    by_slice: dict = {}
    for dir_name, shas in (catalog.get("dir_anchor_shas") or {}).items():
        # A directory with two anchor digests is a conflict regardless of how
        # many frozen files survived the byte budget: never promote a lone
        # loaded sha to the unique approved version.
        if dir_name in conflicted:
            continue
        for sha in shas or ():
            info = plan_index.get(sha)
            if not isinstance(info, Mapping):
                continue
            files = info.get("files")
            if isinstance(files, (set, list, tuple)) and len(files) != 1:
                continue
            for slice_id in info.get("slice_ids") or ():
                if slice_id:
                    by_slice.setdefault(slice_id, set()).add(sha)
    return {
        slice_id: next(iter(shas))
        for slice_id, shas in by_slice.items() if len(shas) == 1
    }


def _semantic_titles_from_approved(catalog: Mapping, plan_id: str,
                                   wp_id: str | None, *,
                                   slice_id: str | None = None) -> dict:
    approved = catalog.get("approved_shas") or {}
    base = re.sub(r"-v\d+(?:\.\d+)*$", "", plan_id) if plan_id else ""
    keys = {key for key in (plan_id, base) if key}
    if plan_id and plan_id in approved:
        shas = set(approved.get(plan_id) or ())
    elif base and base in approved:
        shas = set(approved.get(base) or ())
    else:
        shas = set()
        for dir_name, sha in catalog.get("manifest_anchors") or ():
            if dir_name in keys:
                shas.add(sha)
    # An explicitly conflicting plan_id or request dir must never be rescued
    # by the slice fallback, even when truncation left a single loaded sha.
    # A versioned plan_id whose base differs from the conflicting dir name must
    # not release a lone sha that actually belongs to that conflicted dir.
    conflicted = _semantic_conflicted_dirs(catalog)
    dir_anchors = catalog.get("dir_anchor_shas") or {}
    conflicted_shas: set = set()
    for dir_name in conflicted:
        conflicted_shas |= set(dir_anchors.get(dir_name) or ())
    explicit_conflict = (
        any(key in conflicted or len(approved.get(key) or ()) > 1
            for key in keys)
        or any(sha in conflicted_shas for sha in shas)
    )
    if explicit_conflict:
        return {}
    if len(shas) != 1:
        slice_shas = catalog.get("slice_approved_shas") or {}
        if slice_id and slice_id in slice_shas:
            shas = {slice_shas[slice_id]}
    if len(shas) != 1:
        return {}
    return _semantic_titles_from_sha(
        catalog, plan_id, next(iter(shas)), wp_id,
        require_ledger_plan=False)


def _semantic_titles_from_slice(catalog: Mapping, slice_id: str | None,
                                wp_id: str | None) -> dict:
    out: dict = {}
    if not slice_id:
        return out
    slice_titles = set(
        (catalog.get("slice_title_index") or {}).get(slice_id) or ())
    if len(slice_titles) > 1:
        return {}
    wp_titles: set = set()
    if wp_id:
        pair_index = catalog.get("pair_wp_title_index") or {}
        wp_titles = set(pair_index.get((slice_id, wp_id)) or ())
        if len(wp_titles) > 1:
            return {}
    if len(slice_titles) == 1:
        out["slice_title"] = next(iter(slice_titles))
    if len(wp_titles) == 1:
        out["wp_title"] = next(iter(wp_titles))
    return out


def _enrich_span_semantics(span: dict, record: Mapping,
                           catalog: object) -> dict:
    """Self-contained five-level semantic projection with one-way title cleaning."""
    if not isinstance(record, Mapping):
        return span
    if not isinstance(catalog, Mapping):
        catalog = {}
    role = _text(record.get("role"))
    if role:
        span["role_label"] = _semantic_role_label(role)
    elif (not span.get("role_label")
          and span.get("source_kind") in ("cli_dispatch", "watched_exec")):
        span["role_label"] = _semantic_role_label(None)
    verdict = _text(record.get("verdict")) or _text(record.get("audit_verdict"))
    if verdict and verdict.upper() != "UNKNOWN":
        span["audit_verdict"] = verdict
    has_explicit_summary = any(
        _text(candidate) is not None
        for candidate in (
            record.get("task_summary"),
            record.get("summary"),
            span.get("task_summary"),
        )
    )
    summary = (
        _clean_display_title_text(record.get("task_summary"))
        or _clean_display_title_text(record.get("summary"))
        or _clean_display_title_text(span.get("task_summary"))
    )
    if summary:
        span["task_summary"] = summary
    else:
        span.pop("task_summary", None)
    titles: dict = {}
    for key in ("task_title", "wp_title", "slice_title"):
        value = _sanitize_semantic_title(record.get(key))
        if value:
            titles[key] = value
    dispatch_id = None
    if span.get("source_kind") in ("cli_dispatch", "watched_exec"):
        dispatch_id = (
            _text(record.get("dispatch_id"))
            or _text(span.get("source_record_id")))
    if dispatch_id and not titles.get("task_title"):
        value = (catalog.get("dispatch_titles") or {}).get(dispatch_id)
        if value:
            titles["task_title"] = _sanitize_semantic_title(value) or value
    plan_id = _text(span.get("plan_id")) or _text(record.get("plan_id"))
    digest = (_text(span.get("plan_anchor_digest"))
              or _text(record.get("plan_anchor_digest")))
    wp_id = _text(span.get("wp_id")) or _text(record.get("wp_id"))
    slice_id = _text(span.get("slice_id")) or _text(record.get("slice_id"))
    exact = False
    if plan_id and digest:
        found = _semantic_titles_from_sha(catalog, plan_id, digest, wp_id)
        if found:
            exact = True
            titles = _merge_missing(titles, found)
    if not exact and (plan_id or slice_id):
        found = _semantic_titles_from_approved(
            catalog, plan_id, wp_id, slice_id=slice_id)
        if found:
            exact = True
            titles = _merge_missing(titles, found)
    if not exact and not catalog.get("catalog_truncated"):
        titles = _merge_missing(
            titles, _semantic_titles_from_slice(catalog, slice_id, wp_id))
    if wp_id == "__integration__" and not titles.get("wp_title"):
        titles["wp_title"] = _INTEGRATION_SEMANTIC_TITLE
    for key in ("task_title", "wp_title", "slice_title"):
        value = _clean_display_title_text(titles.get(key))
        if value:
            span[key] = value
        else:
            span.pop(key, None)
    if (not has_explicit_summary and not span.get("task_summary")
            and span.get("task_title")
            and span.get("wp_title")
            and span.get("task_title") != span.get("wp_title")):
        span["task_summary"] = span["task_title"]
    span["display_title"] = _format_concise_display_title(
        span, record,
        task_title=span.get("task_title"),
        wp_title=span.get("wp_title"),
        slice_title=span.get("slice_title"),
    )
    if isinstance(span.get("label"), str):
        span["label"] = _clean_display_title_text(span["label"])
    return span


def _load_semantic_work_package_catalog(project_root, *, target_dispatch_ids,
                                        target_plan_ids, target_slice_ids):
    """Target-driven read-only catalog with bounded, fingerprinted cache."""
    root = Path(project_root).resolve()
    targets = {
        "dispatch_ids": sorted(
            {str(x) for x in (target_dispatch_ids or ()) if x}),
        "plan_ids": sorted({str(x) for x in (target_plan_ids or ()) if x}),
        "slice_ids": sorted({str(x) for x in (target_slice_ids or ()) if x}),
    }
    target_key = (
        tuple(targets["dispatch_ids"]),
        tuple(targets["plan_ids"]),
        tuple(targets["slice_ids"]),
    )
    cache_key = (str(root), _SEMANTIC_BUDGET_TUPLE)
    cached = _SEMANTIC_CATALOG_CACHE.get(cache_key)
    if cached is not None and cached[0] == target_key:
        fingerprint = cached[1]
        if _semantic_fingerprint_current(fingerprint[0]) == fingerprint[0]:
            return cached[2]
    budget = _semantic_budget()
    _record_fingerprint(root / "docs", root, budget)
    _record_fingerprint(root / "docs" / "roadmap.md", root, budget)
    catalog = {
        "plan_sha_index": {},
        "plan_id_shas": {},
        "approved_shas": {},
        "manifest_anchors": [],
        "dir_anchor_shas": {},
        "dispatch_titles": {},
        "slice_title_index": {},
        "wp_title_index": {},
        "pair_wp_title_index": {},
        "catalog_truncated": False,
    }
    for req_dir in _semantic_request_dirs(root, targets, budget):
        if budget["exhausted"]:
            break
        _semantic_scan_request_dir(req_dir, root, budget, catalog, targets)
    catalog["slice_approved_shas"] = _semantic_slice_approved_shas(catalog)
    catalog["catalog_truncated"] = bool(
        budget["truncated"] or budget["exhausted"])
    _semantic_cache_put(cache_key, (
        target_key, _semantic_cache_fingerprint(budget, targets), catalog))
    return catalog


def _collect_request_dirs(root_real: Path, diagnostics: dict) -> list:
    requests_dir = root_real / "coordination" / "requests"
    try:
        exists = requests_dir.exists() or requests_dir.is_symlink()
    except OSError:
        exists = False
    if not exists:
        return []
    resolved_requests = _safe_resolve(requests_dir, root_real)
    if resolved_requests is None or not resolved_requests.is_dir():
        diagnostics["unsafe_paths"].append(str(requests_dir))
        return []
    try:
        children = list(resolved_requests.iterdir())
    except OSError:
        diagnostics["unreadable"] += 1
        return []
    safe = []
    for child in children:
        try:
            is_link = child.is_symlink()
            is_dir = child.is_dir()
        except OSError:
            continue
        if not is_dir and not is_link:
            continue
        resolved = _safe_resolve(child, root_real)
        if resolved is None or not resolved.is_dir():
            diagnostics["unsafe_paths"].append(str(child))
            continue
        try:
            mtime_ns = resolved.stat().st_mtime_ns
        except OSError:
            diagnostics["unreadable"] += 1
            continue
        safe.append((-mtime_ns, child.name, resolved))
    safe.sort(key=lambda item: (item[0], item[1]))
    return [(name, resolved) for _mtime, name, resolved in safe]


def plan_sha256(record: Mapping) -> str:
    """Public contract helper: primary plan digest from record or anchor."""
    sha = _text(record.get("plan_sha256"))
    if sha:
        return sha
    anchor = record.get("anchor")
    if isinstance(anchor, Mapping):
        sha = _text(anchor.get("plan_sha256"))
        if sha:
            return sha
    return ""


def _receipt_plan_sha(receipt: Mapping) -> str | None:
    sha = _text(receipt.get("plan_sha256"))
    if sha:
        return sha
    anchor = receipt.get("anchor")
    if isinstance(anchor, Mapping):
        return _text(anchor.get("plan_sha256"))
    return None


def _plan_match_digests(record: Mapping) -> set:
    values = set()
    for raw in (record.get("plan_sha256"), record.get("anchor_digest")):
        text = _text(raw)
        if text:
            values.add(text)
    anchor = record.get("anchor")
    if isinstance(anchor, Mapping):
        text = _text(anchor.get("plan_sha256"))
        if text:
            values.add(text)
    receipt = record.get("approval_receipt")
    if isinstance(receipt, Mapping):
        for raw in (receipt.get("plan_sha256"), receipt.get("anchor_digest")):
            text = _text(raw)
            if text:
                values.add(text)
    return values


def _append_plan_warning(diagnostics: dict, warning: str) -> None:
    warnings = diagnostics.setdefault("warnings", [])
    if isinstance(warnings, list) and warning not in warnings:
        warnings.append(warning)


def _verify_plan_receipt(receipt: object, plan_id: str, plan_sha: str,
                         diagnostics: dict, origin: str) -> dict | None:
    if not isinstance(receipt, Mapping):
        return None
    if _text(receipt.get("plan_id")) != plan_id:
        return None
    receipt_sha = _receipt_plan_sha(receipt)
    if (receipt.get("status") == "approved" and bool(plan_sha)
            and receipt_sha == plan_sha):
        return copy.deepcopy(dict(receipt))
    diagnostics["receipt_mismatches"].append({
        "code": "plan_receipt_mismatch",
        "plan_id": plan_id,
        "plan_sha256": plan_sha,
        "receipt_plan_sha256": receipt_sha,
        "status": receipt.get("status"),
        "source": origin,
    })
    _append_plan_warning(diagnostics, "plan_receipt_mismatch")
    return None


def _record_unmatched_receipt(receipt: Mapping, plan_ids: set[str],
                              diagnostics: dict, origin: str) -> None:
    receipt_pid = _text(receipt.get("plan_id"))
    diagnostics["receipt_mismatches"].append({
        "code": "plan_receipt_mismatch",
        "plan_id": receipt_pid,
        "receipt_plan_id": receipt_pid,
        "ledger_plan_ids": sorted(plan_ids),
        "plan_sha256": None,
        "receipt_plan_sha256": _receipt_plan_sha(receipt),
        "status": receipt.get("status"),
        "source": origin,
        "reason": "receipt_plan_id_not_in_ledger",
    })
    _append_plan_warning(diagnostics, "plan_receipt_mismatch")


def _plan_state_priority(record: Mapping) -> int:
    state = (_text(record.get("state")) or "").lower()
    return _PLAN_STATE_PRIORITY.get(state, 0)


def plan_activity_ms(record: Mapping) -> float:
    """Public contract helper: latest plan activity timestamp in milliseconds."""
    values = []
    raw_ts = record.get("ts_ms")
    if _number(raw_ts) and float(raw_ts) >= 0:
        values.append(float(raw_ts))
    for key in _PLAN_TS_FIELDS:
        value = record.get(key)
        if _number(value) and float(value) >= 0:
            values.append(float(value) * 1000.0)
    for round_key in ("r1_submissions", "r2_submissions"):
        for submission in record.get(round_key) or []:
            if not isinstance(submission, Mapping):
                continue
            value = submission.get("submitted_at")
            if _number(value) and float(value) >= 0:
                values.append(float(value) * 1000.0)
    return max(values) if values else 0.0


def _plan_last_submitted_at(record: Mapping) -> float | None:
    values = []
    direct = record.get("submitted_at")
    if _number(direct) and float(direct) >= 0:
        values.append(float(direct))
    for round_key in ("r1_submissions", "r2_submissions"):
        for submission in record.get(round_key) or []:
            if not isinstance(submission, Mapping):
                continue
            value = submission.get("submitted_at")
            if _number(value) and float(value) >= 0:
                values.append(float(value))
    return max(values) if values else None


def _plan_duration_ms(record: Mapping) -> int | float | None:
    explicit = _duration_value(record.get("duration_ms"))
    if explicit is not None:
        return explicit
    start = record.get("frozen_at")
    end = record.get("finalized_at")
    if not (_number(end) and float(end) >= 0):
        end = _plan_last_submitted_at(record)
    if (_number(start) and _number(end)
            and float(start) >= 0 and float(end) >= 0):
        return max(0.0, (float(end) - float(start)) * 1000.0)
    return None


def _ledger_entry_rank(info: Mapping) -> tuple:
    entry = info.get("entry")
    entry = entry if isinstance(entry, Mapping) else {}
    has_receipt = 1 if isinstance(entry.get("approval_receipt"), Mapping) else 0
    return (
        _plan_state_priority(entry),
        plan_activity_ms(entry),
        plan_sha256(entry),
        has_receipt,
    )


def _choose_ledger_entry(first: dict, second: dict) -> dict:
    if first["primary"] != second["primary"]:
        chosen, other = (
            (first, second) if first["primary"] else (second, first)
        )
    elif _ledger_entry_rank(second) > _ledger_entry_rank(first):
        chosen, other = second, first
    else:
        chosen, other = first, second
    entry = dict(chosen["entry"])
    other_receipt = other["entry"].get("approval_receipt")
    if "approval_receipt" not in entry and isinstance(
            other_receipt, Mapping):
        entry["approval_receipt"] = copy.deepcopy(other_receipt)
    merged = dict(chosen)
    merged["entry"] = entry
    return merged


def _ingest_plan_ledger(payload: object, origin: str, *, is_primary: bool,
                        receipt: object, receipt_origin: str,
                        diagnostics: dict, collected: dict) -> None:
    if (not isinstance(payload, Mapping)
            or payload.get("schema") not in (None, PLAN_LEDGER_SCHEMA)
            or not isinstance(payload.get("plans"), Mapping)):
        diagnostics["corrupt"] += 1
        return
    if receipt is not None and not isinstance(receipt, Mapping):
        diagnostics["corrupt"] += 1
        receipt = None
    plans = payload.get("plans") or {}
    plan_ids = {str(raw_id) for raw_id in plans}
    receipt_pid = _text(receipt.get("plan_id")) if receipt is not None else None
    receipt_unmatched = receipt is not None and (
        receipt_pid is None or receipt_pid not in plan_ids)
    if receipt_unmatched:
        _record_unmatched_receipt(
            receipt, plan_ids, diagnostics, receipt_origin or origin)
    for raw_plan_id, raw_record in plans.items():
        if not isinstance(raw_record, Mapping):
            diagnostics["corrupt"] += 1
            continue
        plan_id = str(raw_plan_id)
        entry = copy.deepcopy(dict(raw_record))
        entry.setdefault("plan_id", plan_id)
        sha = plan_sha256(entry)
        if receipt_unmatched:
            if (_text(entry.get("state")) or "").lower() == "approved":
                entry["approval_receipt_mismatch"] = True
        elif receipt is not None:
            verified = _verify_plan_receipt(
                receipt, plan_id, sha, diagnostics,
                receipt_origin or origin)
            if verified is not None:
                entry["approval_receipt"] = verified
            elif receipt_pid == plan_id:
                entry["approval_receipt_mismatch"] = True
        candidate = {
            "entry": entry, "primary": bool(is_primary), "sha": sha,
        }
        key = (plan_id, sha)
        existing = collected.get(key)
        collected[key] = (
            candidate if existing is None
            else _choose_ledger_entry(existing, candidate)
        )


def _finalize_merged_ledger(collected: dict, diagnostics: dict,
                            source_files: list, *, complete_scan: bool,
                            truncated: bool, scanned_dirs: int,
                            total_request_dirs: int) -> dict:
    entries = []
    versions: dict[str, list] = {}
    primary_keys = set()
    for (plan_id, sha), info in collected.items():
        entry = info["entry"]
        if sha and not _text(entry.get("plan_sha256")):
            entry["plan_sha256"] = sha
        entries.append(entry)
        versions.setdefault(plan_id, []).append(entry)
        if info["primary"]:
            primary_keys.add((plan_id, sha))
    entries.sort(key=lambda item: (
        str(item.get("plan_id") or ""), plan_sha256(item)))
    conflicting = []
    for plan_id in sorted(versions):
        plan_entries = sorted(
            versions[plan_id], key=lambda item: plan_sha256(item))
        versions[plan_id] = plan_entries
        shas = sorted({plan_sha256(item) for item in plan_entries})
        if len(shas) > 1:
            conflicting.append(plan_id)
            diagnostics["version_conflicts"].append({
                "code": "plan_id_version_conflict",
                "plan_id": plan_id,
                "plan_sha256s": shas,
            })
    warnings = diagnostics["warnings"]
    if conflicting and "plan_id_version_conflict" not in warnings:
        warnings.append("plan_id_version_conflict")
    plans = {}
    for plan_id in sorted(versions):
        plan_entries = versions[plan_id]
        primary_entries = [
            entry for entry in plan_entries
            if (plan_id, plan_sha256(entry)) in primary_keys
        ]
        pool = primary_entries or plan_entries
        plans[plan_id] = max(pool, key=lambda entry: (
            _plan_state_priority(entry), plan_activity_ms(entry),
            plan_sha256(entry)))
    diagnostics["truncated"] = bool(truncated)
    if truncated:
        _append_plan_warning(diagnostics, "plan_ledger_scan_truncated")
    has_anomaly = (
        diagnostics["corrupt"] > 0
        or diagnostics["unreadable"] > 0
        or bool(diagnostics["unsafe_paths"])
    )
    if has_anomaly:
        _append_plan_warning(diagnostics, "plan_ledger_scan_incomplete")
    return {
        "schema": PLAN_LEDGER_SCHEMA,
        "plans": plans,
        "entries": entries,
        "versions_by_plan_id": versions,
        "conflicting_plan_ids": conflicting,
        "complete_scan": complete_scan,
        "scanned_dirs": scanned_dirs,
        "total_request_dirs": total_request_dirs,
        "source_files": list(source_files),
        "diagnostics": diagnostics,
    }


def load_merged_plan_review_ledger(
    project_root, *, primary_ledger_path=None, batch_size: int = 32,
    max_total_dirs: int = 512,
) -> dict:
    """Merge primary and request-directory plan ledgers with strict receipts."""
    root_real = Path(project_root).resolve(strict=True)
    diagnostics = {
        "corrupt": 0, "unreadable": 0, "unsafe_paths": [],
        "receipt_mismatches": [], "version_conflicts": [],
        "truncated": False, "warnings": [],
    }
    source_files: list[str] = []
    collected: dict = {}
    dirs = _collect_request_dirs(root_real, diagnostics)
    total = len(dirs)
    max_dirs = max(0, int(max_total_dirs))
    batch = max(1, int(batch_size))
    limit_dirs = min(total, max_dirs)
    truncated = total > max_dirs
    scanned = 0
    for start in range(0, limit_dirs, batch):
        for index in range(start, min(start + batch, limit_dirs)):
            _name, resolved = dirs[index]
            scanned += 1
            ledger_path = resolved / "plan-review-ledger.json"
            payload = _read_json_file(
                ledger_path, root_real, diagnostics, source_files,
                require_dict=True)
            if payload is None:
                continue
            receipt_path = resolved / "plan-approval-receipt.json"
            receipt = _read_json_file(
                receipt_path, root_real, diagnostics, source_files)
            _ingest_plan_ledger(
                payload, str(ledger_path), is_primary=False,
                receipt=receipt, receipt_origin=str(receipt_path),
                diagnostics=diagnostics, collected=collected)
    if primary_ledger_path is not None:
        primary_path = Path(primary_ledger_path)
        payload = _read_json_file(
            primary_path, None, diagnostics, source_files, require_dict=True)
        if payload is not None:
            receipt_path = primary_path.parent / "plan-approval-receipt.json"
            receipt = _read_json_file(
                receipt_path, None, diagnostics, source_files)
            _ingest_plan_ledger(
                payload, str(primary_path), is_primary=True,
                receipt=receipt, receipt_origin=str(receipt_path),
                diagnostics=diagnostics, collected=collected)
    complete_scan = (
        total <= max_dirs
        and diagnostics["corrupt"] == 0
        and diagnostics["unreadable"] == 0
        and len(diagnostics["unsafe_paths"]) == 0
    )
    return _finalize_merged_ledger(
        collected, diagnostics, source_files, complete_scan=complete_scan,
        truncated=truncated, scanned_dirs=scanned,
        total_request_dirs=total)


def _plan_ts_ms(record: Mapping) -> int | float:
    if "ts_ms" in record:
        return _valid_ms(record.get("ts_ms"))
    for key in _PLAN_TS_FIELDS:
        value = record.get(key)
        if value is not None and _number(value) and float(value) >= 0:
            return float(value) * 1000.0
    return 0


def _plan_evidence_version(record: Mapping, state: str) -> str:
    anchor = record.get("anchor")
    anchor_sha = anchor.get("plan_sha256") if isinstance(anchor, Mapping) else None
    return (
        _text(record.get("r1_bundle_sha256"))
        or _text(record.get("plan_sha256"))
        or _text(anchor_sha)
        or f"state:{state}"
    )


def _plan_trigger_eligible(record: Mapping, plan_id: str,
                           plan_sha: str) -> bool:
    state = _text(record.get("state")) or ""
    if state != "approved":
        return False
    finalized = record.get("finalized_at")
    if not (_number(finalized) and float(finalized) >= 0):
        return False
    if record.get("approval_receipt_mismatch"):
        return False
    receipt = record.get("approval_receipt")
    if receipt is None:
        return True
    if not isinstance(receipt, Mapping):
        return False
    if receipt.get("status") != "approved":
        return False
    if _text(receipt.get("plan_id")) != plan_id:
        return False
    return bool(plan_sha) and _receipt_plan_sha(receipt) == plan_sha


def _plan_root_span(plan_id: str, record: Mapping, visibility: Mapping,
                    context: Mapping, span_key: str | None = None) -> dict:
    state = _text(record.get("state")) or _text(visibility.get("state")) or "unknown"
    key = span_key or plan_id
    sha = plan_sha256(record)
    finalized = record.get("finalized_at")
    finalized_at = (
        float(finalized)
        if _number(finalized) and float(finalized) >= 0 else None
    )
    span = {
        "span_id": f"plan:{key}",
        "track_id": "plan_cross_review",
        "source_kind": "plan_review",
        "source_record_id": plan_id,
        "task_id": _text(record.get("task_id")),
        "stage_id": _text(record.get("stage_id")),
        "topology_node_id": _text(record.get("topology_node_id")),
        "project_id": _text(record.get("project_id")) or context["project_id"],
        "label": f"Plan {plan_id} ({state})",
        "status": _PLAN_STATE_STATUS.get(state, "unknown"),
        "ts_ms": _plan_ts_ms(record),
        "duration_ms": _plan_duration_ms(record),
        "plan_id": plan_id,
        "raw_detail": {
            "is_plan_root": True,
            "plan_id": plan_id,
            "plan_state": state,
            "plan_sha256": sha,
            "finalized_at": finalized_at,
            "trigger_eligible": _plan_trigger_eligible(record, plan_id, sha),
            "plan_match_digests": sorted(_plan_match_digests(record)),
        },
    }
    if sha:
        span["plan_anchor_digest"] = sha
    if finalized_at is not None:
        span["finished_ts_ms"] = finalized_at * 1000.0
    for field in ("slice_id", "wp_id"):
        text = _text(record.get(field))
        if text is not None:
            span[field] = text
    return _enrich_span_semantics(
        span, record, context.get("semantic_catalog"))


def _plan_review_span(plan_id: str, round_label: str, index: int,
                      submission: Mapping, record: Mapping,
                      context: Mapping, span_key: str | None = None) -> dict:
    seat = _text(submission.get("seat")) or f"seat-{index + 1}"
    verdict = _text(submission.get("verdict")) or "unknown"
    key = span_key or plan_id
    submitted = submission.get("submitted_at")
    if _number(submitted) and float(submitted) >= 0:
        ts_ms = float(submitted) * 1000.0
    else:
        ts_ms = _plan_ts_ms(record)
    sha = plan_sha256(record)
    span = {
        "span_id": f"plan:{key}:{round_label}:{seat}:{index}",
        "track_id": "plan_cross_review",
        "source_kind": "plan_review",
        "source_record_id": plan_id,
        "project_id": _text(record.get("project_id")) or context["project_id"],
        "label": f"{round_label.upper()} {seat}: {verdict}",
        "status": _PLAN_VERDICT_STATUS.get(verdict, "unknown"),
        "ts_ms": ts_ms,
        "duration_ms": None,
        "plan_id": plan_id,
        "raw_detail": {
            "seat": seat,
            "origin_family": _text(submission.get("origin_family")),
            "verdict": verdict,
            "is_plan_root": False,
        },
    }
    if sha:
        span["plan_anchor_digest"] = sha
    span["role_label"] = _semantic_role_label(seat)
    _apply_advisory_span_fields(span, seat)
    return _enrich_span_semantics(
        span, submission, context.get("semantic_catalog"))


def _plan_advisory_span(plan_id: str, index: int, submission: Mapping,
                        record: Mapping, context: Mapping,
                        span_key: str) -> dict:
    seat = (_text(submission.get("seat"))
            or _text(submission.get("role"))
            or f"ADVISORY-{index + 1}")
    verdict = _text(submission.get("verdict")) or "unknown"
    submitted = submission.get("submitted_at")
    if _number(submitted) and float(submitted) >= 0:
        ts_ms = float(submitted) * 1000.0
    else:
        ts_ms = _plan_ts_ms(record)
    sha = plan_sha256(record)
    span = {
        "span_id": f"plan:{span_key}:advisory:{seat}:{index}",
        "track_id": "plan_cross_review",
        "source_kind": "plan_review",
        "source_record_id": plan_id,
        "project_id": _text(record.get("project_id")) or context["project_id"],
        "label": f"ADVISORY {seat}: {verdict}",
        "status": _PLAN_VERDICT_STATUS.get(verdict, "unknown"),
        "ts_ms": ts_ms,
        "duration_ms": None,
        "plan_id": plan_id,
        "raw_detail": {
            "seat": seat,
            "origin_family": _text(submission.get("origin_family")),
            "verdict": verdict,
            "is_plan_root": False,
            "advisory_only": True,
            "voting_weight": 0,
        },
    }
    if sha:
        span["plan_anchor_digest"] = sha
    span["role_label"] = _semantic_role_label(seat)
    if verdict and verdict.upper() != "UNKNOWN":
        span["audit_verdict"] = verdict
    span = _enrich_span_semantics(
        span, submission, context.get("semantic_catalog"))
    span["role_label"] = "顾问席（0 票权）"
    _apply_advisory_span_fields(span, seat, force=True)
    if verdict and verdict.upper() != "UNKNOWN":
        span["audit_verdict"] = verdict
    return span


def _plan_advisory_artifacts(plan_id: str, root_span: Mapping,
                             record: Mapping, visibility: Mapping,
                             context: Mapping, key: str,
                             evidence: str) -> tuple[list[dict], list[dict], list[dict]]:
    submissions = visibility.get("advisory_submissions")
    if not isinstance(submissions, list):
        return [], [], []
    spans: list[dict] = []
    flows: list[dict] = []
    markers: list[dict] = []
    for index, submission in enumerate(submissions):
        if not isinstance(submission, Mapping):
            continue
        review = _plan_advisory_span(
            plan_id, index, submission, record, context, key)
        spans.append(review)
        flows.append(_flow(
            f"plan-advisory-flow:{key}:{index}", "reviews",
            root_span["span_id"], review["span_id"], evidence,
        ))
        markers.extend(_plan_finding_markers(
            key, submission, root_span["ts_ms"], "advisory"))
    return spans, flows, markers


def _plan_r1_sealed(record: Mapping) -> bool:
    try:
        from .plan_cross_review_policy import is_r1_actually_sealed
    except ImportError:
        is_r1_actually_sealed = None
    if callable(is_r1_actually_sealed):
        try:
            return bool(is_r1_actually_sealed(dict(record)))
        except Exception:
            return False
    state = _text(record.get("state")) or ""
    if state not in _SEALED_PLAN_STATES:
        return False
    if state in ("superseded", "gc_archived"):
        return bool(_text(record.get("r1_bundle_sha256")))
    return True


def _finding_severity(value: object) -> str:
    text = _text(value)
    if text == "Blocker":
        return "error"
    if text == "Major":
        return "warning"
    return "info"


def _plan_finding_markers(plan_key: str, submission: Mapping,
                          ts_ms: int | float,
                          round_label: str) -> list[dict]:
    markers: list[dict] = []
    keys = ("findings",) if round_label == "r1" else ("new_findings", "findings")
    for key in keys:
        for finding in submission.get(key) or []:
            if not isinstance(finding, Mapping):
                continue
            finding_id = _text(finding.get("finding_id"))
            if finding_id is None:
                continue
            markers.append(_marker(
                f"plan-finding:{plan_key}:{finding_id}",
                f"{finding_id} ({_text(finding.get('severity')) or 'unknown'})",
                ts_ms,
                _finding_severity(finding.get("severity")),
                "plan_review",
            ))
    return markers


def _plan_artifacts(plan_id: str, record: Mapping, visibility: Mapping,
                    context: Mapping,
                    span_key: str | None = None) -> tuple[list[dict], list[dict], list[dict]]:
    key = span_key or plan_id
    root_span = _plan_root_span(plan_id, record, visibility, context, key)
    root_marker = _marker(
        f"plan-state:{key}:{root_span['status']}",
        f"{plan_id}: {root_span['label'].split('(')[-1].rstrip(')')}",
        root_span["ts_ms"],
        "info",
        "plan_review",
    )
    spans = [root_span]
    flows: list[dict] = []
    markers = [root_marker]
    state = _text(record.get("state")) or "unknown"
    if not _plan_r1_sealed(record):
        return spans, flows, markers
    evidence = _plan_evidence_version(record, state)
    for round_key, round_label in (
        ("r1_submissions", "r1"), ("r2_submissions", "r2"),
    ):
        submissions = visibility.get(round_key)
        if not isinstance(submissions, list):
            continue
        for index, submission in enumerate(submissions):
            if not isinstance(submission, Mapping):
                continue
            review = _plan_review_span(
                plan_id, round_label, index, submission, record, context, key)
            spans.append(review)
            flows.append(_flow(
                f"plan-flow:{key}:{round_label}:{index}",
                "reviews", root_span["span_id"], review["span_id"], evidence,
            ))
            markers.extend(_plan_finding_markers(
                key, submission, root_span["ts_ms"], round_label))
    advisory_spans, advisory_flows, advisory_markers = (
        _plan_advisory_artifacts(
            plan_id, root_span, record, visibility, context, key, evidence)
    )
    spans.extend(advisory_spans)
    flows.extend(advisory_flows)
    markers.extend(advisory_markers)
    return spans, flows, markers


def _plan_span_key(record: Mapping, plan_id: str,
                   conflicting: set) -> str:
    if plan_id not in conflicting:
        return plan_id
    sha = plan_sha256(record)
    return f"{plan_id}:{sha[:12]}" if sha else plan_id


def _merge_plan_diag(diag: dict, merged: Mapping) -> None:
    source = merged.get("diagnostics")
    source = source if isinstance(source, Mapping) else {}
    for key in ("corrupt", "unreadable"):
        items = source.get(key) or []
        if isinstance(items, list):
            diag[key] += len(items)
        elif isinstance(items, int) and not isinstance(items, bool) and items > 0:
            diag[key] += items
    for key in ("unsafe_paths", "receipt_mismatches", "version_conflicts", "warnings"):
        diag[key] = copy.deepcopy(list(source.get(key) or []))
    diag["complete_scan"] = bool(merged.get("complete_scan", False))
    diag["scanned_dirs"] = int(merged.get("scanned_dirs") or 0)
    diag["total_request_dirs"] = int(merged.get("total_request_dirs") or 0)
    diag["conflicting_plan_ids"] = list(merged.get("conflicting_plan_ids") or [])
    warnings = diag["warnings"]
    if not diag["complete_scan"]:
        has_anomaly = (
            diag["corrupt"] > 0 or diag["unreadable"] > 0
            or bool(diag["unsafe_paths"])
        )
        if has_anomaly:
            _append_plan_warning(diag, "plan_ledger_scan_incomplete")
        truncated = bool(source.get("truncated")) or not has_anomaly
        if truncated:
            _append_plan_warning(diag, "plan_ledger_scan_truncated")
    if diag["conflicting_plan_ids"] and "plan_id_version_conflict" not in warnings:
        warnings.append("plan_id_version_conflict")


def _plan_ledger_meta(merged: Mapping) -> dict:
    digests = {}
    versions = merged.get("versions_by_plan_id")
    if isinstance(versions, Mapping):
        for plan_id, entries in versions.items():
            if not isinstance(entries, list):
                continue
            values = set()
            for entry in entries:
                if isinstance(entry, Mapping):
                    values.update(_plan_match_digests(entry))
            digests[str(plan_id)] = sorted(values)
    return {
        "complete_scan": bool(merged.get("complete_scan", False)),
        "conflicting_plan_ids": list(merged.get("conflicting_plan_ids") or []),
        "versions_by_plan_id": digests,
    }


def _collect_plan_cross_review(context: Mapping) -> dict:
    plugin_id = "builtin.plan_cross_review"
    diag_key = _plugin_diag_key(plugin_id)
    diag = _empty_diag()
    spans: list[dict] = []
    flows: list[dict] = []
    markers: list[dict] = []
    meta = {
        "complete_scan": True, "conflicting_plan_ids": [],
        "versions_by_plan_id": {},
    }
    try:
        merged = load_merged_plan_review_ledger(
            context["project_root"],
            primary_ledger_path=context.get("plan_ledger_path"))
    except (OSError, ValueError, RuntimeError):
        diag["unreadable"] += 1
        meta["complete_scan"] = False
        merged = None
    if isinstance(merged, Mapping):
        _merge_plan_diag(diag, merged)
        meta = _plan_ledger_meta(merged)
        actor_role = context.get("actor_role") or "operator"
        conflicting = set(meta["conflicting_plan_ids"])
        for entry in merged.get("entries") or []:
            if not isinstance(entry, Mapping):
                diag["corrupt"] += 1
                continue
            plan_id = _text(entry.get("plan_id"))
            if plan_id is None:
                diag["corrupt"] += 1
                continue
            record = dict(entry)
            record.setdefault("plan_id", plan_id)
            try:
                visibility = round_visibility(
                    record,
                    actor_role=actor_role,
                    actor_family=context.get("actor_family"),
                    actor_seat=context.get("actor_seat"),
                )
            except PlanCrossReviewPolicyError:
                diag["corrupt"] += 1
                continue
            span_key = _plan_span_key(record, plan_id, conflicting)
            made = _plan_artifacts(
                plan_id, record, visibility, context, span_key)
            spans.extend(made[0])
            flows.extend(made[1])
            markers.extend(made[2])
    tracks = (
        [_track("plan_cross_review", "Plan Cross Review", plugin_id)]
        if spans else []
    )
    return {
        "tracks": tracks,
        "spans": spans,
        "flows": flows,
        "markers": markers,
        "diagnostics": {diag_key: diag},
        "meta": {"plan_ledger": meta},
    }


def _stage_status(value: object) -> str:
    text = _text(value)
    if text in TRACE_SPAN_STATUSES:
        return text
    return _STAGE_STATUS.get((text or "").lower(), "unknown")


def _stage_span(node: Mapping, project_id: str) -> dict | None:
    node_id = _text(node.get("id"))
    if node_id is None:
        return None
    ts_missing = _optional_valid_ms(node.get("ts_ms")) is None
    span = {
        "span_id": node_id,
        "track_id": "project_stages",
        "source_kind": "project_stage",
        "source_record_id": node_id,
        "task_id": _text(node.get("task_id")),
        "stage_id": node_id,
        "topology_node_id": node_id,
        "project_id": project_id,
        "label": (
            _text(node.get("label"))
            or _text(node.get("title"))
            or node_id
        ),
        "status": _stage_status(node.get("status")),
        "ts_ms": _valid_ms(node.get("ts_ms")),
        "duration_ms": _duration_value(node.get("duration_ms")),
        "raw_detail": {
            "lane_id": node.get("lane_id"),
            "kind": node.get("kind"),
            "depends_on": list(node.get("depends_on") or []),
            "col": node.get("col"),
            "row": node.get("row"),
        },
    }
    if ts_missing:
        span["ts_missing"] = True
    return span


def _collect_project_stages(context: Mapping) -> dict:
    plugin_id = "builtin.project_stages"
    diag_key = _plugin_diag_key(plugin_id)
    diag = _empty_diag()
    topology = context.get("topology")
    if topology is None:
        try:
            topology = build_project_swimlane_topology(
                Path(context["project_root"]))
        except (ProjectSwimlaneError, OSError, ValueError):
            diag["unreadable"] += 1
            topology = None
    if not isinstance(topology, Mapping):
        return {
            "tracks": [], "spans": [], "flows": [], "markers": [],
            "diagnostics": {diag_key: diag},
        }
    project_id = _text(topology.get("project_id")) or context["project_id"]
    evidence = (
        _text(topology.get("topology_source"))
        or _text(topology.get("schema"))
        or "project-swimlane-topology/1"
    )
    spans = []
    nodes = topology.get("nodes")
    if isinstance(nodes, list):
        for node in nodes:
            if not isinstance(node, Mapping):
                continue
            span = _stage_span(node, project_id)
            if span is not None:
                spans.append(span)
    budget = context.get("flow_budget")
    if isinstance(budget, _PluginFlowBudget):
        budget.register_spans(spans)
    flows = []
    edges = topology.get("edges")
    if isinstance(edges, list):
        for index, edge in enumerate(edges):
            if not isinstance(edge, Mapping):
                continue
            source = _text(edge.get("from"))
            target = _text(edge.get("to"))
            if source is None or target is None:
                continue
            if budget is not None and not (
                    source in budget.span_ids and target in budget.span_ids):
                continue
            edge_id = _text(edge.get("id")) or f"{source}-{target}-{index}"
            key = (f"topology:{edge_id}", "depends_on", source, target, evidence)
            if budget is not None:
                if budget.offer(key):
                    budget.accept(_flow(*key))
            else:
                flows.append(_flow(*key))
    tracks = (
        [_track("project_stages", "Project Stages", plugin_id)]
        if spans else []
    )
    return {
        "tracks": tracks,
        "spans": spans,
        "flows": flows,
        "markers": [],
        "diagnostics": {diag_key: diag},
    }


def _collect_trellis_spec(context: Mapping) -> dict:
    plugin_id = "optional.trellis_spec"
    diag_key = _plugin_diag_key(plugin_id)
    diag = _empty_diag()
    state = resolve_trellis_plugin_state(
        context.get("effective_config"),
        in_flight_attempts=context.get("in_flight_attempts", 0),
    )
    if state != "enabled":
        return {
            "tracks": [], "spans": [], "flows": [], "markers": [],
            "diagnostics": {diag_key: diag},
        }
    index = index_trellis_workspace(
        Path(context["project_root"]), enabled=True)
    diag["unreadable"] = len(index.get("diagnostics") or [])
    spans: list[dict] = []
    markers: list[dict] = []
    for spec in index.get("specs") or []:
        path = _text(spec.get("path"))
        if path is None:
            continue
        spans.append({
            "span_id": f"trellis-spec:{path}",
            "track_id": "trellis_spec",
            "source_kind": "trellis_spec",
            "source_record_id": path,
            "project_id": context["project_id"],
            "label": f"Spec {path}",
            "status": "ok",
            "ts_ms": 0,
            "duration_ms": None,
            "raw_detail": {
                "size_bytes": spec.get("size_bytes"),
                "sha256": spec.get("sha256"),
            },
        })
        markers.append(_marker(
            f"trellis-spec:{path}", path, 0, "info", "trellis_spec"))
    for task in index.get("tasks") or []:
        name = _text(task.get("task_name"))
        if name is None:
            continue
        spans.append({
            "span_id": f"trellis-task:{name}",
            "track_id": "trellis_spec",
            "source_kind": "trellis_spec",
            "source_record_id": name,
            "task_id": name,
            "project_id": context["project_id"],
            "label": f"Task {name}",
            "status": "ok" if bool(task.get("has_prd")) else "not_started",
            "ts_ms": 0,
            "duration_ms": None,
            "raw_detail": {
                "has_prd": bool(task.get("has_prd")),
                "has_implement_jsonl": bool(task.get("has_implement_jsonl")),
            },
        })
        markers.append(_marker(
            f"trellis-task:{name}", f"Task {name}", 0, "info", "trellis_spec"))
    tracks = (
        [_track("trellis_spec", "Trellis Spec", plugin_id)]
        if spans or markers else []
    )
    return {
        "tracks": tracks,
        "spans": spans,
        "flows": [],
        "markers": markers,
        "diagnostics": {diag_key: diag},
    }


_DEFAULT_COLLECTORS = (
    ("builtin.dispatch_telemetry", _collect_dispatch_telemetry),
    ("builtin.mobile_turns", _collect_mobile_turns),
    ("builtin.session_ledger", _collect_session_ledger),
    ("builtin.plan_cross_review", _collect_plan_cross_review),
    ("builtin.project_stages", _collect_project_stages),
    ("optional.trellis_spec", _collect_trellis_spec),
)


class TraceLaneRegistry:
    """Mutable plugin registry for trace lane collectors."""

    def __init__(self) -> None:
        self._collectors: dict[str, object] = {}

    def register(self, plugin_id: str, collector_fn) -> None:
        if not isinstance(plugin_id, str) or not plugin_id.strip():
            raise TraceTimelineError("invalid_trace_plugin")
        if not callable(collector_fn):
            raise TraceTimelineError("invalid_trace_plugin")
        self._collectors[plugin_id.strip()] = collector_fn

    def list_plugins(self) -> list[str]:
        return sorted(self._collectors)

    def get(self, plugin_id: str):
        return self._collectors.get(plugin_id)


def default_trace_lane_registry() -> TraceLaneRegistry:
    registry = TraceLaneRegistry()
    for plugin_id, collector in _DEFAULT_COLLECTORS:
        registry.register(plugin_id, collector)
    return registry


def _normalize_source_filter(value: object) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        items = [value]
    else:
        try:
            items = list(value)
        except TypeError:
            items = []
    result = sorted({
        item.strip() for item in items
        if isinstance(item, str) and item.strip()
    })
    return result


def _active_plugins(plugin_ids: list[str], source_filter: list[str] | None) -> list[str]:
    if source_filter is None:
        return list(plugin_ids)
    allowed = set(source_filter)
    if TRELLIS_PLUGIN_ID in allowed:
        allowed.add("optional.trellis_spec")
    active = []
    for plugin_id in plugin_ids:
        source_kinds = _PLUGIN_SOURCE_KINDS.get(plugin_id)
        if source_kinds is None:
            single = _PLUGIN_SOURCE_KIND.get(plugin_id)
            source_kinds = (single,) if single else ()
        diag_key = _plugin_diag_key(plugin_id)
        if (
            plugin_id in allowed
            or diag_key in allowed
            or any(kind in allowed for kind in source_kinds)
        ):
            active.append(plugin_id)
    return active


def _normalize_track(raw: object, plugin_id: str) -> dict | None:
    if not isinstance(raw, Mapping):
        return None
    track_id = _text(raw.get("track_id"))
    if track_id is None:
        return None
    out = {
        "track_id": track_id,
        "label": _text(raw.get("label")) or track_id,
        "plugin_id": _text(raw.get("plugin_id")) or plugin_id,
        "kind": _text(raw.get("kind")) or "source",
    }
    display = _text(raw.get("display_label"))
    if display:
        out["display_label"] = display
    return out


def _normalize_marker(raw: object, plugin_id: str,
                      index: int) -> dict | None:
    if not isinstance(raw, Mapping):
        return None
    marker_id = _text(raw.get("marker_id")) or f"{plugin_id}:marker:{index + 1}"
    marker = {
        "marker_id": marker_id,
        "label": _text(raw.get("label")) or marker_id,
        "ts_ms": _valid_ms(raw.get("ts_ms")),
        "severity": _text(raw.get("severity")) or "info",
    }
    source_kind = _text(raw.get("source_kind")) or _PLUGIN_SOURCE_KIND.get(plugin_id)
    if source_kind:
        marker["source_kind"] = source_kind
    return marker


class _PluginFlowBudget:
    """Bound visible unique plugin flow materialization during collection."""

    def __init__(self, max_flows: int, fail_on_flow_limit: bool) -> None:
        self.max_flows = max(0, int(max_flows))
        self.fail_on_flow_limit = fail_on_flow_limit
        self.span_ids: set[str] = set()
        self.seen_keys: set[tuple] = set()
        self.flows: list[dict] = []
        self.total_available = 0
        self.truncated = False

    def register_spans(self, raw_spans: object) -> None:
        if not isinstance(raw_spans, (list, tuple)):
            return
        for raw in raw_spans:
            span_id = _text(raw.get("span_id")) if isinstance(raw, Mapping) else None
            if span_id is not None:
                self.span_ids.add(span_id)

    def visible(self, flow: Mapping) -> bool:
        return (flow["from_endpoint_id"] in self.span_ids
                and flow["to_endpoint_id"] in self.span_ids)

    def offer(self, key: tuple) -> bool:
        if key in self.seen_keys:
            return False
        self.seen_keys.add(key)
        self.total_available += 1
        if len(self.flows) >= self.max_flows:
            self.truncated = True
            if self.fail_on_flow_limit:
                raise TraceTimelineError("trace_export_too_large")
            return False
        return True

    def accept(self, flow: dict) -> None:
        self.flows.append(flow)


def _offer_flow(budget: _PluginFlowBudget, flow: dict) -> None:
    if budget.offer(_flow_key(flow)):
        budget.accept(flow)


def _collect_plugin_output(plugin_id: str, output: Mapping,
                           diag: dict, budget: _PluginFlowBudget,
                           tracks: list[dict], spans: list[dict],
                           deferred_flows: list[dict], markers: list[dict],
                           meta: dict) -> None:
    output_meta = output.get("meta")
    if isinstance(output_meta, Mapping):
        for key, value in output_meta.items():
            if isinstance(value, Mapping):
                merged_meta = meta.setdefault(str(key), {})
                if isinstance(merged_meta, dict):
                    merged_meta.update(value)
    provided = output.get("diagnostics")
    if isinstance(provided, Mapping):
        source_diag = provided.get(_plugin_diag_key(plugin_id))
        if not isinstance(source_diag, Mapping):
            source_diag = provided.get(plugin_id)
        if not isinstance(source_diag, Mapping) and any(
            key in provided for key in ("corrupt", "unlinked", "unreadable")
        ):
            source_diag = provided
        if isinstance(source_diag, Mapping):
            diag.update(_plugin_diag(source_diag))
    for track in output.get("tracks") or []:
        normalized = _normalize_track(track, plugin_id)
        if normalized is not None:
            tracks.append(normalized)
    normalized_spans = []
    for raw_span in output.get("spans") or []:
        try:
            normalized = normalize_trace_span(raw_span)
        except TraceTimelineError:
            diag["corrupt"] += 1
            continue
        spans.append(normalized)
        normalized_spans.append(normalized)
    budget.register_spans(normalized_spans)
    for raw_flow in output.get("flows") or []:
        try:
            normalized_flow = normalize_trace_flow(raw_flow)
        except TraceTimelineError:
            diag["corrupt"] += 1
            continue
        if budget.visible(normalized_flow):
            _offer_flow(budget, normalized_flow)
        else:
            deferred_flows.append(normalized_flow)
    for index, raw_marker in enumerate(output.get("markers") or []):
        normalized = _normalize_marker(raw_marker, plugin_id, index)
        if normalized is not None:
            markers.append(normalized)


def _collect_plugins(registry: TraceLaneRegistry, active_plugins: list[str],
                     context: Mapping, *,
                     max_flows: int = MAX_EXPORT_FLOWS,
                     fail_on_flow_limit: bool = False) -> dict:
    budget = _PluginFlowBudget(max_flows, fail_on_flow_limit)
    plugin_context = dict(context)
    plugin_context["flow_budget"] = budget
    tracks: list[dict] = []
    spans: list[dict] = []
    deferred_flows: list[dict] = []
    markers: list[dict] = []
    meta: dict = {}
    diagnostics = {
        _plugin_diag_key(plugin_id): _empty_diag()
        for plugin_id in registry.list_plugins()
    }
    for plugin_id in active_plugins:
        diag_key = _plugin_diag_key(plugin_id)
        diag = diagnostics.setdefault(diag_key, _empty_diag())
        collector = registry.get(plugin_id)
        try:
            output = collector(plugin_context) if collector is not None else None
        except TraceTimelineError as error:
            if error.code == "trace_export_too_large":
                raise
            diag["unreadable"] += 1
            output = None
        except Exception:
            diag["unreadable"] += 1
            output = None
        if output is None:
            continue
        if not isinstance(output, Mapping):
            diag["unreadable"] += 1
            continue
        _collect_plugin_output(
            plugin_id, output, diag, budget,
            tracks, spans, deferred_flows, markers, meta)
    for flow in deferred_flows:
        if budget.visible(flow):
            _offer_flow(budget, flow)
    if budget.truncated:
        _mark_flows_truncated(diagnostics)
    return {
        "tracks": tracks,
        "spans": spans,
        "flows": _sort_flows(budget.flows),
        "plugin_total_available": budget.total_available,
        "plugin_flow_keys": budget.seen_keys,
        "markers": markers,
        "diagnostics": diagnostics,
        "meta": meta,
    }


def _canonical_digest(value: object) -> str:
    raw = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _dedupe_tracks(tracks: list[dict]) -> list[dict]:
    seen: dict[str, dict] = {}
    for track in tracks:
        seen.setdefault(track["track_id"], track)
    return [seen[key] for key in sorted(seen)]


def _dedupe_spans(spans: list[dict]) -> list[dict]:
    seen: dict[str, dict] = {}
    for span in sorted(spans, key=span_sort_key):
        seen.setdefault(span["span_id"], span)
    return sorted(seen.values(), key=span_sort_key)


def _flow_key(flow: Mapping) -> tuple:
    return (
        flow["flow_id"], flow["relation_type"], flow["from_endpoint_id"],
        flow["to_endpoint_id"], flow["evidence_version"],
    )


def _sort_flows(flows: list[dict]) -> list[dict]:
    unique = {}
    for flow in flows:
        unique.setdefault(_flow_key(flow), flow)
    return [unique[key] for key in sorted(unique)]


def _sort_markers(markers: list[dict]) -> list[dict]:
    return sorted(
        markers,
        key=lambda item: (float(item.get("ts_ms") or 0), str(item.get("marker_id"))),
    )


def _span_project(span: Mapping) -> str | None:
    return _text(span.get("project_id"))


def _span_ts(span: Mapping) -> float:
    value = span.get("ts_ms")
    return float(value) if _number(value) else 0.0


def _dispatch_role(span: Mapping) -> str:
    raw = span.get("raw_detail")
    if isinstance(raw, Mapping):
        role = _text(raw.get("role"))
        if role:
            return role
    return ""


def _is_audit_span(span: Mapping) -> bool:
    if span.get("source_kind") != "cli_dispatch":
        return False
    role = _dispatch_role(span).strip().upper()
    return (bool(_REVIEW_ROLE_RE.match(role))
            or bool(_SUP_ROLE_RE.match(role))
            or bool(_ADVISORY_ROLE_RE.match(role))
            or role.startswith("AUDIT"))


def _is_exec_span(span: Mapping) -> bool:
    kind = span.get("source_kind")
    if kind == "watched_exec":
        return True
    if kind != "cli_dispatch":
        return False
    return not _is_audit_span(span)


def _is_review_source_exec_span(span: Mapping) -> bool:
    if not _is_exec_span(span):
        return False
    if span.get("source_kind") == "watched_exec":
        return True
    role = _dispatch_role(span).strip().upper()
    return not role or role.startswith("EXEC")


def _project_group_id(project: str | None,
                      project_aliases: object) -> str | None:
    if project is None:
        return None
    if isinstance(project_aliases, (set, frozenset, list, tuple)):
        aliases = {str(item) for item in project_aliases if _text(item)}
        if project in aliases and aliases:
            return sorted(aliases)[0]
    return project


def _same_project(first: str | None, second: str | None,
                  project_aliases: object) -> bool:
    if first is None or second is None:
        return False
    if first == second:
        return True
    if isinstance(project_aliases, (set, frozenset, list, tuple)):
        aliases = {str(item) for item in project_aliases if _text(item)}
        return first in aliases and second in aliases
    return False


def _review_group_key(span: Mapping,
                      project_aliases: object = None) -> tuple | None:
    project = _project_group_id(
        _span_project(span), project_aliases)
    slice_id = _text(span.get("slice_id"))
    wp_id = _text(span.get("wp_id"))
    if project is None or slice_id is None or wp_id is None:
        return None
    return (project, slice_id, wp_id)


def _mark_flows_truncated(diagnostics: dict | None) -> None:
    if isinstance(diagnostics, dict):
        diagnostics["flows_truncated"] = True
        diagnostics["causal_flows_truncated"] = True


def _derive_review_flows(spans: list[dict],
                         limit: int = _CAUSAL_FLOW_LIMIT,
                         project_aliases: object = None, *,
                         fail_on_flow_limit: bool = False,
                         diagnostics: dict | None = None,
                         stats: dict | None = None,
                         exclude_keys: set | None = None) -> list[dict]:
    budget = max(0, int(limit))
    audits: dict[tuple, list] = {}
    for span in spans:
        if not _is_audit_span(span):
            continue
        key = _review_group_key(span, project_aliases)
        if key is not None:
            audits.setdefault(key, []).append(span)
    if not audits:
        return []
    indexed = {}
    for key, items in audits.items():
        ordered = sorted(items, key=lambda item: (
            _span_ts(item), str(item.get("span_id"))))
        indexed[key] = ([_span_ts(item) for item in ordered], ordered)
    flows = []
    total_available = 0
    for span in spans:
        if not _is_review_source_exec_span(span):
            continue
        key = _review_group_key(span, project_aliases)
        group = indexed.get(key) if key is not None else None
        if group is None:
            continue
        times, ordered = group
        start = bisect_left(times, _span_ts(span))
        for audit in ordered[start:]:
            key = (f"review:{span['span_id']}:{audit['span_id']}", "reviews",
                   span["span_id"], audit["span_id"], "trace_reviews")
            if exclude_keys and key in exclude_keys:
                continue
            total_available += 1
            if len(flows) >= budget:
                if fail_on_flow_limit:
                    raise TraceTimelineError("trace_export_too_large")
                _mark_flows_truncated(diagnostics)
                continue
            flows.append(_flow(*key))
    if stats is not None:
        stats["total"] = stats.get("total", 0) + total_available
    return flows


def _plan_root_infos(spans: list[dict]) -> list[dict]:
    infos = []
    for span in spans:
        if span.get("source_kind") != "plan_review":
            continue
        raw = span.get("raw_detail")
        if not isinstance(raw, Mapping) or not raw.get("is_plan_root"):
            continue
        plan_id = (
            _text(raw.get("plan_id"))
            or _text(span.get("plan_id"))
            or _text(span.get("source_record_id"))
        )
        digests = raw.get("plan_match_digests")
        if not isinstance(digests, (list, tuple)):
            digests = [raw.get("plan_sha256"), span.get("plan_anchor_digest")]
        digest_set = set()
        for value in digests:
            text = _text(value)
            if text:
                digest_set.add(text)
        anchor_digest = _text(span.get("plan_anchor_digest"))
        if anchor_digest:
            digest_set.add(anchor_digest)
        finalized = raw.get("finalized_at")
        finalized_at = (
            float(finalized)
            if _number(finalized) and float(finalized) >= 0 else None
        )
        infos.append({
            "span_id": str(span["span_id"]),
            "plan_id": plan_id,
            "project_id": _span_project(span),
            "finalized_at": finalized_at,
            "eligible": (
                bool(raw.get("trigger_eligible")) and finalized_at is not None
            ),
            "digests": digest_set,
            "evidence_version": (
                _text(raw.get("plan_sha256")) or "plan_trigger"
            ),
        })
    return infos


def _binding_conflict(plan_id: str, digest: str, versions: object) -> bool:
    if not plan_id or not digest or not isinstance(versions, Mapping):
        return False
    candidates = versions.get(plan_id)
    if candidates:
        return digest not in set(candidates)
    for other_id, other_values in versions.items():
        if other_id == plan_id:
            continue
        if digest in set(other_values or ()):
            return True
    return False


def _record_binding_conflict(diagnostics: dict, span_id: str) -> None:
    if not isinstance(diagnostics, dict):
        return
    diag = diagnostics.get("plan_cross_review")
    if not isinstance(diag, dict):
        diag = _empty_diag()
        diagnostics["plan_cross_review"] = diag
    warnings = diag.get("warnings")
    if not isinstance(warnings, list):
        warnings = []
        diag["warnings"] = warnings
    if "plan_binding_conflict" not in warnings:
        warnings.append("plan_binding_conflict")
    conflicts = diag.get("flow_binding_conflicts")
    if not isinstance(conflicts, list):
        conflicts = []
        diag["flow_binding_conflicts"] = conflicts
    if span_id and span_id not in conflicts:
        conflicts.append(span_id)


def _derive_trigger_flows(spans: list[dict], plan_meta: object,
                          diagnostics: dict,
                          project_aliases: object = None, *,
                          limit: int = _CAUSAL_FLOW_LIMIT,
                          fail_on_flow_limit: bool = False,
                          stats: dict | None = None,
                          exclude_keys: set | None = None) -> list[dict]:
    budget = max(0, int(limit))
    plan_infos = _plan_root_infos(spans)
    if not plan_infos:
        return []
    meta = plan_meta if isinstance(plan_meta, Mapping) else {}
    complete_scan = bool(meta.get("complete_scan", True))
    conflicting = set(meta.get("conflicting_plan_ids") or [])
    versions = meta.get("versions_by_plan_id")
    flows = []
    total_available = 0
    for span in spans:
        if not _is_exec_span(span):
            continue
        plan_id = _text(span.get("plan_id"))
        digest = _text(span.get("plan_anchor_digest"))
        if plan_id is None and digest is None:
            continue
        if (plan_id is not None and digest is not None
                and _binding_conflict(plan_id, digest, versions)):
            _record_binding_conflict(diagnostics, str(span.get("span_id")))
            continue
        project = _span_project(span)
        if project is None:
            continue
        exec_ts = _span_ts(span)
        for info in plan_infos:
            if not _same_project(
                    info["project_id"], project, project_aliases):
                continue
            if not info["eligible"]:
                continue
            if info["plan_id"] is None or info["finalized_at"] is None:
                continue
            if exec_ts < info["finalized_at"] * 1000.0:
                continue
            if plan_id is not None and plan_id != info["plan_id"]:
                continue
            if digest is not None and digest not in info["digests"]:
                continue
            if ((not complete_scan or info["plan_id"] in conflicting)
                    and digest is None):
                continue
            key = (f"trigger:{info['span_id']}:{span['span_id']}", "triggers",
                   info["span_id"], span["span_id"],
                   info["evidence_version"] or "plan_trigger")
            if exclude_keys and key in exclude_keys:
                continue
            total_available += 1
            if len(flows) >= budget:
                if fail_on_flow_limit:
                    raise TraceTimelineError("trace_export_too_large")
                _mark_flows_truncated(diagnostics)
                if stats is None:
                    return flows
                continue
            flows.append(_flow(*key))
    if stats is not None:
        stats["total"] = stats.get("total", 0) + total_available
    return flows


def _derive_causal_flows(
    spans: list[dict],
    plan_meta: object,
    diagnostics: dict,
    project_aliases: object = None,
    *,
    limit: int = MAX_EXPORT_FLOWS,
    fail_on_flow_limit: bool = False,
    stats: dict | None = None,
    exclude_keys: set | None = None,
) -> list[dict]:
    budget = max(0, int(limit))
    review_stats: dict = {}
    trigger_stats: dict = {}
    review_flows = _derive_review_flows(
        spans, limit=budget, project_aliases=project_aliases,
        fail_on_flow_limit=fail_on_flow_limit, diagnostics=diagnostics,
        stats=review_stats, exclude_keys=exclude_keys)
    remaining = max(0, budget - len(review_flows))
    trigger_flows = _derive_trigger_flows(
        spans, plan_meta, diagnostics, project_aliases,
        limit=remaining, fail_on_flow_limit=fail_on_flow_limit,
        stats=trigger_stats, exclude_keys=exclude_keys)
    if stats is not None:
        stats["total"] = (
            review_stats.get("total", 0) + trigger_stats.get("total", 0))
    return _sort_flows(review_flows + trigger_flows)


def _has_temporal_span(span: Mapping) -> bool:
    ts_ms = span.get("ts_ms")
    finished = span.get("finished_ts_ms")
    duration = span.get("duration_ms")
    if _number(ts_ms) and float(ts_ms) > 0:
        return True
    if _number(finished) and float(finished) > 0:
        return True
    return _number(duration) and float(duration) > 0


def _completed_ts_ms(span: Mapping) -> float:
    finished = span.get("finished_ts_ms")
    if _number(finished) and float(finished) > 0:
        return float(finished)
    ts_ms = span.get("ts_ms")
    ts_value = float(ts_ms) if _number(ts_ms) else 0.0
    duration = span.get("duration_ms")
    duration_value = float(duration) if _number(duration) else 0.0
    return ts_value + duration_value


def _latest_span_sort_key(span: Mapping) -> tuple:
    temporal = _has_temporal_span(span)
    return (
        0 if temporal else 1,
        -_completed_ts_ms(span) if temporal else 0.0,
        span_sort_key(span),
    )


def _source_revisions(spans: list[dict], markers: list[dict]) -> dict:
    revisions = {}
    for source_kind in sorted(TRACE_SOURCE_KINDS):
        kind_spans = [
            span for span in spans if span["source_kind"] == source_kind
        ]
        kind_markers = [
            marker for marker in markers
            if marker.get("source_kind") == source_kind
        ]
        revisions[source_kind] = _canonical_digest({
            "spans": kind_spans,
            "markers": kind_markers,
        })
    return revisions


def _pagination_limit(limit: object) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return 50
    return max(1, value)


def _normalize_in_flight(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _timeline_project_aliases(context: Mapping) -> set[str]:
    requested = _text(context.get("project_id"))
    if requested is None:
        return set()
    aliases = {requested}
    root = Path(context.get("project_root") or ".")
    if requested == root.name:
        canonical = resolve_telemetry_project_id(root)
        if canonical:
            aliases.add(canonical)
    return aliases


def _semantic_target_completion_ms(record: Mapping) -> float:
    ts = _record_ts_ms(record)
    value = float(ts) if _number(ts) else 0.0
    duration = record.get("duration_ms")
    if _number(duration) and float(duration) > 0:
        value += float(duration)
    return value


def _recent_semantic_target_records(records: object, limit: int) -> list:
    pairs = [
        (index, record) for index, record in enumerate(records or ())
        if isinstance(record, Mapping)
    ]
    pairs.sort(
        key=lambda item: (_semantic_target_completion_ms(item[1]), item[0]),
        reverse=True)
    return [record for _index, record in pairs[:limit]]


def _semantic_catalog_targets(context: Mapping) -> tuple[set, set, set]:
    """Collect high-priority target ids only from recent active spans."""
    dispatch_ids: set[str] = set()
    plan_ids: set[str] = set()
    slice_ids: set[str] = set()
    try:
        snapshot = read_dispatch_telemetry_records(
            context["project_root"], project_id=context["project_id"],
            include_watched_exec=True,
            project_id_aliases=_dispatch_project_aliases(context))
        recent = _recent_semantic_target_records(
            snapshot.get("records") or (),
            _SEMANTIC_RECENT_TARGET_LIMIT)
        for record in recent:
            dispatch_id = _text(record.get("dispatch_id"))
            if dispatch_id:
                dispatch_ids.add(dispatch_id)
            for key in ("slice_id", "plan_id"):
                value = _text(record.get(key))
                if value:
                    (slice_ids if key == "slice_id" else plan_ids).add(value)
    except (OSError, ValueError, RuntimeError):
        pass
    return dispatch_ids, plan_ids, slice_ids


def _timeline_context(project_root, project_id: str, actor_role: str,
                      actor_family: str | None, actor_seat: str | None,
                      effective_config, session_ledger_path, plan_ledger_path,
                      topology, normalized_filter: list[str] | None,
                      in_flight_attempts: int = 0,
                      global_config_path=None) -> dict:
    context = {
        "project_root": Path(project_root),
        "project_id": project_id,
        "actor_role": actor_role,
        "actor_family": actor_family,
        "actor_seat": actor_seat,
        "effective_config": effective_config,
        "session_ledger_path": session_ledger_path,
        "plan_ledger_path": plan_ledger_path,
        "topology": topology,
        "source_filter": normalized_filter,
        "in_flight_attempts": _normalize_in_flight(in_flight_attempts),
        "global_config_path": global_config_path,
    }
    targets = _semantic_catalog_targets(context)
    context["semantic_catalog"] = _load_semantic_work_package_catalog(
        context["project_root"],
        target_dispatch_ids=targets[0],
        target_plan_ids=targets[1],
        target_slice_ids=targets[2])
    return context


def _sort_spans_for_order(spans: list[dict], order: str) -> list[dict]:
    if order == "latest":
        return sorted(spans, key=_latest_span_sort_key)
    return sorted(spans, key=span_sort_key)


def _filter_flows_for_page(flows: list[dict], page: list[dict]) -> list[dict]:
    page_ids = {str(span.get("span_id")) for span in page}
    return [
        flow for flow in flows
        if str(flow.get("from_endpoint_id")) in page_ids
        and str(flow.get("to_endpoint_id")) in page_ids
    ]


def _build_filter_digest(actor_role: str, actor_family: str | None,
                         actor_seat: str | None,
                         normalized_filter: list[str] | None,
                         order: str) -> str:
    payload = {
        "actor_role": actor_role,
        "actor_family": actor_family,
        "actor_seat": actor_seat,
        "source_filter": normalized_filter,
    }
    if order != "asc":
        payload["order"] = order
    return _canonical_digest(payload)


def _trace_all_span_id_map(spans: list[dict]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for span in spans:
        raw = _text(span.get("span_id"))
        if not raw:
            continue
        if span.get("source_kind") == "plan_review" and raw.startswith("plan:"):
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
            mapping[raw] = f"plan-v:{digest}"
        else:
            mapping[raw] = raw
    return mapping


def _trace_cross_page_flows(
    flows: list[dict], ordered_spans: list[dict], page: list[dict],
) -> list[dict]:
    visible_ids = {
        str(span.get("span_id")) for span in ordered_spans
        if span.get("span_id")
    }
    page_ids = {
        str(span.get("span_id")) for span in page if span.get("span_id")
    }
    out: list[dict] = []
    for flow in flows:
        src = str(flow.get("from_endpoint_id"))
        dst = str(flow.get("to_endpoint_id"))
        if src not in visible_ids or dst not in visible_ids:
            continue
        src_in = src in page_ids
        dst_in = dst in page_ids
        if src_in == dst_in:
            continue
        item = dict(flow)
        item["from_in_page"] = src_in
        item["to_in_page"] = dst_in
        out.append(item)
    return out


def _collect_full_trace_projection(
    project_root, *, project_id: str, actor_role: str,
    actor_family: str | None = None,
    actor_seat: str | None = None,
    effective_config=None,
    session_ledger_path=None,
    plan_ledger_path=None,
    topology=None,
    normalized_filter: list[str] | None = None,
    in_flight_attempts: int = 0,
    registry: TraceLaneRegistry | None = None,
    order: str = "asc",
    max_spans: int | None = None,
    max_flows: int = MAX_EXPORT_FLOWS,
    fail_on_flow_limit: bool = False,
    global_config_path=None,
) -> dict:
    registry = registry if registry is not None else default_trace_lane_registry()
    active_plugins = _active_plugins(registry.list_plugins(), normalized_filter)
    context = _timeline_context(
        project_root, project_id, actor_role, actor_family,
        actor_seat, effective_config, session_ledger_path, plan_ledger_path,
        topology, normalized_filter, in_flight_attempts,
        global_config_path=global_config_path)
    collected = _collect_plugins(
        registry, active_plugins, context,
        max_flows=max_flows, fail_on_flow_limit=fail_on_flow_limit)
    tracks = _dedupe_tracks(collected["tracks"])
    spans = _dedupe_spans(collected["spans"])
    if max_spans is not None and len(spans) > max_spans:
        raise TraceTimelineError("trace_export_too_large")
    diagnostics = collected["diagnostics"]
    plan_meta = (collected.get("meta") or {}).get("plan_ledger") or {}
    project_aliases = _timeline_project_aliases(context)
    plugin_flows = collected["flows"]
    plugin_total_available = collected["plugin_total_available"]
    if plugin_total_available > max_flows:
        if fail_on_flow_limit:
            raise TraceTimelineError("trace_export_too_large")
        _mark_flows_truncated(diagnostics)
        remaining_budget = 0
    else:
        remaining_budget = max(0, max_flows - plugin_total_available)
    causal_stats: dict = {}
    causal_flows = _derive_causal_flows(
        spans, plan_meta, diagnostics, project_aliases,
        limit=remaining_budget, fail_on_flow_limit=fail_on_flow_limit,
        stats=causal_stats, exclude_keys=collected["plugin_flow_keys"])
    total_available_flows = plugin_total_available + causal_stats.get(
        "total", len(causal_flows))
    flows = _sort_flows(plugin_flows + causal_flows)
    markers = _sort_markers(collected["markers"])
    source_revisions = _source_revisions(spans, markers)
    projection_revision = _canonical_digest({
        "schema": TRACE_TIMELINE_SCHEMA,
        "project_id": project_id,
        "tracks": tracks,
        "spans": spans,
        "flows": flows,
        "markers": markers,
        "diagnostics": diagnostics,
    })
    filter_digest = _build_filter_digest(
        actor_role, actor_family, actor_seat, normalized_filter, order)
    ordered_spans = _sort_spans_for_order(spans, order)
    return {
        "tracks": tracks,
        "spans": spans,
        "ordered_spans": ordered_spans,
        "flows": flows,
        "total_available_flows": total_available_flows,
        "markers": markers,
        "diagnostics": diagnostics,
        "source_revisions": source_revisions,
        "projection_revision": projection_revision,
        "filter_digest": filter_digest,
    }


def _trace_request_params(
    project_id: object, actor_role: object, order: object,
) -> tuple[str, str]:
    normalized_project_id = _text(project_id)
    if normalized_project_id is None:
        raise TraceTimelineError("invalid_project_id")
    if order not in ("asc", "latest"):
        raise TraceTimelineError("invalid_trace_order")
    role = actor_role if isinstance(actor_role, str) and actor_role else "operator"
    return normalized_project_id, role


def build_trace_timeline(project_root, *, project_id: str,
                         actor_role: str = "operator",
                         actor_family: str | None = None,
                         actor_seat: str | None = None,
                         effective_config=None,
                         session_ledger_path=None,
                         plan_ledger_path=None,
                         topology=None,
                         source_filter=None,
                         limit: int = 50,
                         cursor: str | None = None,
                         in_flight_attempts: int = 0,
                         registry: TraceLaneRegistry | None = None,
                         order: str = "asc",
                         global_config_path=None) -> dict:
    """Collect, normalize, paginate and optionally redact a trace timeline."""
    normalized_project_id, actor_role = _trace_request_params(
        project_id, actor_role, order)
    normalized_filter = _normalize_source_filter(source_filter)
    projection = _collect_full_trace_projection(
        project_root, project_id=normalized_project_id, actor_role=actor_role,
        actor_family=actor_family, actor_seat=actor_seat,
        effective_config=effective_config, session_ledger_path=session_ledger_path,
        plan_ledger_path=plan_ledger_path, topology=topology,
        normalized_filter=normalized_filter, in_flight_attempts=in_flight_attempts,
        registry=registry, order=order, max_flows=MAX_EXPORT_FLOWS,
        fail_on_flow_limit=False, global_config_path=global_config_path)
    tracks = projection["tracks"]
    spans = projection["spans"]
    flows = projection["flows"]
    markers = projection["markers"]
    diagnostics = projection["diagnostics"]
    source_revisions = projection["source_revisions"]
    projection_revision = projection["projection_revision"]
    filter_digest = projection["filter_digest"]
    cursor_state = decode_trace_cursor(
        cursor,
        expected_project_id=normalized_project_id,
        expected_filter_digest=filter_digest,
        expected_projection_revision=projection_revision,
        expected_source_revisions=source_revisions,
    )
    page_limit = _pagination_limit(limit)
    offset = cursor_state["offset"]
    ordered_spans = projection["ordered_spans"]
    total = len(ordered_spans)
    page = ordered_spans[offset:offset + page_limit]
    page_flows = _filter_flows_for_page(flows, page)
    cross_page_flows = _trace_cross_page_flows(flows, ordered_spans, page)
    next_offset = offset + len(page)
    next_cursor = (
        encode_trace_cursor(
            project_id=normalized_project_id,
            filter_digest=filter_digest,
            projection_revision=projection_revision,
            source_revisions=source_revisions,
            offset=next_offset,
        )
        if next_offset < total and page else None
    )
    payload = {
        "schema": TRACE_TIMELINE_SCHEMA,
        "project_id": normalized_project_id,
        "projection_revision": projection_revision,
        "source_revisions": source_revisions,
        "filter_digest": filter_digest,
        "tracks": tracks,
        "spans": page,
        "flows": page_flows,
        "cross_page_flows": cross_page_flows,
        "markers": markers,
        "pagination": {
            "limit": page_limit,
            "offset": offset,
            "total": total,
            "total_flows": projection["total_available_flows"],
            "cross_page_flow_count": len(cross_page_flows),
            "next_cursor": next_cursor,
            "drifted": cursor_state["drifted"],
            "drift_reason": cursor_state["drift_reason"],
        },
        "diagnostics": diagnostics,
    }
    if actor_role == "viewer":
        all_span_id_map = _trace_all_span_id_map(ordered_spans)
        return redact_trace_timeline_for_viewer(
            payload, all_span_id_map=all_span_id_map)
    return payload


def build_trace_timeline_export(
    project_root, *, project_id: str,
    actor_role: str = "operator",
    actor_family: str | None = None,
    actor_seat: str | None = None,
    effective_config=None,
    session_ledger_path=None,
    plan_ledger_path=None,
    topology=None,
    source_filter=None,
    in_flight_attempts: int = 0,
    registry: TraceLaneRegistry | None = None,
    order: str = "asc",
    max_export_spans: int = MAX_EXPORT_SPANS,
    max_export_flows: int = MAX_EXPORT_FLOWS,
    global_config_path=None,
) -> dict:
    """Build a complete export projection enforcing span, flow and byte limits."""
    normalized_project_id, actor_role = _trace_request_params(
        project_id, actor_role, order)
    normalized_filter = _normalize_source_filter(source_filter)
    projection = _collect_full_trace_projection(
        project_root, project_id=normalized_project_id, actor_role=actor_role,
        actor_family=actor_family, actor_seat=actor_seat,
        effective_config=effective_config, session_ledger_path=session_ledger_path,
        plan_ledger_path=plan_ledger_path, topology=topology,
        normalized_filter=normalized_filter, in_flight_attempts=in_flight_attempts,
        registry=registry, order=order, max_spans=max_export_spans,
        max_flows=max_export_flows, fail_on_flow_limit=True,
        global_config_path=global_config_path)
    ordered_spans = projection["ordered_spans"]
    flows = projection["flows"]
    total = len(ordered_spans)
    payload = {
        "schema": TRACE_TIMELINE_SCHEMA,
        "project_id": normalized_project_id,
        "projection_revision": projection["projection_revision"],
        "source_revisions": projection["source_revisions"],
        "filter_digest": projection["filter_digest"],
        "tracks": projection["tracks"],
        "spans": ordered_spans,
        "flows": flows,
        "cross_page_flows": [],
        "markers": projection["markers"],
        "pagination": {
            "limit": total,
            "offset": 0,
            "total": total,
            "total_flows": projection["total_available_flows"],
            "cross_page_flow_count": 0,
            "next_cursor": None,
            "drifted": False,
            "drift_reason": None,
        },
        "diagnostics": projection["diagnostics"],
    }
    if actor_role == "viewer":
        all_span_id_map = _trace_all_span_id_map(ordered_spans)
        return redact_trace_timeline_for_viewer(
            payload, all_span_id_map=all_span_id_map)
    return payload
