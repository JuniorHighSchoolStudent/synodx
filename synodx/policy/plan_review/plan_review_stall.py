"""Layer 2: pure cycle-safe convergence-stall evaluation over plan-review lineage.

Stdlib only, no filesystem IO, no Layer >= 3 imports.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence


def _norm_key(text: object) -> str:
    return " ".join(str(text or "").strip().lower().split())[:120]


def _extract_divergences(record: Mapping) -> list[dict]:
    items: list[dict] = []
    for round_key, field_keys in (
        ("r1_submissions", ("findings",)),
        ("r2_submissions", ("new_findings", "findings")),
    ):
        for sub in record.get(round_key) or ():
            if not isinstance(sub, Mapping):
                continue
            seat = str(sub.get("seat") or "")
            for fk in field_keys:
                for raw in sub.get(fk) or ():
                    if not isinstance(raw, Mapping):
                        continue
                    sev = str(raw.get("severity") or "Major")
                    if sev not in ("Blocker", "Major", "Minor"):
                        sev = "Major"
                    items.append({
                        "finding_id": str(raw.get("finding_id") or ""),
                        "severity": sev,
                        "category": str(raw.get("category") or "architecture"),
                        "seat": seat,
                        "claim": " ".join(str(raw.get("claim") or "").split())[:200],
                    })
    return items


def _dedup_divergences(records: Sequence[Mapping], *, max_items: int = 12) -> list[dict]:
    rank = {"Blocker": 0, "Major": 1, "Minor": 2}
    seen: set[tuple[str, str, str]] = set()
    unique: list[dict] = []
    for rec in records:
        for item in _extract_divergences(rec):
            key = (
                _norm_key(item["claim"]) or _norm_key(item["finding_id"]),
                item["severity"],
                _norm_key(item["category"]),
            )
            if key in seen:
                continue
            seen.add(key)
            unique.append(item)
    unique.sort(key=lambda row: (rank.get(row["severity"], 9), row["category"], row["finding_id"]))
    return unique[: max(1, int(max_items))]


def _plan_converged_status(record: Mapping) -> str | None:
    conv = record.get("convergence")
    if isinstance(conv, Mapping):
        val = conv.get("converged_status")
        if isinstance(val, str) and val:
            return val
    return None


def _has_owner_stall_resume(record: Mapping) -> bool:
    resumes = record.get("owner_stall_resumes")
    return isinstance(resumes, list) and any(
        isinstance(item, Mapping) and bool(item.get("actor_id")) and bool(item.get("reason"))
        for item in resumes
    )


def _valid_stall_rounds(value: object) -> int | None:
    if type(value) is int and 1 <= value <= 10:
        return value
    return None


def _clamp_stall_rounds(value: object, *, default: int = 3) -> int:
    if type(value) is int:
        return max(1, min(10, value))
    return default


def _open_blocker_ids(record: Mapping | None) -> list[str]:
    if not isinstance(record, Mapping):
        return []
    conv = record.get("convergence")
    if not isinstance(conv, Mapping):
        return []
    raw = conv.get("open_blocker_ids")
    if not isinstance(raw, list):
        return []
    return [str(x).strip() for x in raw if isinstance(x, str) and x.strip()]


def resolve_plan_stall_rounds(
    plan: Mapping | None,
    *,
    config_rounds: int | None = None,
    explicit_rounds: int | None = None,
) -> int:
    """Resolve effective stall threshold; bound plan value is immutable once frozen."""
    if isinstance(plan, Mapping):
        bound = _valid_stall_rounds(plan.get("effective_max_review_stall_rounds"))
        if bound is not None:
            return bound
    if config_rounds is not None:
        return _clamp_stall_rounds(config_rounds)
    if explicit_rounds is not None:
        return _clamp_stall_rounds(explicit_rounds)
    return 3


def evaluate_plan_review_stall(
    plans: Mapping,
    plan_id: str,
    *,
    max_review_stall_rounds: int = 3,
    include_current_as_changes_requested: bool = False,
) -> dict:
    """Walk ``supersedes`` lineage safely and flag convergence stall at threshold."""
    threshold = max(1, min(10, int(max_review_stall_rounds)))
    visited: set[str] = set()
    lineage: list[str] = []
    stalled_records: list[Mapping] = []
    consecutive = 0
    non_converged = 0
    count_non_conv = True
    cycle_detected = False
    head_id = str(plan_id or "").strip()
    cur_id: str | None = head_id or None
    is_head = True
    while cur_id:
        if cur_id in visited:
            cycle_detected = True
            break
        visited.add(cur_id)
        rec = plans.get(cur_id) if isinstance(plans, Mapping) else None
        if not isinstance(rec, Mapping):
            break
        lineage.append(cur_id)
        if _has_owner_stall_resume(rec):
            break
        status = _plan_converged_status(rec)
        if is_head and include_current_as_changes_requested:
            status = "changes_requested"
        state = str(rec.get("state") or "")
        if count_non_conv:
            if status in ("approved", "changes_requested"):
                count_non_conv = False
            elif status is None and state in ("frozen", "r1_blind", "r2_cross", "superseded"):
                non_converged += 1
            else:
                count_non_conv = False
        if status == "changes_requested":
            consecutive += 1
            stalled_records.append(rec)
        elif status == "approved":
            break
        is_head = False
        nxt = rec.get("supersedes")
        cur_id = nxt.strip() if isinstance(nxt, str) and nxt.strip() else None
    non_converged_stalled = non_converged >= threshold
    stalled = (consecutive >= threshold) or non_converged_stalled
    head_rec = plans.get(head_id) if isinstance(plans, Mapping) and head_id else None
    open_blockers = _open_blocker_ids(head_rec)
    if not open_blockers and not _plan_converged_status(head_rec or {}) and stalled_records:
        open_blockers = _open_blocker_ids(stalled_records[0])
    return {
        "plan_id": str(plan_id or ""),
        "consecutive_stall_rounds": consecutive,
        "consecutive_non_converged_rounds": non_converged,
        "non_converged_stalled": non_converged_stalled,
        "max_review_stall_rounds": threshold,
        "convergence_stalled": stalled,
        "escalation_required": stalled,
        "open_blocker_ids": open_blockers,
        "zero_blocker_stall": bool(stalled and not open_blockers),
        "stall_escalation_action": "pause_for_owner_decision" if stalled else "continue",
        "cycle_detected": cycle_detected,
        "lineage": lineage,
        "dedup_divergences": _dedup_divergences(stalled_records) if stalled_records else [],
    }


def evaluate_plan_stall_blocked(
    plans: Mapping,
    target_id: str,
    *,
    bound_rounds: int | None = None,
    live_rounds: int | None = None,
) -> dict:
    """Single unified predicate for stall circuit-breaker gating and owner resume."""
    clean_id = str(target_id or "").strip()
    rec = plans.get(clean_id) if isinstance(plans, Mapping) and clean_id else None
    if not isinstance(rec, Mapping):
        return {
            "blocked": False, "resumed": False, "interrupted_head": False,
            "target_plan_id": clean_id, "effective_threshold": None, "evaluation": None,
        }
    persisted = rec.get("stall_evaluation") if isinstance(rec.get("stall_evaluation"), Mapping) else {}
    b_val = _valid_stall_rounds(bound_rounds)
    if b_val is None:
        b_val = _valid_stall_rounds(rec.get("effective_max_review_stall_rounds"))
    l_val = _clamp_stall_rounds(live_rounds) if type(live_rounds) is int else None
    if b_val is not None and l_val is not None:
        eff_threshold = min(b_val, l_val)
    elif b_val is not None:
        eff_threshold = b_val
    elif l_val is not None:
        eff_threshold = l_val
    else:
        eff_threshold = _valid_stall_rounds(persisted.get("max_review_stall_rounds")) or 3
    evaluation = evaluate_plan_review_stall(plans, clean_id, max_review_stall_rounds=eff_threshold)
    if _has_owner_stall_resume(rec):
        return {
            "blocked": False, "resumed": True, "interrupted_head": False,
            "target_plan_id": clean_id, "effective_threshold": eff_threshold,
            "evaluation": evaluation,
        }
    state = str(rec.get("state") or "")
    nc_stalled = bool(evaluation.get("non_converged_stalled"))
    if state in ("frozen", "r1_blind", "r2_cross") and _plan_converged_status(rec) is None:
        return {
            "blocked": nc_stalled, "resumed": False, "interrupted_head": True,
            "target_plan_id": clean_id, "effective_threshold": eff_threshold,
            "evaluation": evaluation,
        }
    if nc_stalled and state == "superseded":
        return {
            "blocked": True, "resumed": False, "interrupted_head": True,
            "target_plan_id": clean_id, "effective_threshold": eff_threshold,
            "evaluation": evaluation,
        }
    persisted_latch = bool(
        persisted.get("escalation_required") or persisted.get("convergence_stalled")
    )
    blocked = bool(state == "changes_requested" and (evaluation.get("escalation_required") or persisted_latch))
    if blocked and not evaluation.get("escalation_required"):
        open_blockers = list(evaluation.get("open_blocker_ids") or ())
        evaluation = {
            **evaluation,
            "convergence_stalled": True,
            "escalation_required": True,
            "zero_blocker_stall": not open_blockers,
            "stall_escalation_action": "pause_for_owner_decision",
        }
    return {
        "blocked": blocked, "resumed": False, "interrupted_head": False,
        "target_plan_id": clean_id, "effective_threshold": eff_threshold,
        "evaluation": evaluation,
    }


def format_stall_escalation_message(target_id: str, gate: Mapping) -> str:
    """Format actionable circuit-breaker message pointing to owner Dashboard resume."""
    ev = gate.get("evaluation") if isinstance(gate.get("evaluation"), Mapping) else {}
    limit = gate.get("effective_threshold") or ev.get("max_review_stall_rounds", 3)
    zero_blk = bool(ev.get("zero_blocker_stall"))
    suffix = " (0 open blockers)" if zero_blk else ""
    if ev.get("non_converged_stalled"):
        shown = ev.get("consecutive_non_converged_rounds", 0)
        detail = f"{shown}/{limit} non-converged/interrupted rounds{suffix}"
    else:
        shown = ev.get("consecutive_stall_rounds", 0)
        detail = f"{shown}/{limit} rounds{suffix}"
    return (
        f"plan '{target_id}' hit convergence stall escalation ({detail}); "
        "review dedup_divergences and call owner-authenticated POST /api/v1/plan-reviews/resume-stalled "
        "before superseding"
    )
