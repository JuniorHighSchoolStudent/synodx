"""Layer 4: Zero-create reader for Desktop handshakes, relay reservations, and ledger health alerts."""

from __future__ import annotations

import copy
import json
import re
import time
from pathlib import Path

from synodx.policy.quorum.role_handshake_policy import (
    TERMINAL_HANDSHAKE_STATES,
    apply_atomic_expiry_check,
)
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_role_handshakes import (
    RoleHandshakeLedgerCorruptError,
    RoleHandshakeLedgerLockError,
    load_handshake_ledger,
)
from synodx.storage.ledgers.store_session_thread_ledger import (
    SessionThreadLedgerCorruptError,
    SessionThreadLedgerLockError,
    load_session_ledger,
    locked_session_ledger,
)


def classify_collab_ledger_error(err: BaseException) -> str:
    if isinstance(err, (SessionThreadLedgerLockError, RoleHandshakeLedgerLockError)):
        return "lock_timeout"
    if isinstance(
        err,
        (
            SessionThreadLedgerCorruptError,
            RoleHandshakeLedgerCorruptError,
            UnicodeError,
            ValueError,
            json.JSONDecodeError,
        ),
    ):
        return "corrupt"
    return "io_error"


def _handshake_priority_key(rec: dict) -> tuple[int, int, str]:
    occ = rec.get("claim_occupancy")
    state = rec.get("state")
    if occ == "fenced_stop_unproven" or state in ("input_required", "delivered"):
        rank = 0
    elif state not in TERMINAL_HANDSHAKE_STATES or occ == "held":
        rank = 1
    else:
        rank = 2
    stamp = int(rec.get("created_at") or 0)
    return (rank, -stamp, str(rec.get("handshake_id") or ""))


