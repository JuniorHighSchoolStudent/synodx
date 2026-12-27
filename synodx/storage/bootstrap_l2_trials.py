"""Layer 3: 自举 L2 试用槽位读写与账本汇总。

依赖 :mod:`.bootstrap_ledger_io` 的唯一写锁与账本 I/O，以及策略层校验函数。
"""

from __future__ import annotations

import copy
import time
import uuid
from decimal import Decimal

from ..bootstrap_eval_policy import (
    LESSON_STATES,
    BootstrapPolicyError,
    evaluate_trial_stop,
    validate_l2_trial_spec,
)
from .bootstrap_ledger_io import (
    _BUDGET_EPSILON,
    _now,
    _pending,
    _require_finite,
    _require_text,
    _save_ledger,
    _write_lock,
    read_bootstrap_ledger,
)


def start_l2_trial(project_root, spec: dict, *,
                   now_ts: int | None = None) -> dict:
    """校验并启动唯一的活跃 L2 可逆试用。"""
    trial = validate_l2_trial_spec(spec)
    trial["started_at"] = _now(now_ts)
    trial_id = trial["trial_id"]
    with _write_lock(project_root):
        ledger = read_bootstrap_ledger(project_root)
        active_id = ledger.get("active_trial_id")
        active = ledger["trials"].get(active_id) if isinstance(active_id, str) else None
        if isinstance(active, dict) and active.get("status") == "active":
            raise BootstrapPolicyError("active_l2_trial_exists")
        if trial_id in ledger["trials"]:
            raise BootstrapPolicyError("l2_trial_id_exists")
        ledger["active_trial_id"] = None
        ledger["trials"][trial_id] = trial
        ledger["active_trial_id"] = trial_id
        _save_ledger(project_root, ledger)
        return copy.deepcopy(trial)


def get_active_l2_trial(project_root) -> dict | None:
    """只读返回当前活跃 L2 trial 深拷贝；不存在返回 None。"""
    ledger = read_bootstrap_ledger(project_root)
    active_id = ledger.get("active_trial_id")
    if not isinstance(active_id, str):
        return None
    trial = ledger["trials"].get(active_id)
    if not isinstance(trial, dict) or trial.get("status") != "active":
        return None
    return copy.deepcopy(trial)


def _trial_expired(trial: dict, now) -> bool:
    try:
        started = float(trial.get("started_at", 0))
        ttl = float(trial.get("ttl_seconds", 0))
    except (TypeError, ValueError):
        return True
    return float(now) >= started + ttl


def reserve_l2_trial_slot(project_root, trial_id: str, *, reserved_cost: float,
                          now_ts: int | None = None) -> dict:
    """锁内原子预占一个 L2 样本槽位与预算；预算不足不破坏既有预留。"""
    clean_id = _require_text(trial_id, "trial_id")
    cost = _require_finite(reserved_cost, "invalid_reserved_cost", positive=True)
    now = _now(now_ts)
    with _write_lock(project_root):
        ledger = read_bootstrap_ledger(project_root)
        trial = ledger["trials"].get(clean_id)
        if not isinstance(trial, dict) or trial.get("status") != "active":
            return {"reserved": False, "reason": "trial_not_active"}
        expired = _trial_expired(trial, now)
        regressed = (int(trial.get("regressions", 0)) > 0
                     and trial.get("stop_on_regression") is True)
        if expired or regressed:
            stop = evaluate_trial_stop(trial, now_ts=now)
            reasons = [item for item in stop["reasons"]
                       if item in ("ttl_expired", "regression_detected")]
            reasons = reasons or list(stop["reasons"])
            trial["status"] = "stopped_auto"
            trial["stopped_at"] = now
            trial["stopped_reason"] = ",".join(reasons) or "auto_stopped"
            if ledger.get("active_trial_id") == clean_id:
                ledger["active_trial_id"] = None
            _save_ledger(project_root, ledger)
            return {"reserved": False, "reason": "trial_auto_stopped",
                    "stop_reasons": reasons}
        max_samples = int(trial.get("max_samples", 0))
        samples_used = int(trial.get("samples_used", 0))
        reserved_samples = int(trial.get("reserved_samples", 0))
        budget_cap = Decimal(str(trial["budget_cap"]))
        budget_used = Decimal(str(trial["budget_used"]))
        reserved_budget = Decimal(str(trial["reserved_budget"]))
        cost_dec = Decimal(str(cost))
        remaining_samples = max(0, max_samples - samples_used - reserved_samples)
        remaining_budget = budget_cap - budget_used - reserved_budget
        if remaining_budget < 0:
            remaining_budget = Decimal(0)
        if samples_used + reserved_samples + 1 > max_samples \
                or budget_used + reserved_budget + cost_dec > budget_cap + _BUDGET_EPSILON:
            return {
                "reserved": False,
                "reason": "insufficient_trial_budget_or_samples",
                "remaining_samples": remaining_samples,
                "remaining_budget": float(remaining_budget),
            }
        reservations = trial["active_reservations"]
        reservation_id = f"res-{uuid.uuid4().hex}"
        while reservation_id in reservations:
            reservation_id = f"res-{uuid.uuid4().hex}"
        reservations[reservation_id] = {
            "reserved_cost": cost,
            "reserved_at": now,
        }
        trial["reserved_samples"] = reserved_samples + 1
        trial["reserved_budget"] = float(reserved_budget + cost_dec)
        _save_ledger(project_root, ledger)
        return {
            "reserved": True,
            "reservation_id": reservation_id,
            "reserved_cost": cost,
            "trial": copy.deepcopy(trial),
        }


