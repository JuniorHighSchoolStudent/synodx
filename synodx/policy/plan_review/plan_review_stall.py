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
    cycle_detected = False
    cur_id: str | None = str(plan_id or "").strip() or None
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
        if not is_head and _has_owner_stall_resume(rec):
            break
        status = _plan_converged_status(rec)
        if is_head and include_current_as_changes_requested:
            status = "changes_requested"
        if status == "changes_requested":
            consecutive += 1
            stalled_records.append(rec)
        elif status == "approved":
            break
        is_head = False
        if _has_owner_stall_resume(rec):
            break
        nxt = rec.get("supersedes")
        cur_id = nxt.strip() if isinstance(nxt, str) and nxt.strip() else None
    stalled = consecutive >= threshold
    return {
        "plan_id": str(plan_id or ""),
        "consecutive_stall_rounds": consecutive,
        "max_review_stall_rounds": threshold,
        "convergence_stalled": stalled,
        "escalation_required": stalled,
        "cycle_detected": cycle_detected,
        "lineage": lineage,
        "dedup_divergences": _dedup_divergences(stalled_records) if stalled_records else [],
    }
