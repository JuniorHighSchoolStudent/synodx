"""Epoch-bound SSE cursor buffer and W3C event-stream framing.

Layer 3 stdlib module: thread-safe ring buffer, Last-Event-ID replay, and wire frames.
"""

import json
import re
import secrets
import threading
import time
from collections import deque

CURSOR_STREAM_SCHEMA = "sse-cursor-stream/1"
NOTIFY_SUMMARY_EVENT_TYPES = frozenset({
    "help_request_opened",
    "turn_awaiting_approval",
    "execution_failed",
    "wave_completed",
})
_NOTIFY_SEVERITIES = frozenset({"action_required", "warning", "info"})
_NOTIFY_ACTION_KINDS = frozenset({"turn_approval", "help_request", "view_only"})
_NOTIFY_DEFAULTS = {
    "help_request_opened": ("action_required", "help_request", "待处理求助"),
    "turn_awaiting_approval": ("action_required", "turn_approval", "待审批回合"),
    "execution_failed": ("warning", "view_only", "执行失败"),
    "wave_completed": ("info", "view_only", "波次已完成"),
}
_NOTIFY_FRAGMENT_RE = re.compile(r"^#/[A-Za-z0-9._:/-]{1,120}$")
_NOTIFY_SENSITIVE_RE = re.compile(
    r"```[\s\S]*?```"
    r"|-----BEGIN [A-Z0-9 ]+-----[\s\S]*?-----END [A-Z0-9 ]+-----"
    r"|(?m:^(?:diff --git .*|@@ .* @@.*|--- [ab]/.*|\+\+\+ [ab]/.*)$)"
    r"|(?:[A-Za-z]:[\\/][^\s\"']+)"
    r"|/(?:Users|home|etc|var|root|tmp|opt|mnt)/[^\s\"']+"
    r"|Bearer\s+[A-Za-z0-9._-]+"
    r"|sk-[A-Za-z0-9_-]{8,}"
    r"|gh[pousr]_[A-Za-z0-9_]{8,}"
    r"|AKIA[0-9A-Z]{12,}"
    r"|(?i:\b(?:password|passwd|secret|token|api[_-]?key)\s*[:=]\s*\S+)"
)
_EPOCH_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
)


def parse_cursor_id(raw_cursor: str | None) -> tuple[str, int] | None:
    if raw_cursor is None or not isinstance(raw_cursor, str):
        return None
    text = raw_cursor.strip()
    if ":" not in text:
        return None
    epoch, seq_str = _cursor_parts(text)
    if epoch is None or not _epoch_token(epoch) or not _seq_token(seq_str):
        return None
    return epoch, int(seq_str)


def _cursor_parts(text: str) -> tuple[str | None, str | None]:
    parts = text.split(":")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None, None
    return parts[0], parts[1]


def _epoch_token(epoch: str) -> bool:
    return all(char in _EPOCH_CHARS for char in epoch)


def _seq_token(seq_str: str | None) -> bool:
    if not isinstance(seq_str, str) or not seq_str.isascii() or not seq_str.isdigit():
        return False
    return int(seq_str) >= 0


def format_sse_frame(
    event_type: str,
    data: dict | list | str,
    *,
    cursor_id: str | None = None,
    retry_ms: int | None = None,
) -> bytes:
    rendered = data if isinstance(data, str) else _serialize_data(data)
    lines = _sse_preamble(event_type, cursor_id, retry_ms)
    lines.extend(f"data: {line}" for line in rendered.split("\n"))
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def _serialize_data(data: dict | list) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _sse_preamble(
    event_type: str,
    cursor_id: str | None,
    retry_ms: int | None,
) -> list[str]:
    lines: list[str] = []
    if retry_ms is not None:
        lines.append(f"retry: {int(retry_ms)}")
    if cursor_id:
        lines.append(f"id: {cursor_id}")
    lines.append(f"event: {event_type}")
    return lines


def _resume_report(mode: str, reason: str, events: list, latest: str) -> dict:
    return {
        "mode": mode,
        "reason": reason,
        "events": list(events),
        "latest_cursor": latest,
    }


def _select_resume(
    epoch_id: str,
    latest_seq: int,
    events: deque,
    parsed: tuple[str, int],
    latest: str,
) -> dict:
    epoch, seq = parsed
    if epoch != epoch_id:
        return _resume_report("resync_required", "epoch_mismatch", [], latest)
    if seq > latest_seq:
        return _resume_report("resync_required", "cursor_ahead", [], latest)
    if seq == latest_seq:
        return _resume_report("up_to_date", "caught_up", [], latest)
    if _cursor_evicted(events, seq):
        return _resume_report("resync_required", "cursor_evicted", [], latest)
    replayed = [_copy_envelope(event) for event in events if event["seq"] > seq]
    return _resume_report("delta_replay", "replayed", replayed, latest)


def _cursor_evicted(events: deque, seq: int) -> bool:
    if not events:
        return True
    return seq < events[0]["seq"] - 1


