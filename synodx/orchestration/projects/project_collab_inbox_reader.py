"""Layer 4: Zero-create reader for Desktop handshakes and pending session relay reservations."""

from __future__ import annotations

import copy
import time
from pathlib import Path

from synodx.policy.quorum.role_handshake_policy import (
    TERMINAL_HANDSHAKE_STATES,
    apply_atomic_expiry_check,
)
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_role_handshakes import load_handshake_ledger
from synodx.storage.ledgers.store_session_thread_ledger import (
    load_session_ledger,
    locked_session_ledger,
)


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


def collect_project_collab_inbox_rows(
    project_root: Path, *, limit: int | None = 50, active_only: bool = False, now_ts: int | None = None,
) -> tuple[list[dict], list[dict]]:
    """Read settled handshakes and unconsumed relay reservations without creating files."""
    resolved = Path(project_root).resolve()
    rt_dir = resolve_project_runtime_dir(resolved)
    s_path, h_path = rt_dir / "session-ledger.json", rt_dir / "handshakes" / "ledger.json"
    ts = int(time.time()) if now_ts is None else int(now_ts)
    reservations: list[dict] = []
    handshakes: list[dict] = []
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
        except Exception:
            pass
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
        except Exception:
            pass
    handshakes.sort(key=_handshake_priority_key)
    reservations.sort(key=lambda r: (-int(r.get("created_at") or 0), str(r.get("next_session_id") or "")))
    if limit is None:
        return handshakes, reservations
    cap = max(1, int(limit))
    return handshakes[:cap], reservations[:cap]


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


def summarize_collab_action_inbox(
    project_root: Path, *, now_ts: int | None = None, limit: int = 200, viewer_redacted: bool = False,
) -> dict:
    """Build ``get_action_inbox`` collaboration fields for Dashboard ``/api/v1/inbox``."""
    all_active_hs, all_res = collect_project_collab_inbox_rows(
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
    return {
        "handshakes": handshakes,
        "pending_relay_reservations": reservations,
        "collaboration_summary": {
            "active_handshake_count": len(all_active_hs),
            "needs_attention_handshake_count": attn,
            "fenced_writer_count": fenced,
            "pending_relay_reservation_count": len(all_res),
        },
    }