def settle_l2_trial_slot(project_root, trial_id: str, reservation_id: str, *,
                         actual_cost: float | None, regressed: bool = False,
                         now_ts: int | None = None) -> dict:
    """锁内结算预占槽位；未知实际成本按预留成本保守记账，必要时自动停止。"""
    clean_id = _require_text(trial_id, "trial_id")
    clean_reservation = _require_text(reservation_id, "reservation_id")
    if actual_cost is not None:
        actual_cost = _require_finite(actual_cost, "invalid_cost", non_negative=True)
    if not isinstance(regressed, bool):
        raise BootstrapPolicyError("invalid_regressed")
    now = _now(now_ts)
    with _write_lock(project_root):
        ledger = read_bootstrap_ledger(project_root)
        trial = ledger["trials"].get(clean_id)
        reservations = trial.get("active_reservations") if isinstance(trial, dict) else None
        if (not isinstance(trial, dict) or not isinstance(reservations, dict)
                or clean_reservation not in reservations):
            raise BootstrapPolicyError("unknown_reservation_id")
        entry = reservations.pop(clean_reservation)
        cost_value = entry.get("reserved_cost") if isinstance(entry, dict) else None
        reserved_cost = _require_finite(cost_value, "invalid_reserved_cost", non_negative=True)
        reserved_samples = max(0, int(trial.get("reserved_samples", 0)) - 1)
        reserved_budget = Decimal(str(trial["reserved_budget"])) - Decimal(
            str(reserved_cost))
        if reserved_budget < 0:
            reserved_budget = Decimal(0)
        if actual_cost is None:
            charged = reserved_cost
            accounting = "conservative_upper_bound"
        else:
            charged = float(actual_cost)
            accounting = "actual"
        trial["reserved_samples"] = reserved_samples
        trial["reserved_budget"] = float(reserved_budget)
        trial["budget_used"] = float(
            Decimal(str(trial["budget_used"])) + Decimal(str(charged)))
        trial["samples_used"] = int(trial.get("samples_used", 0)) + 1
        if regressed:
            trial["regressions"] = int(trial.get("regressions", 0)) + 1
        stop = evaluate_trial_stop(trial, now_ts=now)
        reasons = list(stop["reasons"])
        if trial.get("status") == "active":
            regression_stop = (int(trial.get("regressions", 0)) > 0
                               and trial.get("stop_on_regression") is True)
            cap_reached = ("max_samples_reached" in reasons
                           or "budget_cap_reached" in reasons)
            if stop["expired"] or regression_stop or (reserved_samples == 0 and cap_reached):
                trial["status"] = "stopped_auto"
                trial["stopped_at"] = now
                active_reasons = [item for item in reasons if item != "trial_not_active"]
                trial["stopped_reason"] = ",".join(active_reasons) or "auto_stopped"
                if ledger.get("active_trial_id") == clean_id:
                    ledger["active_trial_id"] = None
        _save_ledger(project_root, ledger)
        status = trial.get("status")
        return {
            "settled": True,
            "trial_id": clean_id,
            "reservation_id": clean_reservation,
            "cost_accounting": accounting,
            "charged_cost": charged,
            "actual_cost": None if actual_cost is None else float(actual_cost),
            "samples_used": trial["samples_used"],
            "budget_used": trial["budget_used"],
            "regressions": int(trial.get("regressions", 0)),
            "status": status,
            "trial_status": status,
            "should_stop": bool(stop["should_stop"]),
            "stop_reasons": reasons,
            "expired": bool(stop["expired"]),
            "trial": copy.deepcopy(trial),
        }


