"""Layer 3: Cross-process persistent event cursor stream backed by bounded JSONL.

Subclasses ``EventCursorBuffer`` so Dashboard SSE, CLI, MCP, and Desktop clients
share one durable project ``epoch_id`` and monotonic ``seq`` cursor under
``<project_runtime_dir>/event-stream/`` with lazy disk creation and lock-safe tail
compaction.
"""

from __future__ import annotations

from collections import deque
import json
import secrets
import time
from pathlib import Path

from synodx.runtime.io_primitives import atomic_write_bytes, atomic_write_compact_json
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.event_stream_cursor import (
    CURSOR_STREAM_SCHEMA,
    EventCursorBuffer,
    _build_cursor_envelope,
    _copy_envelope,
    _select_resume,
    parse_cursor_id,
    _resume_report,
)
from synodx.storage.ledgers.store_locked_json import locked_file

PERSISTENT_EVENT_META_SCHEMA = "persistent-event-cursor-meta/1"
DEFAULT_PERSISTENT_MAX_EVENTS = 512
_LOCK_TIMEOUT_SEC = 10.0


def resolve_event_stream_dir(project_root: Path | str) -> Path:
    root = Path(project_root).resolve()
    reject_reparse_chain(root)
    rt_dir = resolve_project_runtime_dir(root)
    reject_reparse_chain(rt_dir)
    stream_dir = rt_dir / "event-stream"
    reject_reparse_chain(stream_dir)
    return stream_dir


def _read_persisted_unlocked(meta_path: Path, events_path: Path, max_events: int) -> tuple[str | None, int, list[dict]]:
    epoch_id: str | None = None
    latest_seq = 0
    if meta_path.is_file() and not is_reparse_point(meta_path):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            meta = None
        if isinstance(meta, dict) and meta.get("schema") == PERSISTENT_EVENT_META_SCHEMA:
            raw_ep = meta.get("epoch_id")
            raw_seq = meta.get("latest_seq")
            if isinstance(raw_ep, str) and raw_ep.strip() and type(raw_seq) is int and raw_seq >= 0:
                epoch_id = raw_ep.strip()
                latest_seq = raw_seq
    rows: list[dict] = []
    if events_path.is_file() and not is_reparse_point(events_path):
        try:
            lines = events_path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            lines = []
        for line in lines:
            text = line.strip()
            if not text:
                continue
            try:
                item = json.loads(text)
            except json.JSONDecodeError:
                continue
            if (isinstance(item, dict) and item.get("schema") == CURSOR_STREAM_SCHEMA
                    and type(item.get("seq")) is int and item["seq"] > 0
                    and isinstance(item.get("epoch_id"), str)):
                if epoch_id is None:
                    epoch_id = item["epoch_id"]
                if item["epoch_id"] == epoch_id:
                    rows.append(item)
                    if item["seq"] > latest_seq:
                        latest_seq = item["seq"]
    return epoch_id, latest_seq, rows[-max_events:]


def _write_persisted_unlocked(
    meta_path: Path, events_path: Path, *, epoch_id: str, latest_seq: int, rows: list[dict],
) -> None:
    events_path.parent.mkdir(parents=True, exist_ok=True)
    reject_reparse_chain(events_path.parent)
    body = "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in rows)
    atomic_write_bytes(events_path, body.encode("utf-8"), prefix=".evt-stream-")
    oldest_seq = rows[0]["seq"] if rows else 0
    atomic_write_compact_json(meta_path, {
        "schema": PERSISTENT_EVENT_META_SCHEMA,
        "epoch_id": epoch_id,
        "latest_seq": latest_seq,
        "oldest_seq": oldest_seq,
    })


