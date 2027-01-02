"""Layer 3: Persistent per-task stage budget reservation and settlement ledger.

Atomically reserves ``cost_reserved``, ``time_reserved``, and ``count_reserved``
before external execution and settles actual consumption afterward, separating
technical ``not_started`` retries from content ``revision_count`` and ``stall_count``.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Mapping
from pathlib import Path

from synodx.policy.lifecycle.stage_review_budget import BUDGET_DIMENSIONS, evaluate_stage_budget
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.persistent_event_cursor_stream import publish_project_cursor_event
from synodx.storage.ledgers.store_locked_json import (
    atomic_write_bytes,
    canonical_digest,
    canonical_json,
    locked_file,
)

STAGE_BUDGET_LEDGER_SCHEMA = "stage-budget-ledger/1"
RESERVATION_HISTORY_CAP = 256
SETTLEMENT_OUTCOMES = frozenset({"passed", "changes_requested", "stalled", "not_started", "cancelled"})
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_LOCK_TIMEOUT_SEC = 20.0


def _valid_id(val: object) -> bool:
    return isinstance(val, str) and bool(_ID_RE.fullmatch(val))


def _nonneg_int(val: object) -> bool:
    return type(val) is int and val >= 0


def _empty_stage() -> dict:
    return {
        "cost_used": 0,
        "time_used": 0,
        "count_used": 0,
        "cost_reserved": 0,
        "time_reserved": 0,
        "count_reserved": 0,
        "revision_count": 0,
        "technical_retry_count": 0,
        "stall_count": 0,
        "consecutive_pass_count": 0,
        "reservations": {},
    }


def _ledger_target(root: Path | str, task_id: str) -> Path:
    if not _valid_id(task_id):
        raise ValueError("invalid_task_id")
    root_path = Path(root).resolve()
    reject_reparse_chain(root_path)
    rt_dir = resolve_project_runtime_dir(root_path)
    reject_reparse_chain(rt_dir)
    budget_dir = rt_dir / "stage-budgets"
    reject_reparse_chain(budget_dir)
    target = budget_dir / f"{task_id}.json"
    reject_reparse_chain(target)
    return target


def _load_unlocked(target: Path, task_id: str) -> dict:
    if not target.exists():
        return {"schema": STAGE_BUDGET_LEDGER_SCHEMA, "task_id": task_id, "revision": 0, "stages": {}}
    if is_reparse_point(target) or not target.is_file():
        raise ValueError("stage_budget_ledger_corrupt")
    raw = json.loads(target.read_text(encoding="utf-8"))
    if (not isinstance(raw, dict) or raw.get("schema") != STAGE_BUDGET_LEDGER_SCHEMA
            or raw.get("task_id") != task_id or not _nonneg_int(raw.get("revision"))
            or not isinstance(raw.get("stages"), dict)):
        raise ValueError("stage_budget_ledger_corrupt")
    return raw


def _save_unlocked(target: Path, ledger: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    reject_reparse_chain(target.parent)
    reject_reparse_chain(target)
    atomic_write_bytes(target, canonical_json(ledger).encode("utf-8"), prefix=".stage-budget-")


def _prune_reservations(reservations: dict) -> dict:
    if len(reservations) <= RESERVATION_HISTORY_CAP:
        return reservations
    active = {k: v for k, v in reservations.items() if v.get("status") == "reserved"}
    done = [(k, v) for k, v in reservations.items() if v.get("status") != "reserved"]
    done.sort(key=lambda kv: int(kv[1].get("seq", 0)))
    keep_done = max(0, RESERVATION_HISTORY_CAP - len(active))
    merged = dict(active)
    for k, v in done[-keep_done:]:
        merged[k] = v
    return merged


def read_stage_budget_totals(root: Path | str, *, task_id: str, stage: str) -> dict:
    try:
        if not _valid_id(stage):
            return _empty_stage()
        target = _ledger_target(root, task_id)
        if not target.exists():
            return _empty_stage()
        with locked_file(target, lock_error_factory=lambda: RuntimeError("stage_budget_lock_failed"), timeout_sec=_LOCK_TIMEOUT_SEC):
            ledger = _load_unlocked(target, task_id)
            entry = ledger["stages"].get(stage)
            return copy.deepcopy(entry) if isinstance(entry, dict) else _empty_stage()
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError):
        return _empty_stage()


def merge_persisted_stage_totals(root: Path | str, *, task_id: str, state: Mapping) -> dict:
    """Overlay persisted stage usage/reservations onto a read-only copy of ``state``."""
    out = dict(state)
    stage = state.get("stage")
    if not isinstance(stage, str) or not _valid_id(stage.strip()):
        return out
    persisted = read_stage_budget_totals(root, task_id=task_id, stage=stage.strip())
    for key in (
        "cost_used", "time_used", "count_used",
        "cost_reserved", "time_reserved", "count_reserved",
        "revision_count", "stall_count",
    ):
        cur = out.get(key)
        saved = persisted.get(key, 0)
        if _nonneg_int(cur) and _nonneg_int(saved) and saved > cur:
            out[key] = saved
    return out


def reserve_stage_budget_entry(
    root: Path | str,
    *,
    task_id: str,
    reservation_id: str,
    action: str,
    state: Mapping,
    policy: Mapping,
    cost_delta: int = 0,
    time_delta: int = 0,
    count_delta: int = 1,
) -> dict:
    """Atomically validate and reserve stage budget prior to external dispatch."""
    if not _valid_id(reservation_id):
        return {"ok": False, "decision": "hold", "reason": "invalid_reservation_id"}
    if not all(_nonneg_int(v) for v in (cost_delta, time_delta, count_delta)):
        return {"ok": False, "decision": "hold", "reason": "invalid_reservation_delta"}
    stage = state.get("stage") if isinstance(state, Mapping) else None
    if not isinstance(stage, str) or not _valid_id(stage.strip()):
        return {"ok": False, "decision": "hold", "reason": "invalid_state"}
    stage_id = stage.strip()
    try:
        target = _ledger_target(root, task_id)
    except (OSError, ValueError):
        return {"ok": False, "decision": "hold", "reason": "invalid_task_id"}
    deltas = {"cost": cost_delta, "time": time_delta, "count": count_delta}
    digest = canonical_digest({
        "task_id": task_id, "stage": stage_id, "reservation_id": reservation_id,
        "action": action, "deltas": deltas,
    })
    try:
        with locked_file(target, lock_error_factory=lambda: RuntimeError("stage_budget_lock_failed"), timeout_sec=_LOCK_TIMEOUT_SEC):
            ledger = _load_unlocked(target, task_id)
            st_rec = ledger["stages"].setdefault(stage_id, _empty_stage())
            existing = st_rec["reservations"].get(reservation_id)
            if existing is not None:
                if existing.get("digest") != digest:
                    return {"ok": False, "decision": "hold", "reason": "reservation_conflict"}
                return {
                    "ok": True, "decision": "allow", "reason": f"{action}_allowed",
                    "reservation_id": reservation_id, "idempotent_replay": True,
                    "ledger_revision": ledger["revision"],
                }
            candidate = dict(state)
            for key in ("cost_used", "time_used", "count_used", "revision_count", "stall_count"):
                if _nonneg_int(candidate.get(key)):
                    candidate[key] = max(candidate[key], int(st_rec.get(key, 0)))
            for dim in BUDGET_DIMENSIONS:
                r_key = f"{dim}_reserved"
                if _nonneg_int(candidate.get(r_key)):
                    candidate[r_key] = max(candidate[r_key], int(st_rec.get(r_key, 0))) + deltas[dim]
            verdict = evaluate_stage_budget(candidate, policy, action=action)
            if verdict.get("decision") != "allow":
                return {"ok": False, **verdict}
            next_rev = int(ledger["revision"]) + 1
            ledger["revision"] = next_rev
            for dim in BUDGET_DIMENSIONS:
                st_rec[f"{dim}_reserved"] = int(st_rec.get(f"{dim}_reserved", 0)) + deltas[dim]
            st_rec["reservations"][reservation_id] = {
                "status": "reserved", "action": action, "digest": digest,
                "cost": cost_delta, "time": time_delta, "count": count_delta, "seq": next_rev,
            }
            st_rec["reservations"] = _prune_reservations(st_rec["reservations"])
            _save_unlocked(target, ledger)
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError):
        return {"ok": False, "decision": "hold", "reason": "stage_budget_persist_failed"}
    publish_project_cursor_event(
        Path(root), "stage_budget_reserved",
        {"task_id": task_id, "stage": stage_id, "reservation_id": reservation_id, "revision": next_rev},
        state_revision=str(next_rev),
    )
    return {
        "ok": True, "decision": "allow", "reason": f"{action}_allowed",
        "reservation_id": reservation_id, "idempotent_replay": False, "ledger_revision": next_rev,
    }


def settle_stage_budget_entry(
    root: Path | str,
    *,
    task_id: str,
    stage: str,
    reservation_id: str,
    outcome: str,
    cost_actual: int = 0,
    time_actual: int = 0,
    count_actual: int = 1,
) -> dict:
    """Settle a prior stage budget reservation; ``not_started`` spares revision/count quota."""
    if outcome not in SETTLEMENT_OUTCOMES:
        return {"ok": False, "reason": "invalid_settlement_outcome"}
    if not _valid_id(stage) or not _valid_id(reservation_id):
        return {"ok": False, "reason": "invalid_reservation_id"}
    if not all(_nonneg_int(v) for v in (cost_actual, time_actual, count_actual)):
        return {"ok": False, "reason": "invalid_settlement_actual"}
    try:
        target = _ledger_target(root, task_id)
    except (OSError, ValueError):
        return {"ok": False, "reason": "invalid_task_id"}
    actuals = {"cost": cost_actual, "time": time_actual, "count": count_actual}
    try:
        with locked_file(target, lock_error_factory=lambda: RuntimeError("stage_budget_lock_failed"), timeout_sec=_LOCK_TIMEOUT_SEC):
            ledger = _load_unlocked(target, task_id)
            st_rec = ledger["stages"].get(stage)
            res = st_rec["reservations"].get(reservation_id) if isinstance(st_rec, dict) else None
            if not isinstance(res, dict):
                return {"ok": False, "reason": "reservation_not_found"}
            if res.get("status") != "reserved":
                if res.get("outcome") == outcome:
                    return {"ok": True, "idempotent_replay": True, "ledger_revision": ledger["revision"]}
                return {"ok": False, "reason": "reservation_already_settled"}
            for dim in BUDGET_DIMENSIONS:
                st_rec[f"{dim}_reserved"] = max(0, int(st_rec.get(f"{dim}_reserved", 0)) - int(res.get(dim, 0)))
            next_rev = int(ledger["revision"]) + 1
            ledger["revision"] = next_rev
            if outcome in ("not_started", "cancelled"):
                if outcome == "not_started":
                    st_rec["technical_retry_count"] = int(st_rec.get("technical_retry_count", 0)) + 1
                res["status"] = "released"
            else:
                for dim in BUDGET_DIMENSIONS:
                    st_rec[f"{dim}_used"] = int(st_rec.get(f"{dim}_used", 0)) + actuals[dim]
                if outcome == "passed":
                    st_rec["consecutive_pass_count"] = int(st_rec.get("consecutive_pass_count", 0)) + 1
                    st_rec["stall_count"] = 0
                else:
                    st_rec["consecutive_pass_count"] = 0
                    if res.get("action") == "revise" or outcome in ("changes_requested", "stalled"):
                        st_rec["revision_count"] = int(st_rec.get("revision_count", 0)) + 1
                    if outcome == "stalled":
                        st_rec["stall_count"] = int(st_rec.get("stall_count", 0)) + 1
                res["status"] = "settled"
            res["outcome"] = outcome
            res["seq"] = next_rev
            st_rec["reservations"] = _prune_reservations(st_rec["reservations"])
            _save_unlocked(target, ledger)
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError):
        return {"ok": False, "reason": "stage_budget_persist_failed"}
    publish_project_cursor_event(
        Path(root), "stage_budget_settled",
        {"task_id": task_id, "stage": stage, "reservation_id": reservation_id, "outcome": outcome, "revision": next_rev},
        state_revision=str(next_rev),
    )
    return {"ok": True, "idempotent_replay": False, "ledger_revision": next_rev}
