"""Layer 4: unified idempotent ``intent_pending_commit`` release and bounded ledger sweep."""

from __future__ import annotations

from pathlib import Path

from synodx.orchestration.mobile.mobile_task_turn_store import (
    _read_turn,
    _turn_path,
    resolve_turn_store_dir,
    turn_dir_lock,
)
from synodx.orchestration.sessions.session_intent_validation import IntentConsumerError, _stamp
from synodx.storage.ledgers.store_locked_json import atomic_write_compact_json
from synodx.storage.ledgers.store_session_thread_ledger import (
    load_session_ledger,
    locked_session_ledger,
)


def release_committed_staged_turn(
    root, *, expected_turn_id: str, expected_project_id: str, expected_intent_id: str,
    stamp: int | None = None, state_dir: Path | None = None,
) -> tuple[dict, bool]:
    """Unified idempotent release of ``intent_pending_commit`` for queued & awaiting_approval.

    Never nested inside ``locked_session_ledger``. Returns ``(turn, should_wake)`` where
    ``should_wake`` is True ONLY when a non-cancelled ``queued`` turn was actually cleared.
    """
    ts = _stamp(stamp)
    with turn_dir_lock(root, state_dir=state_dir):
        path = _turn_path(resolve_turn_store_dir(root, state_dir), expected_turn_id)
        turn = _read_turn(path, strict_corrupt=True)
        if (not isinstance(turn, dict)
                or turn.get("turn_id") != expected_turn_id
                or turn.get("project_id") != expected_project_id
                or turn.get("intent_id") != expected_intent_id):
            raise IntentConsumerError("intent_state_changed", status_code=409)
        status = turn.get("status")
        if (status in ("queued", "awaiting_approval")
                and turn.get("paused_deferred") is True
                and turn.get("pause_reason") == "intent_pending_commit"):
            turn.update(paused_deferred=False, pause_reason=None, updated_at=ts)
            atomic_write_compact_json(path, turn)
            return turn, (status == "queued" and not turn.get("cancel_requested"))
        return turn, False


def _empty_sweep() -> dict:
    return {
        "next_cursor": 0, "remaining": 0, "wrapped": True, "total": 0,
        "released_turn_ids": [], "woken_roots": [], "unresolved_targets": [], "errors": [],
    }


def reconcile_committed_staged_intents(
    source_ledger_path: Path,
    *,
    target_root_resolver,
    max_items: int = 32,
    start_cursor: int = 0,
    total_watermark: int | None = None,
    state_dir: Path | None = None,
    hub=None,
    now_ts: float | int | None = None,
) -> dict:
    """Bounded rotating-cursor sweep over ``source_ledger_path`` (zero nested locks)."""
    path, stamp = Path(source_ledger_path), _stamp(now_ts)
    if not path.is_file():
        return _empty_sweep()
    cap = max(1, int(max_items))
    with locked_session_ledger(path):
        ledger = load_session_ledger(path)
        enqueued_rows = [
            (str(r.get("enqueued_turn_id") or "").strip(),
             str(r.get("project_id") or "").strip(),
             str(r.get("intent_id") or "").strip())
            for r in ledger.get("intents") or ()
            if isinstance(r, dict) and r.get("status") == "enqueued"
            and str(r.get("enqueued_turn_id") or "").strip()
        ]
    total = len(enqueued_rows)
    if total == 0:
        return _empty_sweep()
    cursor = max(0, int(start_cursor)) % total
    end = min(total, cursor + cap)
    chunk = enqueued_rows[cursor:end]
    next_cursor = 0 if end >= total else end
    wrapped = end >= total
    effective_total = total if total_watermark is None else max(total, int(total_watermark))
    remaining = 0 if wrapped else max(0, effective_total - end)
    released, woken, unresolved, errors = [], [], [], []
    for tid, pid, iid in chunk:
        target_root = target_root_resolver(pid)
        if target_root is None:
            unresolved.append({"intent_id": iid, "project_id": pid, "turn_id": tid})
            continue
        try:
            turn, should_wake = release_committed_staged_turn(
                target_root, expected_turn_id=tid, expected_project_id=pid,
                expected_intent_id=iid, stamp=stamp, state_dir=state_dir)
            if turn.get("pause_reason") is None and turn.get("paused_deferred") is False:
                released.append(tid)
            if should_wake:
                woken.append(str(target_root))
                if hub is not None:
                    hub.wake_project(target_root)
        except Exception as exc:
            is_retryable = isinstance(exc, OSError) or isinstance(exc.__cause__, OSError)
            errors.append({
                "intent_id": iid, "project_id": pid,
                "error": getattr(exc, "code", str(exc)),
                "retryable": is_retryable,
            })
    return {
        "next_cursor": next_cursor, "remaining": remaining, "wrapped": wrapped, "total": total,
        "released_turn_ids": released, "woken_roots": woken,
        "unresolved_targets": unresolved, "errors": errors,
    }
