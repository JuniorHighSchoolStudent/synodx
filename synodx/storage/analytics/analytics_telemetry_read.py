"""Read-only dispatch telemetry JSONL loaders and diagnostics (Layer 3)."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.storage.analytics.analytics_record_filters import _filter_source_records, _normalize_excluded_kinds, _normalize_project_ids, _record_matches_filter, _record_project_matches, _record_source_kind, _source_kind_allowed, _validate_source_filter, resolve_dispatch_telemetry_path


def _telemetry_cutoff(now_ts, window_days, since_ts) -> int | None:
    if since_ts is not None:
        return int(since_ts)
    if window_days is None or window_days <= 0:
        return None
    stamp = int(time.time()) if now_ts is None else int(now_ts)
    return stamp - int(window_days * 86400)


def load_dispatch_telemetry(
    project_root: str | Path, *,
    window_days: int | float | None = None,
    now_ts: int | float | None = None,
    state_dir: str | Path | None = None,
    telemetry_path: str | Path | None = None,
    since_ts: int | None = None,
    slice_id: str | None = None,
    task_id: str | None = None,
    source_kind: str = "all",
    include_watched_exec: bool = False,
    exclude_source_kinds: Sequence[str] | None = None,
    project_id: str | None = None,
    project_id_aliases: Sequence[str] | None = None,
) -> tuple[list[dict], int]:
    """Load JSONL telemetry records, skipping corrupt lines and applying time/filter cutoffs."""
    _validate_source_filter(source_kind)
    allowed_pids = _normalize_project_ids(project_id, project_id_aliases)
    excluded_kinds = _normalize_excluded_kinds(exclude_source_kinds)
    path = resolve_dispatch_telemetry_path(
        project_root, state_dir=state_dir, telemetry_path=telemetry_path
    )
    if not path.is_file():
        return [], 0
    cutoff = _telemetry_cutoff(now_ts, window_days, since_ts)
    records: list[dict] = []
    corrupt_lines = 0
    with path.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                item = json.loads(stripped)
            except json.JSONDecodeError:
                corrupt_lines += 1
                continue
            if not isinstance(item, dict):
                corrupt_lines += 1
                continue
            if cutoff is not None and int(item.get("ts", 0)) < cutoff:
                continue
            if not _record_matches_filter(item, source_kind, slice_id, task_id=task_id):
                continue
            if not _source_kind_allowed(_record_source_kind(item), source_kind,
                                         include_watched_exec, excluded_kinds):
                continue
            if not _record_project_matches(item, allowed_pids):
                continue
            records.append(item)
    return records, corrupt_lines


def _empty_telemetry_diagnostics() -> dict:
    return {"corrupt": 0, "unreadable": 0, "unlinked": 0, "total_lines": 0}


def _read_telemetry_text(path: Path, diagnostics: dict) -> str | None:
    if not path.exists():
        return None
    if not path.is_file():
        diagnostics["unreadable"] += 1
        return None
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        diagnostics["unreadable"] += 1
        return None


def _parse_telemetry_records(text: str, diagnostics: dict) -> list[dict]:
    records: list[dict] = []
    for raw_line in text.splitlines():
        diagnostics["total_lines"] += 1
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except json.JSONDecodeError:
            diagnostics["corrupt"] += 1
            continue
        if not isinstance(item, dict):
            diagnostics["corrupt"] += 1
            continue
        records.append(item)
    return records


def _filter_telemetry_records(
    records: list[dict], project_id, diagnostics: dict,
    project_id_aliases: Sequence[str] | None = None,
) -> list[dict]:
    allowed = _normalize_project_ids(project_id, project_id_aliases)
    filtered: list[dict] = []
    for item in records:
        raw_pid = item.get("project_id")
        if not isinstance(raw_pid, str) or not raw_pid.strip():
            row = dict(item)
            row["unlinked"] = True
            diagnostics["unlinked"] += 1
            filtered.append(row)
            continue
        if allowed and raw_pid.strip() not in allowed:
            continue
        filtered.append(item)
    return filtered


def read_dispatch_telemetry_records(
    project_root: str | Path, *,
    project_id: str | None = None,
    state_dir: str | Path | None = None,
    telemetry_path: str | Path | None = None,
    limit: int | None = None,
    include_watched_exec: bool = False,
    exclude_source_kinds: Sequence[str] | None = None,
    project_id_aliases: Sequence[str] | None = None,
) -> dict:
    """Read-only JSONL telemetry snapshot with honest corruption and project diagnostics."""
    path = resolve_dispatch_telemetry_path(
        project_root, state_dir=state_dir, telemetry_path=telemetry_path
    )
    diagnostics = _empty_telemetry_diagnostics()
    text = _read_telemetry_text(path, diagnostics)
    if text is None:
        return {"records": [], "diagnostics": diagnostics}
    parsed = _parse_telemetry_records(text, diagnostics)
    selected = _filter_source_records(
        parsed, "all", include_watched_exec, exclude_source_kinds)
    filtered = _filter_telemetry_records(
        selected, project_id, diagnostics, project_id_aliases=project_id_aliases)
    if limit is not None:
        filtered = filtered[:max(0, int(limit))]
    return {"records": filtered, "diagnostics": diagnostics}
