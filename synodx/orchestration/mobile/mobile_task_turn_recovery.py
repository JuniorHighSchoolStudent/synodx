"""Layer 4: Three-state restart reconciliation and branch pause helpers for mobile task turns."""

from __future__ import annotations

from collections.abc import Callable, Container
from pathlib import Path


def pause_scope_matches(current: dict, failed_turn: dict, safe_failed: str) -> bool:
    """Only subsequent, unpaused queued turns in the same fanout branch pause on unproven failure."""
    turn_id = current.get("turn_id")
    if not isinstance(turn_id, str) or turn_id == safe_failed:
        return False
    if current.get("status") != "queued" or current.get("paused_deferred"):
        return False
    if float(current.get("created_at") or 0.0) < float(failed_turn.get("created_at") or 0.0):
        return False
    fanout_id = failed_turn.get("fanout_id")
    return not fanout_id or current.get("fanout_id") == fanout_id


def reconcile_running_turn(
    directory: Path,
    current: dict,
    *,
    stamp: float,
    merge_fn: Callable[[dict, dict, float], dict],
    terminal_states: Container[str],
    on_orphan=None,
    max_not_started_retries: int = 2,
) -> tuple[dict | None, bool]:
    """Classify an interrupted ``running`` turn into (1) applied, (2) not_started, or (3) unknown."""
    if current.get("qualified_stop_proven") is True:
        settled = current.get("settled_status")
        if settled in terminal_states:
            merged = merge_fn(current, {
                "status": settled,
                "finished_at": current.get("finished_at") or stamp,
                "recovery_disposition": "backfilled_applied",
            }, stamp)
            return merged, False
        return None, False
    if current.get("process_spawned") is False:
        retries = int(current.get("not_started_retry_count") or 0)
        if not current.get("cancel_requested") and retries < max(0, int(max_not_started_retries)):
            merged = merge_fn(current, {
                "status": "queued",
                "not_started_retry_count": retries + 1,
                "recovery_disposition": "requeued_not_started",
                "process_spawned": None,
                "launch_intent_at": None,
                "error_code": None,
                "finished_at": None,
            }, stamp)
            return merged, False
        term = "cancelled" if current.get("cancel_requested") else "failed"
        err = current.get("error_code") or (
            "cancelled_by_user" if term == "cancelled" else "not_started_retry_exhausted"
        )
        merged = merge_fn(current, {
            "status": term,
            "error_code": err,
            "finished_at": stamp,
            "recovery_disposition": "failed_not_started_exhausted",
        }, stamp)
        return merged, False
    if callable(on_orphan):
        on_orphan(directory, current)
    patch = {
        "status": "failed",
        "error_code": "interrupted_on_restart",
        "finished_at": stamp,
        "recovery_disposition": "isolated_unknown_inflight",
    }
    if callable(on_orphan) or current.get("isolation_triggered"):
        patch["isolation_triggered"] = True
    return merge_fn(current, patch, stamp), True
