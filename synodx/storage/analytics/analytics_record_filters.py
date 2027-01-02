"""Analytics telemetry schema constants, record filters, and hooks contract (Layer 3)."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from synodx.runtime.paths import resolve_git_common_dir, resolve_project_runtime_dir


@dataclass(frozen=True)
class _AnalyticsHooks:
    """Read-only call-time hooks supplied by the dispatch analytics facade."""

    locked_file: Callable[..., Any]
    resolve_local_pricing_context: Callable[..., Any]
    load_slice_pricing_context: Callable[..., Any]
    resolve_telemetry_project_id: Callable[..., Any]
    load_dispatch_telemetry: Callable[..., Any]
    get_task_turn: Callable[..., Any] | None


DISPATCH_TELEMETRY_SCHEMA = "dispatch-telemetry-record/1"
DISPATCH_ANALYTICS_SCHEMA = "dispatch-analytics-summary/1"
_TELEMETRY_FILENAME = "dispatch-telemetry.jsonl"
_UNSET = object()


def resolve_dispatch_telemetry_path(
    project_root: str | Path,
    *,
    state_dir: str | Path | None = None,
    telemetry_path: str | Path | None = None,
) -> Path:
    """Resolve the JSONL telemetry file path following project state-dir conventions."""
    if telemetry_path is not None:
        return Path(telemetry_path)
    if state_dir is not None:
        return Path(state_dir) / _TELEMETRY_FILENAME
    base = resolve_project_runtime_dir(project_root)
    return base / _TELEMETRY_FILENAME


def _require_non_empty_str(value: object, field: str) -> str:
    text = str(value).strip() if value is not None else ""
    if not text:
        raise ValueError(f"{field} must be a non-empty string")
    return text


def _optional_non_negative_num(value: object, field: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a non-negative finite number")
    num = float(value)
    if math.isnan(num) or math.isinf(num) or num < 0:
        raise ValueError(f"{field} must be a non-negative finite number")
    return num


def _optional_non_negative_ms(value: object, field: str) -> int | float | None:
    num = _optional_non_negative_num(value, field)
    if num is None:
        return None
    return int(num) if num.is_integer() else num


RECORD_SOURCE_KINDS = ("cli_dispatch", "mobile_turn", "watched_exec")
FILTER_SOURCE_KINDS = ("all", "cli_dispatch", "mobile_turn", "watched_exec")
_RECORD_SOURCE_KINDS = RECORD_SOURCE_KINDS
_FILTER_SOURCE_KINDS = FILTER_SOURCE_KINDS
_CANCELLED_STATES = ("cancelled", "canceled")
_CANCELLED_ERROR_CODES = ("cancelled", "canceled", "turn_cancel_requested")
_SUCCESS_STATES = frozenset({"ok", "succeeded", "completed", "success"})
_FAILURE_STATES = frozenset({
    "failed", "error", "timed_out", "timeout", "blocked", "semantic_error",
    "launch_error", "io_error", "verdict_parse_error", "interrupted",
    "interrupted_on_restart", "observed_model_mismatch",
})
_PENDING_STATES = frozenset({
    "queued", "pending", "awaiting_approval", "waiting_approval",
    "pending_approval", "paused", "paused_deferred", "waiting", "deferred",
})
_ACTIVE_STATES = frozenset({"running", "in_progress", "executing", "active", "started"})
_PENDING_ERROR_CODES = frozenset({
    "pool_capacity_waiting", "awaiting_approval", "paused_deferred", "queued",
})


def _validate_record_source_kind(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in _RECORD_SOURCE_KINDS:
        raise ValueError(
            "source_kind must be None, cli_dispatch, mobile_turn, or watched_exec")
    return value


def _validate_source_filter(value: object) -> str:
    if not isinstance(value, str) or value not in _FILTER_SOURCE_KINDS:
        raise ValueError(
            "source_kind must be all, cli_dispatch, mobile_turn, or watched_exec")
    return value


def _record_source_kind(record: Mapping) -> str:
    return record.get("source_kind") or "cli_dispatch"


def _record_is_cancelled(record: Mapping) -> bool:
    if bool(record.get("cancelled")):
        return True
    state = str(record.get("semantic_state") or "").strip().lower()
    if state in _CANCELLED_STATES:
        return True
    code = str(record.get("error_code") or "").strip().lower()
    return code in _CANCELLED_ERROR_CODES


def _normalize_project_ids(project_id, project_id_aliases) -> set[str]:
    allowed: set[str] = set()
    candidates = [project_id]
    if project_id_aliases:
        candidates.extend(project_id_aliases)
    for raw in candidates:
        if raw is None:
            continue
        text = str(raw).strip()
        if text:
            allowed.add(text)
    return allowed


def _source_kind_allowed(
    kind: str, source_kind: str, include_watched_exec: bool, excluded: set[str],
) -> bool:
    if (source_kind != "watched_exec" and not include_watched_exec
            and kind == "watched_exec"):
        return False
    return kind not in excluded


def _normalize_excluded_kinds(exclude_source_kinds: Sequence[str] | None) -> set[str]:
    return {str(item).strip() for item in (exclude_source_kinds or ())
            if str(item).strip()}


def _filter_source_records(
    records: Sequence[Mapping], source_kind: str, include_watched_exec: bool,
    exclude_source_kinds: Sequence[str] | None,
) -> list[Mapping]:
    excluded = _normalize_excluded_kinds(exclude_source_kinds)
    return [
        item for item in records
        if _source_kind_allowed(_record_source_kind(item), source_kind,
                                include_watched_exec, excluded)
    ]


def _record_project_matches(item: Mapping, allowed: set[str]) -> bool:
    if not allowed:
        return True
    raw_pid = item.get("project_id")
    if not isinstance(raw_pid, str) or not raw_pid.strip():
        return True
    return raw_pid.strip() in allowed


def resolve_telemetry_project_id(
    project_root: str | Path, *, config_view: Mapping | None = None,
) -> str | None:
    """Resolve one canonical project identity shared by all telemetry consumers."""
    view = config_view
    if view is None:
        try:
            from synodx.policy.config.layered_config_manager import load_effective_config
            view = load_effective_config(Path(project_root))
        except Exception:
            view = None
    effective = view.get("effective") if isinstance(view, Mapping) else None
    provenance = view.get("provenance") if isinstance(view, Mapping) else None
    provenance = provenance if isinstance(provenance, Mapping) else {}
    pid_prov = provenance.get("project_id")
    layer = (pid_prov.get("layer") if isinstance(pid_prov, Mapping)
             else (pid_prov if isinstance(pid_prov, str) else None))
    if layer in ("project", "global") and isinstance(effective, Mapping):
        raw = effective.get("project_id")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    common = resolve_git_common_dir(project_root)
    if common is not None and common.parent.name:
        return common.parent.name
    try:
        name = Path(project_root).resolve().name
    except OSError:
        name = Path(project_root).name
    return name or None


def _record_matches_filter(
    record: Mapping, source_kind: str, slice_id: str | None,
    task_id: str | None = None,
) -> bool:
    if source_kind != "all" and _record_source_kind(record) != source_kind:
        return False
    if slice_id is not None and record.get("slice_id") != slice_id:
        return False
    if task_id is not None and record.get("task_id") != task_id:
        return False
    return True