def stop_or_rollback_l2_trial(project_root, trial_id: str, *, reason: str,
                              rollback: bool = True, now_ts: int | None = None) -> dict:
    """锁内手动停止或回滚试用并返回回滚基线快照。"""
    clean_id = _require_text(trial_id, "trial_id")
    if not isinstance(rollback, bool):
        raise BootstrapPolicyError("invalid_rollback")
    now = _now(now_ts)
    status = "rolled_back" if rollback else "stopped_manual"
    reason_text = "" if reason is None else str(reason)
    with _write_lock(project_root):
        ledger = read_bootstrap_ledger(project_root)
        trial = ledger["trials"].get(clean_id)
        if not isinstance(trial, dict):
            raise BootstrapPolicyError("trial_not_found")
        trial["status"] = status
        trial["stopped_reason"] = reason_text
        trial["stopped_at"] = now
        if ledger.get("active_trial_id") == clean_id:
            ledger["active_trial_id"] = None
        _save_ledger(project_root, ledger)
        snapshot = copy.deepcopy(trial.get("baseline_snapshot", {}))
        return {
            "trial_id": clean_id,
            "status": status,
            "stopped_reason": reason_text,
            "stopped_at": now,
            "baseline_snapshot": snapshot,
            "trial": copy.deepcopy(trial),
        }


def _trial_summary(trial_id: str, trial: dict, now) -> dict:
    stop = evaluate_trial_stop(trial, now_ts=now)
    return {
        "trial_id": trial_id,
        "status": trial.get("status"),
        "samples_used": int(trial.get("samples_used", 0)),
        "reserved_samples": int(trial.get("reserved_samples", 0)),
        "max_samples": int(trial.get("max_samples", 0)),
        "budget_used": float(trial.get("budget_used", 0.0)),
        "reserved_budget": float(trial.get("reserved_budget", 0.0)),
        "budget_cap": float(trial.get("budget_cap", 0.0)),
        "regressions": int(trial.get("regressions", 0)),
        "started_at": trial.get("started_at"),
        "ttl_seconds": trial.get("ttl_seconds"),
        "expired": bool(stop["expired"]),
        "remaining_samples": stop["remaining_samples"],
        "remaining_budget": stop["remaining_budget"],
    }


def get_bootstrap_summary(project_root, *, now_ts: int | None = None) -> dict:
    """只读零创建汇总账本状态与活动/历史 trial。"""
    ledger = read_bootstrap_ledger(project_root)
    now = _now(now_ts) if now_ts is not None else time.time()
    observations = ledger["observations"]
    lesson_counts = {state: 0 for state in LESSON_STATES}
    for lesson in ledger["lessons"].values():
        state = lesson.get("state") if isinstance(lesson, dict) else None
        if state in lesson_counts:
            lesson_counts[state] += 1
    evals = ledger["holdout_evals"]
    promoted_count = sum(
        1 for item in evals
        if isinstance(item, dict) and item.get("promoted") is True)
    pass_rate = None if not evals else round(promoted_count / len(evals), 6)
    trial_rows = []
    for trial_id in sorted(ledger["trials"]):
        trial = ledger["trials"][trial_id]
        if isinstance(trial, dict):
            trial_rows.append(_trial_summary(trial_id, trial, now))
    active_id = ledger.get("active_trial_id")
    active_row = next(
        (row for row in trial_rows
         if row["trial_id"] == active_id and row["status"] == "active"),
        None)
    ingested = ledger.get("ingested_evidence_digest")
    consumed = ledger.get("consumed_evidence_digest")
    return {
        "observation_count": len(observations),
        "observations": len(observations),
        "total_observations": len(observations),
        "lesson_counts": dict(lesson_counts),
        "lessons_by_state": dict(lesson_counts),
        "lesson_total": sum(lesson_counts.values()),
        "holdout_eval_count": len(evals),
        "holdout_evals": len(evals),
        "holdout_promoted_count": promoted_count,
        "holdout_pass_rate": pass_rate,
        "ingested_evidence_digest": ingested,
        "consumed_evidence_digest": consumed,
        "has_pending_evidence": _pending(ledger),
        "active_trial_id": active_row["trial_id"] if active_row else None,
        "active_trial": active_row,
        "active_l2_trial": active_row,
        "trials": trial_rows,
        "trial_count": len(trial_rows),
        "historical_trials": [
            row for row in trial_rows if row["status"] != "active"],
    }
