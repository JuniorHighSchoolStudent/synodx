"""Layer 3: Derived lock-safe append-only handshake notification stream with bounded compaction."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from synodx.runtime.io_primitives import atomic_write_bytes, atomic_write_compact_json
from synodx.runtime.paths import reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import locked_file

HANDSHAKE_EVENT_SCHEMA = "handshake-event/1"
HANDSHAKE_EVENT_META_SCHEMA = "handshake-event-meta/1"
HANDSHAKE_EVENT_BATCH_SCHEMA = "handshake-event-batch/1"
DEFAULT_MAX_RETAINED_EVENTS = 2000


class HandshakeEventLogError(RuntimeError):
    """Raised when the handshake notification stream cannot be locked or read."""

    def __init__(self, code: str, detail: str | None = None) -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def default_handshake_events_path(project_root: Path | str) -> Path:
    return resolve_project_runtime_dir(Path(project_root)) / "handshakes" / "events.jsonl"


def _meta_path_for(events_path: Path) -> Path:
    return events_path.with_name("events-meta.json")


def _locked_events(events_path: Path, *, timeout_sec: float | None = None):
    return locked_file(
        events_path,
        lock_error_factory=lambda: HandshakeEventLogError("handshake_event_lock_timeout"),
        timeout_sec=timeout_sec,
    )


def _load_meta_unlocked(meta_path: Path) -> dict:
    default = {
        "schema": HANDSHAKE_EVENT_META_SCHEMA,
        "last_seq": 0,
        "oldest_seq": 0,
        "compacted_through_seq": 0,
    }
    if not meta_path.is_file():
        return default
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
        return default
    if not isinstance(raw, dict) or raw.get("schema") != HANDSHAKE_EVENT_META_SCHEMA:
        return default
    try:
        last_seq = max(0, int(raw.get("last_seq", 0)))
        oldest_seq = max(0, int(raw.get("oldest_seq", 0)))
        compacted = max(0, int(raw.get("compacted_through_seq", 0)))
    except (TypeError, ValueError):
        return default
    return {
        "schema": HANDSHAKE_EVENT_META_SCHEMA,
        "last_seq": last_seq,
        "oldest_seq": oldest_seq,
        "compacted_through_seq": compacted,
    }


def _parse_events_unlocked(events_path: Path) -> tuple[list[dict], int]:
    if not events_path.is_file():
        return [], 0
    rows: list[dict] = []
    malformed = 0
    raw_bytes = events_path.read_bytes()
    for raw_line in raw_bytes.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
            malformed += 1
            continue
        seq = obj.get("seq") if isinstance(obj, dict) else None
        if (not isinstance(obj, dict) or obj.get("schema") != HANDSHAKE_EVENT_SCHEMA
                or isinstance(seq, bool) or not isinstance(seq, int) or seq < 1):
            malformed += 1
            continue
        rows.append(obj)
    return rows, malformed


def _serialize_event_line(record: dict) -> bytes:
    return (json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def append_handshake_event(
    project_root: Path | str,
    *,
    event_type: str,
    project_id: str,
    actor_session_id: str | None = None,
    handshake_id: str | None = None,
    state: str | None = None,
    claim_occupancy: str | None = None,
    commit_sha: str | None = None,
    next_session_id: str | None = None,
    timestamp: int | None = None,
    max_events: int = DEFAULT_MAX_RETAINED_EVENTS,
    events_path: Path | None = None,
) -> dict:
    """Append one monotonic ``handshake-event/1`` notification and compact atomically if needed."""
    ev_path = Path(events_path) if events_path is not None else default_handshake_events_path(project_root)
    meta_path = _meta_path_for(ev_path)
    reject_reparse_chain(ev_path)
    reject_reparse_chain(meta_path)
    cap = max(1, int(max_events))
    ts = int(time.time()) if timestamp is None else int(timestamp)

    with _locked_events(ev_path):
        ev_path.parent.mkdir(parents=True, exist_ok=True)
        meta = _load_meta_unlocked(meta_path)
        rows, malformed = _parse_events_unlocked(ev_path)
        max_seen = max((int(r["seq"]) for r in rows), default=0)
        next_seq = max(int(meta["last_seq"]), int(meta["compacted_through_seq"]), max_seen) + 1
        record = {
            "schema": HANDSHAKE_EVENT_SCHEMA,
            "seq": next_seq,
            "event_type": str(event_type),
            "project_id": str(project_id),
            "actor_session_id": actor_session_id,
            "handshake_id": handshake_id,
            "state": state,
            "claim_occupancy": claim_occupancy,
            "commit_sha": commit_sha,
            "next_session_id": next_session_id,
            "timestamp": ts,
        }
        compacted_through = int(meta["compacted_through_seq"])
        if len(rows) + 1 > cap or malformed > 0:
            retained = (rows + [record])[-cap:]
            dropped = (rows + [record])[:-cap]
            if dropped:
                compacted_through = max(compacted_through, max(int(d["seq"]) for d in dropped))
            payload = b"".join(_serialize_event_line(item) for item in retained)
            atomic_write_bytes(ev_path, payload, prefix=".hs-events-")
            oldest_seq = int(retained[0]["seq"])
        else:
            line = _serialize_event_line(record)
            with open(ev_path, "ab") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
            oldest_seq = int(rows[0]["seq"]) if rows else next_seq
        atomic_write_compact_json(meta_path, {
            "schema": HANDSHAKE_EVENT_META_SCHEMA,
            "last_seq": next_seq,
            "oldest_seq": oldest_seq,
            "compacted_through_seq": compacted_through,
        })
        return record


def publish_handshake_event_best_effort(project_root: Path | str, **kwargs) -> dict | None:
    """Best-effort post-commit notification; never fails an already-committed mutation."""
    try:
        return append_handshake_event(project_root, **kwargs)
    except Exception:
        return None


def read_handshake_events(
    project_root: Path | str,
    *,
    after_seq: int = 0,
    limit: int = DEFAULT_MAX_RETAINED_EVENTS,
    events_path: Path | None = None,
    timeout_sec: float | None = None,
) -> dict:
    """Zero-create read of handshake notifications after ``after_seq`` with cursor-gap reporting."""
    if isinstance(after_seq, bool) or not isinstance(after_seq, int) or after_seq < 0:
        raise HandshakeEventLogError("invalid_after_seq")
    cap = max(1, min(2000, int(limit)))
    ev_path = Path(events_path) if events_path is not None else default_handshake_events_path(project_root)
    meta_path = _meta_path_for(ev_path)
    reject_reparse_chain(ev_path)
    reject_reparse_chain(meta_path)
    if not ev_path.is_file() and not meta_path.is_file():
        return {
            "schema": HANDSHAKE_EVENT_BATCH_SCHEMA,
            "oldest_seq": 0,
            "latest_seq": 0,
            "compacted_through_seq": 0,
            "cursor_gap": False,
            "cursor_ahead": after_seq > 0,
            "malformed_lines": 0,
            "events": [],
        }
    with _locked_events(ev_path, timeout_sec=timeout_sec):
        meta = _load_meta_unlocked(meta_path)
        rows, malformed = _parse_events_unlocked(ev_path)
    max_row_seq = max((int(r["seq"]) for r in rows), default=0)
    latest_seq = max(int(meta["last_seq"]), int(meta["compacted_through_seq"]), max_row_seq)
    compacted_through = int(meta["compacted_through_seq"])
    oldest_seq = int(rows[0]["seq"]) if rows else (int(meta["oldest_seq"]) or latest_seq)
    if rows and int(rows[0]["seq"]) > 1:
        compacted_through = max(compacted_through, int(rows[0]["seq"]) - 1)
    cursor_ahead = after_seq > latest_seq
    cursor_gap = (not cursor_ahead) and (compacted_through > after_seq)
    matched = [r for r in rows if int(r["seq"]) > after_seq][:cap]
    return {
        "schema": HANDSHAKE_EVENT_BATCH_SCHEMA,
        "oldest_seq": oldest_seq,
        "latest_seq": latest_seq,
        "compacted_through_seq": compacted_through,
        "cursor_gap": cursor_gap,
        "cursor_ahead": cursor_ahead,
        "malformed_lines": malformed,
        "events": matched,
    }
