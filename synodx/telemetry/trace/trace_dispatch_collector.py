"""Extracted submodule ``trace_dispatch_collector`` from ``trace_lane_registry.py``."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from synodx.storage.analytics import dispatch_analytics as _dispatch_analytics
from synodx.policy.routing.cost_quota_policy import resolve_effective_record_cost
from synodx.storage.analytics.dispatch_analytics import (
    read_dispatch_telemetry_records,
    resolve_telemetry_project_id,
)
from synodx.policy.trace.trace_timeline_contract import TRACE_SPAN_STATUSES
from synodx.policy.trace.trace_unified_helpers import (
    _duration_value,
    _number,
    _optional_valid_ms,
    _text,
)

from synodx.telemetry.trace.trace_lane_constants import (
    _DISPATCH_TRACK_ORDER,
    _MOBILE_STATUS,
    _apply_advisory_span_fields,
    _binding_metadata,
    _dispatch_identity,
    _dispatch_scheduling,
    _dispatch_status,
    _dispatch_track,
    _plugin_diag,
    _plugin_diag_key,
    _track,
)
from synodx.telemetry.trace.trace_semantic_titles import _enrich_span_semantics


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
            from synodx.policy.config.layered_config_manager import load_effective_config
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
            from synodx.policy.routing.cost_quota_policy import load_public_prior
            prior = load_public_prior(
                Path(root), eff.get("public_prior_path"),
                allowed_import_roots=eff.get("allowed_import_roots") or ())
            if isinstance(prior, Mapping):
                public_prior = prior
        except Exception:
            public_prior = None
    allow_prior = bool(ctx.get("allow_prior_fallback")) if isinstance(ctx, Mapping) else False
    return table, public_prior, allow_prior