class PersistentEventCursorStream(EventCursorBuffer):
    """Durable multi-process event cursor stream compatible with ``EventCursorBuffer``."""

    def __init__(
        self,
        project_root: Path | str,
        epoch_id: str | None = None,
        *,
        max_events: int = DEFAULT_PERSISTENT_MAX_EVENTS,
        stream_dir: Path | None = None,
    ) -> None:
        super().__init__(epoch_id=epoch_id, max_events=max_events)
        self._project_root = Path(project_root)
        self._explicit_epoch = isinstance(epoch_id, str) and bool(epoch_id.strip())
        self._stream_dir_override = Path(stream_dir) if stream_dir is not None else None
        self._sync_from_disk_if_present()

    def _paths(self) -> tuple[Path, Path, Path] | None:
        try:
            if self._stream_dir_override is not None:
                base = self._stream_dir_override.resolve()
                reject_reparse_chain(base)
            else:
                if not self._project_root.is_dir():
                    return None
                base = resolve_event_stream_dir(self._project_root)
        except (OSError, ValueError):
            return None
        return base / "events.lock", base / "meta.json", base / "events.jsonl"

    def _sync_from_disk_if_present(self) -> None:
        paths = self._paths()
        if paths is None:
            return
        lock_target, meta_path, events_path = paths
        if not meta_path.exists() and not events_path.exists():
            return
        try:
            with locked_file(lock_target, lock_error_factory=lambda: RuntimeError("event_stream_lock_failed"), timeout_sec=_LOCK_TIMEOUT_SEC):
                disk_ep, disk_seq, rows = _read_persisted_unlocked(meta_path, events_path, self.max_events)
        except (OSError, RuntimeError, ValueError):
            return
        if disk_ep is None:
            return
        with self._cond:
            if not self._explicit_epoch or self.epoch_id == disk_ep:
                self.epoch_id = disk_ep
                self._latest_seq = disk_seq
                self._events = deque(rows, maxlen=self.max_events)
                self._cond.notify_all()

    @property
    def latest_seq(self) -> int:
        self._sync_from_disk_if_present()
        return super().latest_seq

    def latest_cursor(self) -> str:
        self._sync_from_disk_if_present()
        return super().latest_cursor()

    def append_event(
        self,
        event_type: str,
        payload: dict,
        *,
        state_revision: str = "",
        timestamp: float | None = None,
    ) -> dict:
        paths = self._paths()
        if paths is None:
            return super().append_event(event_type, payload, state_revision=state_revision, timestamp=timestamp)
        lock_target, meta_path, events_path = paths
        stamped = time.time() if timestamp is None else timestamp
        try:
            with locked_file(lock_target, lock_error_factory=lambda: RuntimeError("event_stream_lock_failed"), timeout_sec=_LOCK_TIMEOUT_SEC):
                disk_ep, disk_seq, rows = _read_persisted_unlocked(meta_path, events_path, self.max_events)
                with self._cond:
                    if disk_ep is not None and (not self._explicit_epoch or self.epoch_id == disk_ep):
                        self.epoch_id = disk_ep
                        base_seq = max(self._latest_seq, disk_seq)
                        merged_rows = rows if disk_seq >= self._latest_seq else list(self._events)
                    else:
                        base_seq = self._latest_seq
                        merged_rows = list(self._events)
                    next_seq = base_seq + 1
                    envelope = _build_cursor_envelope(
                        self.epoch_id, next_seq, event_type, payload, state_revision, stamped,
                    )
                    kept = (merged_rows + [envelope])[-self.max_events:]
                    _write_persisted_unlocked(
                        meta_path, events_path, epoch_id=self.epoch_id, latest_seq=next_seq, rows=kept,
                    )
                    self._latest_seq = next_seq
                    self._events = deque(kept, maxlen=self.max_events)
                    self._cond.notify_all()
                    return _copy_envelope(envelope)
        except (OSError, RuntimeError, ValueError):
            return super().append_event(event_type, payload, state_revision=state_revision, timestamp=timestamp)

    def resume_from_cursor(self, last_event_id: str | None) -> dict:
        self._sync_from_disk_if_present()
        with self._cond:
            latest = f"{self.epoch_id}:{self._latest_seq}"
            if last_event_id is None or str(last_event_id).strip() == "":
                return _resume_report("initial_snapshot", "no_cursor", [], latest)
            parsed = parse_cursor_id(last_event_id if isinstance(last_event_id, str) else None)
            if parsed is None:
                return _resume_report("resync_required", "malformed_cursor", [], latest)
            return _select_resume(self.epoch_id, self._latest_seq, self._events, parsed, latest)

    def wait_for_after(self, after_seq: int, *, timeout: float = 5.0) -> list[dict]:
        self._sync_from_disk_if_present()
        deadline = time.monotonic() + float(timeout)
        with self._cond:
            while self._latest_seq <= after_seq:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                step = min(remaining, 0.25)
                self._cond.wait(step)
                if self._latest_seq <= after_seq:
                    self._cond.release()
                    try:
                        self._sync_from_disk_if_present()
                    finally:
                        self._cond.acquire()
            return [_copy_envelope(ev) for ev in self._events if ev["seq"] > after_seq]


def publish_project_cursor_event(
    project_root: Path | str,
    event_type: str,
    payload: dict,
    *,
    state_revision: str = "",
    timestamp: float | None = None,
) -> dict | None:
    """Best-effort cross-process append to the project's persistent event cursor stream."""
    try:
        root = Path(project_root)
        if is_reparse_point(root) or not root.is_dir():
            return None
        stream = PersistentEventCursorStream(root)
        return stream.append_event(event_type, payload, state_revision=state_revision, timestamp=timestamp)
    except (OSError, RuntimeError, ValueError):
        return None
