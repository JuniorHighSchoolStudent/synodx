"""Layer 3: Append-only per-run_id primary trace event store (independent of 512-ring cursor)."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from synodx.policy.trace.trace_event_contract import (
    TraceEventContractError,
    validate_trace_event,
)
from synodx.runtime.paths import reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import atomic_write_json, locked_file

TRACE_EVENTS_META_SCHEMA = "trace-events-meta/1"
_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class TraceEventStoreError(RuntimeError):
    """Fail-closed L3 trace event storage error."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = str(code)
        super().__init__(message or self.code)


def _validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not _SAFE_RUN_ID_RE.fullmatch(run_id) or ".." in run_id:
        raise TraceEventStoreError("invalid_trace_run_id", f"Invalid run_id: {run_id!r}")
    return run_id


def trace_events_dir(project_root: Path | str) -> Path:
    root = Path(project_root).resolve()
    directory = resolve_project_runtime_dir(root) / "trace-events"
    reject_reparse_chain(directory)
    return directory


def trace_event_paths(project_root: Path | str, run_id: str) -> tuple[Path, Path]:
    safe_id = _validate_run_id(run_id)
    folder = trace_events_dir(project_root)
    jsonl_path = folder / f"{safe_id}.jsonl"
    meta_path = folder / f"{safe_id}.meta.json"
    reject_reparse_chain(jsonl_path)
    reject_reparse_chain(meta_path)
    return jsonl_path, meta_path


def _default_meta(run_id: str) -> dict[str, Any]:
    return {
        "schema": TRACE_EVENTS_META_SCHEMA,
        "run_id": run_id,
        "first_seq": None,
        "last_seq": None,
        "event_count": 0,
        "missing_ranges": [],
        "dropped_count": 0,
        "complete": True,
        "write_errors": [],
    }


def _load_meta_unlocked(meta_path: Path, run_id: str) -> dict[str, Any]:
    if not meta_path.is_file():
        return _default_meta(run_id)
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = _default_meta(run_id)
        meta["complete"] = False
        meta["write_errors"].append("corrupt_meta_json")
        return meta
    if not isinstance(raw, dict):
        meta = _default_meta(run_id)
        meta["complete"] = False
        meta["write_errors"].append("invalid_meta_type")
        return meta
    return {
        **_default_meta(run_id),
        **raw,
        "run_id": run_id,
        "missing_ranges": list(raw.get("missing_ranges") or []),
        "write_errors": list(raw.get("write_errors") or []),
    }


def append_trace_event(
    project_root: Path | str,
    run_id: str,
    event: Mapping[str, Any],
    *,
    lock_timeout_sec: float = 5.0,
) -> dict[str, Any]:
    """Append one strict `trace-event/1` record to `<runtime_dir>/trace-events/<run_id>.jsonl`."""
    safe_id = _validate_run_id(run_id)
    jsonl_path, meta_path = trace_event_paths(project_root, safe_id)
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    with locked_file(
        jsonl_path,
        lock_error_factory=lambda: TraceEventStoreError("trace_store_lock_failed"),
        timeout_sec=lock_timeout_sec,
    ):
        meta = _load_meta_unlocked(meta_path, safe_id)
        prev_seq = meta["last_seq"]
        try:
            validated = validate_trace_event(event, prev_seq=prev_seq)
        except TraceEventContractError as exc:
            raise TraceEventStoreError(exc.code, str(exc)) from exc
        if validated["run_id"] != safe_id:
            raise TraceEventStoreError(
                "trace_run_id_mismatch",
                f"Event run_id {validated['run_id']!r} != target {safe_id!r}",
            )
        line = json.dumps(validated, ensure_ascii=False, separators=(",", ":")) + "\n"
        try:
            with jsonl_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(line)
                handle.flush()
        except OSError as exc:
            meta["dropped_count"] = int(meta.get("dropped_count", 0)) + 1
            meta["complete"] = False
            meta["write_errors"].append(f"append_failed:{exc}")
            atomic_write_json(meta_path, meta)
            raise TraceEventStoreError("trace_append_io_failed", str(exc)) from exc

        seq = validated["seq"]
        if meta["first_seq"] is None:
            meta["first_seq"] = seq
            if seq > 1:
                meta["missing_ranges"].append([1, seq - 1])
        elif prev_seq is not None and seq > prev_seq + 1:
            meta["missing_ranges"].append([prev_seq + 1, seq - 1])
        meta["last_seq"] = seq
        meta["event_count"] = int(meta.get("event_count", 0)) + 1
        meta["complete"] = bool(
            not meta["missing_ranges"]
            and int(meta.get("dropped_count", 0)) == 0
            and not meta["write_errors"]
        )
        atomic_write_json(meta_path, meta)
        return {"event": validated, "meta": meta, "path": str(jsonl_path)}


