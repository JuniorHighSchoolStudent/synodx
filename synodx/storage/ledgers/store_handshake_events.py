"""Layer 3: Derived lock-safe append-only handshake notification stream with bounded compaction."""

from __future__ import annotations

import json
import os
import re
import stat
import time
from pathlib import Path

from synodx.runtime.io_primitives import atomic_write_bytes, atomic_write_compact_json
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.persistent_event_cursor_stream import publish_project_cursor_event
from synodx.storage.ledgers.store_locked_json import locked_file

HANDSHAKE_EVENT_SCHEMA = "handshake-event/1"
HANDSHAKE_EVENT_META_SCHEMA = "handshake-event-meta/1"
HANDSHAKE_EVENT_BATCH_SCHEMA = "handshake-event-batch/1"
DEFAULT_MAX_RETAINED_EVENTS = 2000
DEFAULT_MAX_SEEN_COMMIT_EVENTS = 4096
COMMIT_DEDUP_EVENT_TYPES = frozenset({"git_head_advanced", "slice_closeout_committed"})
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")


class HandshakeEventLogError(RuntimeError):
    """Raised when the handshake notification stream cannot be locked or read."""

    def __init__(self, code: str, detail: str | None = None) -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def default_handshake_events_path(project_root: Path | str) -> Path:
    return resolve_project_runtime_dir(Path(project_root)) / "handshakes" / "events.jsonl"


def _meta_path_for(events_path: Path) -> Path:
    """Return a strictly injective per-log metadata sidecar path, rejecting reserved/meta/lock names."""
    name = events_path.name
    lower = name.lower()
    if (not name or name in (".", "..") or lower == "events-meta.json"
            or lower.endswith(".meta.json") or lower.endswith(".lock")):
        raise HandshakeEventLogError("invalid_events_path", name or str(events_path))
    return events_path.with_name("events-meta.json" if lower == "events.jsonl" else f"{name}.meta.json")


def _locked_events(events_path: Path, *, timeout_sec: float | None = None):
    return locked_file(
        events_path,
        lock_error_factory=lambda: HandshakeEventLogError("handshake_event_lock_timeout"),
        timeout_sec=timeout_sec,
    )


def _format_commit_dedup_key(project_id: object, event_type: object, commit_sha: object) -> str | None:
    if not isinstance(project_id, str) or not project_id or project_id != project_id.strip():
        return None
    if not isinstance(event_type, str) or event_type not in COMMIT_DEDUP_EVENT_TYPES:
        return None
    if not isinstance(commit_sha, str) or not _HEX40_RE.fullmatch(commit_sha):
        return None
    return f"{project_id}:{event_type}:{commit_sha}"


def _is_valid_commit_dedup_key(raw: object) -> bool:
    if not isinstance(raw, str):
        return False
    parts = raw.rsplit(":", 2)
    return len(parts) == 3 and _format_commit_dedup_key(*parts) == raw


def _extract_live_commit_keys(rows: list[dict]) -> list[str]:
    keys: list[str] = []
    for row in rows:
        if isinstance(row, dict):
            key = _format_commit_dedup_key(row.get("project_id"), row.get("event_type"), row.get("commit_sha"))
            if key is not None:
                keys.append(key)
    return list(dict.fromkeys(keys))


def _merge_bounded_seen_keys(existing: list[str], additions: list[str] | tuple[str, ...] = ()) -> list[str]:
    limit = max(1, int(DEFAULT_MAX_SEEN_COMMIT_EVENTS))
    merged = list(dict.fromkeys([*existing, *additions]))
    return merged[-limit:] if len(merged) > limit else merged


