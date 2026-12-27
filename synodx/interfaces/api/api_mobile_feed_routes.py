"""Layer 6 outer: mobile aggregated read feed (GET /api/v1/mobile/feed)."""
from __future__ import annotations

import socket
from pathlib import Path

from synodx.interfaces.api.api_response_envelope import authorize_read, is_viewer_role, merge_query_selector, resolve_project_selector, resolve_read_actor_role, send_permission_denied
from synodx.orchestration.mobile.mobile_task_turn_store import scan_task_turns_strict, turn_dir_lock
from synodx.orchestration.scheduler.owner_intent_gateway import get_action_inbox
from synodx.telemetry.watchdog.watchdog_runtime_telemetry import read_dev_execution_telemetry

MOBILE_FEED_SCHEMA = "synodx-mobile-feed/1"
_ACTIVE_TASK_STATUSES = frozenset({"queued", "running", "awaiting_approval"})


def _safe_text(value: object, fallback: str = "") -> str:
    return value.strip() if isinstance(value, str) and value.strip() else fallback


def _optional_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return float(value)


def _task_count(root: Path) -> int:
    active = read_dev_execution_telemetry(project_root=root).get("active_count", 0)
    return active if isinstance(active, int) and not isinstance(active, bool) else 0


def _host_id(handler) -> str:
    state = getattr(getattr(handler, "server", None), "coop_state", None) or {}
    explicit = _safe_text(state.get("host_id"))
    if explicit:
        return explicit
    try:
        name = socket.gethostname().strip()
        if name:
            return name
    except OSError:
        pass
    return "local-host"


def _latest_cursor(handler) -> str:
    state = getattr(getattr(handler, "server", None), "coop_state", None) or {}
    buf = state.get("cursor_buffer")
    if buf is not None and hasattr(buf, "latest_cursor"):
        return str(buf.latest_cursor())
    return ""


def _map_help_approvals(raw_items, inbox_revision: int, *, viewer: bool) -> list[dict]:
    items: list[dict] = []
    if not isinstance(raw_items, list):
        return items
    for entry in raw_items:
        if not isinstance(entry, dict) or entry.get("status") != "open":
            continue
        help_id = _safe_text(entry.get("help_id"))
        if not help_id:
            continue
        item: dict = {
            "id": help_id,
            "kind": "help_request",
            "title": "待处理求助（访客只读摘要）" if viewer else _safe_text(entry.get("title"), "待处理求助"),
            "summary": "" if viewer else (entry.get("question") if isinstance(entry.get("question"), str) else ""),
            "status": "open",
            "expected_revision": inbox_revision,
        }
        created_at = _optional_float(entry.get("created_at"))
        if created_at is not None:
            item["created_at"] = created_at
        items.append(item)
    return items


def _map_turn_approvals(rows: list[dict], *, viewer: bool) -> list[dict]:
    items: list[dict] = []
    for entry in reversed(rows):
        if not isinstance(entry, dict) or entry.get("status") != "awaiting_approval":
            continue
        turn_id = _safe_text(entry.get("turn_id"))
        if not turn_id:
            continue
        item: dict = {
            "id": turn_id,
            "kind": "turn_approval",
            "title": "待审批回合（访客只读摘要）" if viewer else _safe_text(entry.get("prompt"), "待审批回合"),
            "summary": "" if viewer else (entry.get("prompt") if isinstance(entry.get("prompt"), str) else ""),
            "status": "awaiting_approval",
        }
        if not viewer and isinstance(entry.get("approval_digest"), str) and entry["approval_digest"]:
            item["approval_digest"] = entry["approval_digest"]
        created_at = _optional_float(entry.get("created_at"))
        if created_at is not None:
            item["created_at"] = created_at
        items.append(item)
    return items


def _map_active_tasks(rows: list[dict], *, viewer: bool) -> list[dict]:
    tasks: list[dict] = []
    for entry in rows:
        if not isinstance(entry, dict):
            continue
        turn_id = _safe_text(entry.get("turn_id"))
        status = _safe_text(entry.get("status"))
        if not turn_id or status not in _ACTIVE_TASK_STATUSES:
            continue
        tasks.append({
            "id": turn_id,
            "title": "进行中任务（访客只读摘要）" if viewer else _safe_text(entry.get("prompt"), turn_id),
            "stage": _safe_text(entry.get("mode"), "ask"),
            "status": status,
        })
    return tasks


def build_mobile_feed_payload(
    root: Path,
    *,
    host_id: str,
    project_id: str,
    latest_cursor: str,
    viewer: bool = False,
) -> dict:
    """Aggregate inbox + active turns into the synodx-mobile-feed/1 snapshot."""
    inbox = get_action_inbox(root, active_task_count=_task_count(root))
    raw_rev = inbox.get("inbox_revision")
    inbox_revision = raw_rev if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) else 0
    with turn_dir_lock(root):
        all_rows, _unreadable = scan_task_turns_strict(root)
        ordered = sorted(all_rows, key=lambda row: float(row.get("created_at") or 0), reverse=True)
    payload: dict = {
        "schema": MOBILE_FEED_SCHEMA,
        "host_id": host_id or "local-host",
        "project_id": project_id or root.name or "default",
        "dispatch_state": _safe_text(inbox.get("dispatch_state"), "unknown"),
        "inbox_revision": inbox_revision,
        "pending_approvals": (
            _map_help_approvals(inbox.get("help_requests"), inbox_revision, viewer=viewer)
            + _map_turn_approvals(ordered, viewer=viewer)
        ),
        "active_tasks": _map_active_tasks(ordered[:50], viewer=viewer),
        "latest_cursor": latest_cursor or "",
    }
    if viewer:
        payload["viewer"] = True
        payload["redacted"] = True
    return payload


def get_mobile_feed(handler, query, selector) -> None:
    """Handle GET /api/v1/mobile/feed with read auth, project allowlist, and viewer redaction."""
    if not authorize_read(handler):
        return
    merged_query = merge_query_selector(query, selector)
    try:
        project_id, target_root, _canonical = resolve_project_selector(handler, merged_query)
    except PermissionError:
        send_permission_denied(handler, "project_access_denied")
        return
    except ValueError as err:
        handler._send(400, {"error": getattr(err, "code", str(err))})
        return
    viewer = is_viewer_role(resolve_read_actor_role(handler))
    payload = build_mobile_feed_payload(
        target_root,
        host_id=_host_id(handler),
        project_id=project_id,
        latest_cursor=_latest_cursor(handler),
        viewer=viewer,
    )
    handler._send(200, payload)


def handle_mobile_feed_get(handler, path: str, query, selector) -> bool:
    if path != "/api/v1/mobile/feed":
        return False
    get_mobile_feed(handler, query, selector)
    return True