def _clean_notify_text(value: object, max_len: int, fallback: str) -> str:
    if not isinstance(value, str):
        return fallback
    cleaned = _NOTIFY_SENSITIVE_RE.sub("[redacted]", value)
    cleaned = re.sub(r"[\r\n\t]+", " ", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        return fallback
    return cleaned if len(cleaned) <= max_len else cleaned[: max_len - 1] + "…"


def _clean_notify_fragment(value: object, action_kind: str, target_id: str) -> str:
    if isinstance(value, str):
        trimmed = value.strip()
        if _NOTIFY_FRAGMENT_RE.fullmatch(trimmed):
            return trimmed
    safe_target = re.sub(r"[^A-Za-z0-9._:-]", "", target_id)[:64]
    if action_kind in ("help_request", "turn_approval") and safe_target:
        return f"#/approvals/{safe_target}"
    if safe_target:
        return f"#/tasks/{safe_target}"
    return "#/feed"


def sanitize_notify_summary(event_type: str, payload: dict) -> dict:
    """Build a closed-whitelist, secret/path/code/diff-free notify_summary."""
    source = payload if isinstance(payload, dict) else {}
    nested = source.get("notify_summary")
    raw = nested if isinstance(nested, dict) else {}
    def_sev, def_kind, def_title = _NOTIFY_DEFAULTS.get(
        event_type, ("info", "view_only", "SynodX 状态提醒")
    )
    sev = raw.get("severity")
    severity = sev if isinstance(sev, str) and sev in _NOTIFY_SEVERITIES else def_sev
    kind = raw.get("action_kind")
    action_kind = kind if isinstance(kind, str) and kind in _NOTIFY_ACTION_KINDS else def_kind
    target_raw = (
        raw.get("target_id")
        or source.get("target_id")
        or source.get("help_id")
        or source.get("turn_id")
        or source.get("wave_id")
        or source.get("dispatch_id")
        or ""
    )
    target_id = _clean_notify_text(str(target_raw) if target_raw else "", 64, "")
    project_raw = raw.get("project_id") or source.get("project_id") or ""
    title_raw = raw.get("title") or source.get("title") or ""
    summary_raw = raw.get("summary") or source.get("summary") or ""
    return {
        "severity": severity,
        "project_id": _clean_notify_text(str(project_raw) if project_raw else "", 64, "default"),
        "title": _clean_notify_text(str(title_raw) if title_raw else "", 100, def_title),
        "summary": _clean_notify_text(str(summary_raw) if summary_raw else "", 200, "请打开控制台查看详情"),
        "action_kind": action_kind,
        "target_id": target_id,
        "deep_link_fragment": _clean_notify_fragment(
            raw.get("deep_link_fragment") or source.get("deep_link_fragment"),
            action_kind,
            target_id,
        ),
    }


def _build_cursor_envelope(
    epoch_id: str,
    seq: int,
    event_type: str,
    payload: dict,
    state_revision: str,
    timestamp: float,
) -> dict:
    event_name = str(event_type)
    envelope = {
        "schema": CURSOR_STREAM_SCHEMA,
        "cursor_id": f"{epoch_id}:{seq}",
        "epoch_id": epoch_id,
        "seq": seq,
        "event_type": event_name,
        "state_revision": str(state_revision),
        "timestamp": round(float(timestamp), 3),
        "payload": dict(payload),
    }
    if event_name in NOTIFY_SUMMARY_EVENT_TYPES:
        envelope["notify_summary"] = sanitize_notify_summary(event_name, payload)
    return envelope


def _copy_envelope(envelope: dict) -> dict:
    copied = dict(envelope)
    payload = copied.get("payload")
    if isinstance(payload, dict):
        copied["payload"] = dict(payload)
    notify = copied.get("notify_summary")
    if isinstance(notify, dict):
        copied["notify_summary"] = dict(notify)
    return copied


class EventCursorBuffer:
    def __init__(self, epoch_id: str | None = None, *, max_events: int = 256) -> None:
        limit = int(max_events)
        if limit < 4:
            raise ValueError("max_events must be >= 4")
        if isinstance(epoch_id, str) and epoch_id.strip():
            self.epoch_id = epoch_id.strip()
        else:
            self.epoch_id = "ep-" + secrets.token_hex(6)
        self.max_events = limit
        self._events: deque = deque(maxlen=self.max_events)
        self._latest_seq = 0
        self._cond = threading.Condition()

    @property
    def latest_seq(self) -> int:
        with self._cond:
            return self._latest_seq

    def latest_cursor(self) -> str:
        with self._cond:
            return f"{self.epoch_id}:{self._latest_seq}"

    def append_event(
        self,
        event_type: str,
        payload: dict,
        *,
        state_revision: str = "",
        timestamp: float | None = None,
    ) -> dict:
        with self._cond:
            self._latest_seq += 1
            stamped = time.time() if timestamp is None else timestamp
            envelope = _build_cursor_envelope(
                self.epoch_id,
                self._latest_seq,
                event_type,
                payload,
                state_revision,
                stamped,
            )
            self._events.append(envelope)
            self._cond.notify_all()
            return _copy_envelope(envelope)

    def resume_from_cursor(self, last_event_id: str | None) -> dict:
        with self._cond:
            latest = f"{self.epoch_id}:{self._latest_seq}"
            if last_event_id is None or str(last_event_id).strip() == "":
                return _resume_report("initial_snapshot", "no_cursor", [], latest)
            parsed = parse_cursor_id(last_event_id if isinstance(last_event_id, str) else None)
            if parsed is None:
                return _resume_report("resync_required", "malformed_cursor", [], latest)
            return _select_resume(self.epoch_id, self._latest_seq, self._events, parsed, latest)

    def wait_for_after(self, after_seq: int, *, timeout: float = 5.0) -> list[dict]:
        deadline = time.monotonic() + float(timeout)
        with self._cond:
            self._block_until_newer(after_seq, deadline)
            return [
                _copy_envelope(event)
                for event in self._events
                if event["seq"] > after_seq
            ]

    def _block_until_newer(self, after_seq: int, deadline: float) -> None:
        while self._latest_seq <= after_seq:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._cond.wait(remaining)