def _stat_regular_file_strict(path: Path, *, error_code: str) -> bool:
    """Return True if regular non-symlink file exists, False ONLY on FileNotFoundError, else raise."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise HandshakeEventLogError(error_code, str(exc)) from exc
    if stat.S_ISLNK(st.st_mode) or is_reparse_point(path) or not stat.S_ISREG(st.st_mode):
        raise HandshakeEventLogError(error_code, "not_a_regular_file")
    return True


def _default_meta() -> dict:
    return {"schema": HANDSHAKE_EVENT_META_SCHEMA, "last_seq": 0,
            "oldest_seq": 0, "compacted_through_seq": 0, "seen_commit_events": []}


def _load_meta_unlocked(meta_path: Path, *, strict: bool = False) -> dict:
    default = _default_meta()
    if strict:
        if not _stat_regular_file_strict(meta_path, error_code="handshake_event_meta_corrupt"):
            return default
        try:
            raw = json.loads(meta_path.read_bytes().decode("utf-8-sig"))
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
            raise HandshakeEventLogError("handshake_event_meta_corrupt", str(exc)) from exc
        if not isinstance(raw, dict) or raw.get("schema") != HANDSHAKE_EVENT_META_SCHEMA:
            raise HandshakeEventLogError("handshake_event_meta_corrupt", "invalid_schema")
        nums: dict[str, int] = {}
        for field in ("last_seq", "oldest_seq", "compacted_through_seq"):
            val = raw.get(field)
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise HandshakeEventLogError("handshake_event_meta_corrupt", f"invalid_{field}")
            nums[field] = val
        raw_seen = raw.get("seen_commit_events")
        if raw_seen is None:
            seen_list: list[str] = []
        elif isinstance(raw_seen, list) and all(_is_valid_commit_dedup_key(k) for k in raw_seen):
            seen_list = list(dict.fromkeys(raw_seen))
        else:
            raise HandshakeEventLogError("handshake_event_meta_corrupt", "invalid_seen_commit_events")
        return {"schema": HANDSHAKE_EVENT_META_SCHEMA, **nums, "seen_commit_events": seen_list}
    if not meta_path.is_file():
        return default
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
        return default
    if not isinstance(raw, dict) or raw.get("schema") != HANDSHAKE_EVENT_META_SCHEMA:
        return default
    try:
        nums = {f: max(0, int(raw.get(f, 0))) for f in ("last_seq", "oldest_seq", "compacted_through_seq")}
    except (TypeError, ValueError):
        return default
    raw_seen = raw.get("seen_commit_events")
    seen_list = list(dict.fromkeys(k for k in raw_seen if _is_valid_commit_dedup_key(k))) if isinstance(raw_seen, list) else []
    return {"schema": HANDSHAKE_EVENT_META_SCHEMA, **nums, "seen_commit_events": seen_list}


def _parse_events_unlocked(events_path: Path, *, strict: bool = False) -> tuple[list[dict], int, bool]:
    if strict:
        if not _stat_regular_file_strict(events_path, error_code="handshake_event_log_unreadable"):
            return [], 0, False
        try:
            raw_bytes = events_path.read_bytes()
        except OSError as exc:
            raise HandshakeEventLogError("handshake_event_log_unreadable", str(exc)) from exc
    else:
        if not events_path.is_file():
            return [], 0, False
        raw_bytes = events_path.read_bytes()
    rows: list[dict] = []
    malformed = 0
    needs_rewrite = bool(raw_bytes) and not raw_bytes.endswith(b"\n")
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
    return rows, malformed, needs_rewrite


def _serialize_event_line(record: dict) -> bytes:
    return (json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def _write_meta_unlocked(meta_path: Path, *, last_seq: int, oldest_seq: int,
                         compacted_through_seq: int, seen_commit_events: list[str]) -> None:
    atomic_write_compact_json(meta_path, {
        "schema": HANDSHAKE_EVENT_META_SCHEMA, "last_seq": last_seq, "oldest_seq": oldest_seq,
        "compacted_through_seq": compacted_through_seq, "seen_commit_events": seen_commit_events,
    })


def _backfill_meta_seen(meta_path: Path, meta: dict, pre_seen: list[str]) -> None:
    if pre_seen != meta["seen_commit_events"]:
        _write_meta_unlocked(
            meta_path, last_seq=int(meta["last_seq"]), oldest_seq=int(meta["oldest_seq"]),
            compacted_through_seq=int(meta["compacted_through_seq"]), seen_commit_events=pre_seen,
        )


def _next_seq(meta: dict, rows: list[dict]) -> int:
    max_seen = max((int(r["seq"]) for r in rows), default=0)
    return max(int(meta["last_seq"]), int(meta["compacted_through_seq"]), max_seen) + 1


def _append_event_unlocked(
    ev_path: Path, meta_path: Path, *, meta: dict, rows: list[dict], malformed: int,
    needs_rewrite: bool, record: dict, cap: int, new_commit_keys: tuple[str, ...] = (),
) -> dict:
    pre_seen = _merge_bounded_seen_keys(meta["seen_commit_events"], _extract_live_commit_keys(rows))
    compacted_through = int(meta["compacted_through_seq"])
    will_rewrite = len(rows) + 1 > cap or malformed > 0 or needs_rewrite
    if will_rewrite:
        _backfill_meta_seen(meta_path, meta, pre_seen)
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
        oldest_seq = int(rows[0]["seq"]) if rows else int(record["seq"])
    _write_meta_unlocked(
        meta_path, last_seq=int(record["seq"]), oldest_seq=oldest_seq,
        compacted_through_seq=compacted_through,
        seen_commit_events=_merge_bounded_seen_keys(pre_seen, new_commit_keys),
    )
    return record


def append_handshake_event(
    project_root: Path | str, *, event_type: str, project_id: str,
    actor_session_id: str | None = None, handshake_id: str | None = None,
    state: str | None = None, claim_occupancy: str | None = None,
    commit_sha: str | None = None, next_session_id: str | None = None,
    timestamp: int | None = None, max_events: int = DEFAULT_MAX_RETAINED_EVENTS,
    events_path: Path | None = None, timeout_sec: float | None = None,
) -> dict:
    """Append one monotonic ``handshake-event/1`` notification and compact atomically if needed."""
    ev_path = Path(events_path) if events_path is not None else default_handshake_events_path(project_root)
    meta_path = _meta_path_for(ev_path)
    reject_reparse_chain(ev_path)
    reject_reparse_chain(meta_path)
    cap = max(1, int(max_events))
    ts = int(time.time()) if timestamp is None else int(timestamp)
    with _locked_events(ev_path, timeout_sec=timeout_sec):
        ev_path.parent.mkdir(parents=True, exist_ok=True)
        reject_reparse_chain(ev_path)
        reject_reparse_chain(meta_path)
        meta = _load_meta_unlocked(meta_path, strict=True)
        rows, malformed, needs_rewrite = _parse_events_unlocked(ev_path, strict=True)
        record = {
            "schema": HANDSHAKE_EVENT_SCHEMA, "seq": _next_seq(meta, rows),
            "event_type": str(event_type), "project_id": str(project_id),
            "actor_session_id": actor_session_id, "handshake_id": handshake_id,
            "state": state, "claim_occupancy": claim_occupancy,
            "commit_sha": commit_sha, "next_session_id": next_session_id, "timestamp": ts,
        }
        ck = _format_commit_dedup_key(record["project_id"], record["event_type"], record["commit_sha"])
        return _append_event_unlocked(
            ev_path, meta_path, meta=meta, rows=rows, malformed=malformed,
            needs_rewrite=needs_rewrite, record=record, cap=cap,
            new_commit_keys=(ck,) if ck is not None else (),
        )


def append_commit_event_if_missing(
    project_root: Path | str,
    *,
    event_type: str,
    project_id: str,
    commit_sha: str,
    actor_session_id: str | None = None,
    state: str | None = "committed",
    timestamp: int | None = None,
    max_events: int = DEFAULT_MAX_RETAINED_EVENTS,
    events_path: Path | None = None,
    timeout_sec: float | None = None,
) -> tuple[dict | None, bool]:
    """Append a commit-lifecycle event idempotently across process crashes and log compaction."""
    if not isinstance(event_type, str) or event_type not in COMMIT_DEDUP_EVENT_TYPES:
        raise HandshakeEventLogError("invalid_commit_event_type", repr(event_type))
    if not isinstance(project_id, str) or not project_id or project_id != project_id.strip():
        raise HandshakeEventLogError("invalid_project_id", repr(project_id))
    if not isinstance(commit_sha, str) or not _HEX40_RE.fullmatch(commit_sha):
        raise HandshakeEventLogError("invalid_commit_sha", repr(commit_sha))
    if isinstance(max_events, bool) or not isinstance(max_events, int) or max_events < 1:
        raise HandshakeEventLogError("invalid_max_events", repr(max_events))
    dedup_key = f"{project_id}:{event_type}:{commit_sha}"
    ev_path = Path(events_path) if events_path is not None else default_handshake_events_path(project_root)
    meta_path = _meta_path_for(ev_path)
    reject_reparse_chain(ev_path)
    reject_reparse_chain(meta_path)
    ts = int(time.time()) if timestamp is None else int(timestamp)
    with _locked_events(ev_path, timeout_sec=timeout_sec):
        ev_path.parent.mkdir(parents=True, exist_ok=True)
        reject_reparse_chain(ev_path)
        reject_reparse_chain(meta_path)
        meta = _load_meta_unlocked(meta_path, strict=True)
        rows, malformed, needs_rewrite = _parse_events_unlocked(ev_path, strict=True)
        pre_seen = _merge_bounded_seen_keys(meta["seen_commit_events"], _extract_live_commit_keys(rows))
        for row in rows:
            if (row.get("project_id") == project_id and row.get("event_type") == event_type
                    and row.get("commit_sha") == commit_sha):
                _backfill_meta_seen(meta_path, meta, pre_seen)
                return row, False
        if dedup_key in pre_seen:
            _backfill_meta_seen(meta_path, meta, pre_seen)
            return None, False
        record = {
            "schema": HANDSHAKE_EVENT_SCHEMA, "seq": _next_seq(meta, rows),
            "event_type": event_type, "project_id": project_id,
            "actor_session_id": actor_session_id, "handshake_id": None,
            "state": state, "claim_occupancy": None,
            "commit_sha": commit_sha, "next_session_id": None, "timestamp": ts,
        }
        appended = _append_event_unlocked(
            ev_path, meta_path, meta=meta, rows=rows, malformed=malformed,
            needs_rewrite=needs_rewrite, record=record, cap=max_events, new_commit_keys=(dedup_key,),
        )
        return appended, True


def publish_commit_event_if_missing_best_effort(
    project_root: Path | str, *, timeout_sec: float = 1.5, **kwargs,
) -> tuple[dict | None, bool, str | None]:
    """Bounded best-effort commit-event publisher; never fails an already-committed git/closeout mutation."""
    try:
        rec, created = append_commit_event_if_missing(project_root, timeout_sec=timeout_sec, **kwargs)
        if created and isinstance(rec, dict):
            publish_project_cursor_event(project_root, rec["event_type"], rec, state_revision=str(rec["seq"]))
        return rec, created, None
    except HandshakeEventLogError as exc:
        return None, False, exc.code
    except (OSError, ValueError) as exc:
        return None, False, type(exc).__name__


def publish_handshake_event_best_effort(project_root: Path | str, **kwargs) -> dict | None:
    """Best-effort post-commit notification; never fails an already-committed mutation."""
    try:
        rec = append_handshake_event(project_root, **kwargs)
        if isinstance(rec, dict):
            publish_project_cursor_event(project_root, rec["event_type"], rec, state_revision=str(rec["seq"]))
        return rec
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
        return {"schema": HANDSHAKE_EVENT_BATCH_SCHEMA, "oldest_seq": 0, "latest_seq": 0,
                "compacted_through_seq": 0, "cursor_gap": False, "cursor_ahead": after_seq > 0,
                "malformed_lines": 0, "events": []}
    with _locked_events(ev_path, timeout_sec=timeout_sec):
        reject_reparse_chain(ev_path)
        reject_reparse_chain(meta_path)
        meta = _load_meta_unlocked(meta_path)
        rows, malformed, _needs_rewrite = _parse_events_unlocked(ev_path)
    max_row_seq = max((int(r["seq"]) for r in rows), default=0)
    latest_seq = max(int(meta["last_seq"]), int(meta["compacted_through_seq"]), max_row_seq)
    compacted_through = int(meta["compacted_through_seq"])
    oldest_seq = int(rows[0]["seq"]) if rows else (int(meta["oldest_seq"]) or latest_seq)
    if rows and int(rows[0]["seq"]) > 1:
        compacted_through = max(compacted_through, int(rows[0]["seq"]) - 1)
    cursor_ahead = after_seq > latest_seq
    cursor_gap = (not cursor_ahead) and (compacted_through > after_seq)
    return {
        "schema": HANDSHAKE_EVENT_BATCH_SCHEMA, "oldest_seq": oldest_seq, "latest_seq": latest_seq,
        "compacted_through_seq": compacted_through, "cursor_gap": cursor_gap,
        "cursor_ahead": cursor_ahead, "malformed_lines": malformed,
        "events": [r for r in rows if int(r["seq"]) > after_seq][:cap],
    }