def collect_project_collab_inbox_state(
    project_root: Path, *, limit: int | None = 50, active_only: bool = False, now_ts: int | None = None,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Read settled handshakes, relay reservations, and structured ledger failure alerts."""
    resolved = Path(project_root).resolve()
    rt_dir = resolve_project_runtime_dir(resolved)
    s_path, h_path = rt_dir / "session-ledger.json", rt_dir / "handshakes" / "ledger.json"
    ts = int(time.time()) if now_ts is None else int(now_ts)
    reservations: list[dict] = []
    handshakes: list[dict] = []
    alerts: list[dict] = []
    if s_path.is_file():
        try:
            with locked_session_ledger(s_path):
                s_doc = load_session_ledger(s_path)
            for rid, item in sorted((s_doc.get("rotation_reservations") or {}).items()):
                if isinstance(item, dict) and item.get("consumed") is not True:
                    reservations.append({
                        **copy.deepcopy(item),
                        "next_session_id": rid,
                        "project_root": str(resolved),
                    })
        except Exception as err:
            alerts.append({
                "code": "collab_ledger_error",
                "ledger": "session",
                "reason": classify_collab_ledger_error(err),
                "project_root": str(resolved),
                "updated_at": float(ts),
            })
    if h_path.is_file():
        try:
            h_doc = load_handshake_ledger(h_path)
            for hid in sorted(h_doc.get("handshakes") or {}):
                rec = copy.deepcopy(h_doc["handshakes"][hid])
                apply_atomic_expiry_check(rec, ts)
                if active_only and (
                    rec.get("state") in TERMINAL_HANDSHAKE_STATES
                    and rec.get("claim_occupancy") not in ("held", "fenced_stop_unproven")
                ):
                    continue
                rec["project_root"] = str(resolved)
                handshakes.append(rec)
        except Exception as err:
            alerts.append({
                "code": "collab_ledger_error",
                "ledger": "handshake",
                "reason": classify_collab_ledger_error(err),
                "project_root": str(resolved),
                "updated_at": float(ts),
            })
    handshakes.sort(key=_handshake_priority_key)
    reservations.sort(key=lambda r: (-int(r.get("created_at") or 0), str(r.get("next_session_id") or "")))
    if limit is None:
        return handshakes, reservations, alerts
    cap = max(1, int(limit))
    return handshakes[:cap], reservations[:cap], alerts


def collect_project_collab_inbox_rows(
    project_root: Path, *, limit: int | None = 50, active_only: bool = False, now_ts: int | None = None,
) -> tuple[list[dict], list[dict]]:
    """Backwards-compatible 2-tuple reader returning ``(handshakes, reservations)``."""
    handshakes, reservations, _alerts = collect_project_collab_inbox_state(
        project_root, limit=limit, active_only=active_only, now_ts=now_ts,
    )
    return handshakes, reservations


def _format_handshake_inbox_row(rec: dict, *, viewer_redacted: bool) -> dict:
    if viewer_redacted:
        return {
            "kind": rec.get("kind"),
            "state": rec.get("state"),
            "target_interaction_mode": rec.get("target_interaction_mode"),
            "claim_occupancy": rec.get("claim_occupancy"),
            "write_set_count": len(rec.get("write_set") or ()),
            "has_pending_question": bool(rec.get("pending_question_id")),
            "redacted": True,
        }
    return {
        "handshake_id": rec.get("handshake_id"),
        "kind": rec.get("kind"),
        "state": rec.get("state"),
        "to_role": rec.get("to_role"),
        "target_interaction_mode": rec.get("target_interaction_mode"),
        "claim_occupancy": rec.get("claim_occupancy"),
        "summary": rec.get("summary"),
        "pending_question_id": rec.get("pending_question_id"),
        "write_set": list(rec.get("write_set") or ()),
    }


def _format_ledger_alert(alert: dict, *, viewer_redacted: bool) -> dict:
    if viewer_redacted:
        return {
            "code": "collab_ledger_error",
            "ledger": alert.get("ledger"),
            "reason": alert.get("reason"),
            "redacted": True,
        }
    return {
        "code": "collab_ledger_error",
        "ledger": alert.get("ledger"),
        "reason": alert.get("reason"),
        "project_root": alert.get("project_root"),
    }


def summarize_collab_action_inbox(
    project_root: Path, *, now_ts: int | None = None, limit: int = 200, viewer_redacted: bool = False,
) -> dict:
    """Build ``get_action_inbox`` collaboration fields for Dashboard ``/api/v1/inbox``."""
    all_active_hs, all_res, raw_alerts = collect_project_collab_inbox_state(
        project_root, limit=None, active_only=True, now_ts=now_ts
    )
    cap = max(1, int(limit))
    attn = sum(
        1 for h in all_active_hs
        if h.get("state") in ("input_required", "delivered")
        or h.get("claim_occupancy") == "fenced_stop_unproven"
    )
    fenced = sum(1 for h in all_active_hs if h.get("claim_occupancy") == "fenced_stop_unproven")
    reservations = [
        (
            {
                "max_permission_set": item.get("max_permission_set"),
                "created_at": item.get("created_at"),
                "redacted": True,
            }
            if viewer_redacted else {
                "next_session_id": item.get("next_session_id"),
                "from_session_id": item.get("from_session_id"),
                "max_permission_set": item.get("max_permission_set"),
                "created_at": item.get("created_at"),
            }
        )
        for item in all_res[:cap]
    ]
    handshakes = [_format_handshake_inbox_row(rec, viewer_redacted=viewer_redacted) for rec in all_active_hs[:cap]]
    alerts = [_format_ledger_alert(a, viewer_redacted=viewer_redacted) for a in raw_alerts]
    return {
        "handshakes": handshakes,
        "pending_relay_reservations": reservations,
        "ledger_alerts": alerts,
        "collaboration_summary": {
            "status": "degraded" if alerts else "ok",
            "active_handshake_count": len(all_active_hs),
            "needs_attention_handshake_count": attn,
            "fenced_writer_count": fenced,
            "pending_relay_reservation_count": len(all_res),
            "ledger_alert_count": len(alerts),
        },
    }


_VIEWER_ID_RE = re.compile(r"^(hlp|lsn|com)-[0-9a-f]{12}$")
_VIEWER_SEVERITIES = frozenset({"awaiting_owner", "info", "warning", "high", "critical", "blocker"})
_VIEWER_STATUSES = frozenset({"open", "resolved", "draft"})
_VIEWER_CHANNELS = frozenset({"paired_device_intent", "dashboard", "cli"})
_VIEWER_INTENTS = frozenset({"resolve_help_request", "set_dispatch_control"})
_VIEWER_ACTIONS = frozenset({"pause", "resume"})


def _viewer_id(val: object) -> str:
    return val if isinstance(val, str) and _VIEWER_ID_RE.fullmatch(val) else "redacted"


def _viewer_ts(val: object) -> float:
    return round(float(val), 3) if isinstance(val, (int, float)) and not isinstance(val, bool) else 0.0


def project_action_inbox_for_viewer(inbox: dict) -> dict:
    """Strict allowlist projection stripping all free-text prose, paths, and unvalidated IDs."""
    helps = [
        {
            "help_id": _viewer_id(item.get("help_id")),
            "severity": item["severity"] if item.get("severity") in _VIEWER_SEVERITIES else "awaiting_owner",
            "status": item["status"] if item.get("status") in _VIEWER_STATUSES else "unknown",
            "created_at": _viewer_ts(item.get("created_at")),
            "has_resolution": bool(item.get("resolution")),
            "redacted": True,
        }
        for item in (inbox.get("help_requests") or ()) if isinstance(item, dict)
    ]
    lessons = [
        {
            "lesson_id": _viewer_id(item.get("lesson_id")),
            "status": item["status"] if item.get("status") in _VIEWER_STATUSES else "draft",
            "verified": bool(item.get("verified", False)),
            "active": bool(item.get("active", False)),
            "recorded_at": _viewer_ts(item.get("recorded_at")),
            "redacted": True,
        }
        for item in (inbox.get("draft_lessons") or ()) if isinstance(item, dict)
    ]
    comms = [
        {
            "comm_id": _viewer_id(item.get("comm_id")),
            "recorded_at": _viewer_ts(item.get("recorded_at")),
            "source_channel": item["source_channel"] if item.get("source_channel") in _VIEWER_CHANNELS else "unknown",
            "intent_type": item["intent_type"] if item.get("intent_type") in _VIEWER_INTENTS else None,
            "action": item["action"] if item.get("action") in _VIEWER_ACTIONS else None,
            "redacted": True,
        }
        for item in (inbox.get("communications") or ()) if isinstance(item, dict)
    ]
    alerts = [
        {"code": "collab_ledger_error", "ledger": item.get("ledger"), "reason": item.get("reason"), "redacted": True}
        for item in (inbox.get("ledger_alerts") or ()) if isinstance(item, dict)
    ]
    return {
        "schema": inbox["schema"],
        "inbox_revision": inbox["inbox_revision"],
        "open_help_count": inbox["open_help_count"],
        "resolved_help_count": inbox["resolved_help_count"],
        "draft_lesson_count": inbox["draft_lesson_count"],
        "communication_count": inbox["communication_count"],
        "dispatch_state": inbox["dispatch_state"],
        "dispatch_reason": "",
        "help_requests": helps,
        "draft_lessons": lessons,
        "communications": comms,
        "git_diff": None,
        "handshakes": inbox.get("handshakes") or [],
        "pending_relay_reservations": inbox.get("pending_relay_reservations") or [],
        "ledger_alerts": alerts,
        "collaboration_summary": inbox.get("collaboration_summary") or {},
        "redacted": True,
    }
