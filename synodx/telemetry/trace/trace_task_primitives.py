"""Extracted submodule ``trace_task_primitives`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import codecs
import hashlib
import hmac
import json
import math
import re
import secrets
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.paths import reject_reparse_chain
from synodx.orchestration.mobile.mobile_task_turn_store import resolve_turn_store_dir
from synodx.policy.trace.trace_timeline_contract import TraceTaskError
from synodx.policy.trace.trace_unified_helpers import _text

from synodx.telemetry.trace.trace_semantic_titles import _sanitize_semantic_title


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
    from synodx.telemetry.watchdog.watchdog_runtime_telemetry import _pid_create_time_ns, is_pid_alive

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
