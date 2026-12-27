"""Extracted submodule ``trace_mobile_session_collector`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from synodx.orchestration.mobile.mobile_task_turn_store import resolve_turn_store_dir
from synodx.storage.ledgers.store_session_thread_ledger import (
    SessionThreadLedgerCorruptError,
    load_session_ledger,
)
from synodx.policy.trace.trace_unified_helpers import _seconds_to_ms, _text

from synodx.telemetry.trace.trace_lane_constants import (
    _SESSION_STATUS_FIELDS,
    _SESSION_STATUS_TOKENS,
    _empty_diag,
    _flow,
    _marker,
    _plugin_diag_key,
    _track,
)
from synodx.telemetry.trace.trace_dispatch_collector import (
    _mobile_attempt_entries,
    _mobile_attempt_status,
    _mobile_attempt_times,
    _trace_load_pricing_context,
)
from synodx.telemetry.trace.trace_mobile_usage import (
    _mobile_normalized_attempt_usage,
    _mobile_span,
    _mobile_turn_summary,
)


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
