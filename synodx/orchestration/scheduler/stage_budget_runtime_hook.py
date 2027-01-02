"""Layer 4: Runtime reservation and settlement hook for per-task stage budgets."""

from __future__ import annotations

import re
import time
from pathlib import Path

from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.storage.ledgers.store_stage_budget_ledger import (
    SETTLEMENT_OUTCOMES,
    reserve_stage_budget_entry,
    settle_stage_budget_entry,
)

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")


def _normalize_budget_id(raw: object, prefix: str) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if _SAFE_ID_RE.fullmatch(text):
        return text
    return f"{prefix}-{canonical_digest(text)[:32]}"


def _default_stage_policy(stage_id: str, *, max_revisions: int, max_stall: int) -> dict:
    return {
        "stage": stage_id,
        "scope": "runtime_execution",
        "version": 1,
        "cost_enabled": True,
        "cost_limit": 100_000_000,
        "time_limit": 86_400_000,
        "count_limit": 10_000,
        "max_revisions": max(1, int(max_revisions)),
        "max_stall": max(1, int(max_stall)),
        "min_independent_evidence": 1,
        "required_formal_voters": ["REVIEW-1"],
        "auto_approval_enabled": False,
    }


def _default_stage_state(stage_id: str, *, is_revision: bool) -> dict:
    return {
        "stage": stage_id,
        "scope": "runtime_execution",
        "version": 1,
        "budget_state": "valid",
        "user_authorized": True,
        "blockers": [],
        "cost_used": 0,
        "time_used": 0,
        "count_used": 0,
        "cost_reserved": 0,
        "time_reserved": 0,
        "count_reserved": 0,
        "plan_approved": True,
        "implementation_authorized": True,
        "plan_reopened": False,
        "formal_votes": [],
        "evidence": [],
        "review_comments": ["prior_review_feedback"] if is_revision else [],
        "user_revision_allowed": True,
        "revision_count": 0,
        "stall_count": 0,
    }


def begin_runtime_stage_budget(
    project_root: Path | str,
    *,
    task_id: str | None,
    stage_id: str | None,
    reservation_key: str,
    is_revision: bool = False,
    max_revisions: int = 64,
    max_stall: int = 8,
) -> dict | None:
    """Best-effort stage budget reservation before an automated plan review or wave package."""
    norm_tid = _normalize_budget_id(task_id, "task")
    norm_stage = _normalize_budget_id(stage_id, "stage")
    norm_res = _normalize_budget_id(reservation_key, "res")
    if norm_tid is None or norm_stage is None or norm_res is None:
        return None
    action = "revise" if is_revision else "submit"
    state = _default_stage_state(norm_stage, is_revision=is_revision)
    policy = _default_stage_policy(norm_stage, max_revisions=max_revisions, max_stall=max_stall)
    verdict = reserve_stage_budget_entry(
        project_root,
        task_id=norm_tid,
        reservation_id=norm_res,
        action=action,
        state=state,
        policy=policy,
        cost_delta=0,
        time_delta=0,
        count_delta=1,
    )
    if not verdict.get("ok"):
        return None
    return {
        "task_id": norm_tid,
        "stage": norm_stage,
        "reservation_id": norm_res,
        "started_mono": time.monotonic(),
    }


def finish_runtime_stage_budget(
    project_root: Path | str,
    token: dict | None,
    *,
    outcome: str,
    duration_ms: int | None = None,
    cost_units: int = 0,
) -> dict | None:
    """Settle a reservation opened by ``begin_runtime_stage_budget``."""
    if not isinstance(token, dict) or outcome not in SETTLEMENT_OUTCOMES:
        return None
    if duration_ms is None:
        elapsed_ms = max(0, int((time.monotonic() - float(token.get("started_mono", time.monotonic()))) * 1000))
    else:
        elapsed_ms = max(0, int(duration_ms))
    safe_cost = max(0, int(cost_units))
    return settle_stage_budget_entry(
        project_root,
        task_id=token["task_id"],
        stage=token["stage"],
        reservation_id=token["reservation_id"],
        outcome=outcome,
        cost_actual=safe_cost,
        time_actual=elapsed_ms,
        count_actual=1,
    )