def mark_trace_write_error(
    project_root: Path | str,
    run_id: str,
    error_message: str,
    *,
    dropped_delta: int = 1,
    lock_timeout_sec: float = 5.0,
) -> dict[str, Any]:
    """Record an honest drop/write error so downstream invariants never mistake partial traces for complete."""
    safe_id = _validate_run_id(run_id)
    jsonl_path, meta_path = trace_event_paths(project_root, safe_id)
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    with locked_file(
        jsonl_path,
        lock_error_factory=lambda: TraceEventStoreError("trace_store_lock_failed"),
        timeout_sec=lock_timeout_sec,
    ):
        meta = _load_meta_unlocked(meta_path, safe_id)
        meta["dropped_count"] = int(meta.get("dropped_count", 0)) + max(0, int(dropped_delta))
        meta["write_errors"].append(str(error_message)[:300])
        meta["complete"] = False
        atomic_write_json(meta_path, meta)
        return meta


def read_trace_events(project_root: Path | str, run_id: str) -> dict[str, Any]:
    """Read all persisted events for `run_id` and compute honest completeness metadata."""
    safe_id = _validate_run_id(run_id)
    jsonl_path, meta_path = trace_event_paths(project_root, safe_id)
    meta = _load_meta_unlocked(meta_path, safe_id)
    events: list[dict[str, Any]] = []
    parse_errors: list[str] = []
    computed_missing: list[list[int]] = []
    prev_seq: int | None = None
    first_seq: int | None = None
    last_seq: int | None = None

    if jsonl_path.is_file():
        for line_no, raw_line in enumerate(jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
                validated = validate_trace_event(parsed, prev_seq=prev_seq)
            except (ValueError, TraceEventContractError) as exc:
                parse_errors.append(f"line_{line_no}:{exc}")
                continue
            seq = validated["seq"]
            if first_seq is None:
                first_seq = seq
                if seq > 1:
                    computed_missing.append([1, seq - 1])
            elif prev_seq is not None and seq > prev_seq + 1:
                computed_missing.append([prev_seq + 1, seq - 1])
            prev_seq = seq
            last_seq = seq
            events.append(validated)

    merged_errors = list(meta.get("write_errors") or []) + parse_errors
    merged_missing = computed_missing or list(meta.get("missing_ranges") or [])
    dropped = int(meta.get("dropped_count", 0))
    complete = bool(
        meta.get("complete", True)
        and not merged_errors
        and not merged_missing
        and dropped == 0
        and len(events) == int(meta.get("event_count", len(events)))
    )
    resolved_meta = {
        "schema": TRACE_EVENTS_META_SCHEMA,
        "run_id": safe_id,
        "first_seq": first_seq,
        "last_seq": last_seq,
        "event_count": len(events),
        "missing_ranges": merged_missing,
        "dropped_count": dropped,
        "complete": complete,
        "write_errors": merged_errors,
    }
    return {"run_id": safe_id, "events": events, "meta": resolved_meta, "path": str(jsonl_path)}


def list_trace_runs(project_root: Path | str) -> list[str]:
    folder = trace_events_dir(project_root)
    if not folder.is_dir():
        return []
    return sorted(p.stem for p in folder.glob("*.jsonl") if p.is_file() and not p.is_symlink())
