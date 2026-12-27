"""Layer 3: 自举经验账本观测归集与经验状态机记录。

依赖 :mod:`.bootstrap_ledger_io` 的唯一写锁与账本 I/O，以及策略层校验函数。
"""

from __future__ import annotations

import copy

from synodx.policy.lifecycle.bootstrap_eval_policy import LESSON_STATES, BootstrapPolicyError, normalize_lesson, normalize_observation, project_citation_only_entry, validate_lesson_transition
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.storage.ledgers.bootstrap_ledger_io import _pending, _require_text, _save_ledger, _write_lock, read_bootstrap_ledger


def append_observations(project_root, observations: list[dict], *,
                        now_ts: int | None = None) -> dict:
    """锁内按 ``event_id`` 幂等追加观测；仅新事件推进 ingested 摘要。"""
    if not isinstance(observations, (list, tuple)):
        raise BootstrapPolicyError("invalid_observations")
    normalized = []
    for record in observations:
        data = dict(record) if isinstance(record, dict) else record
        if isinstance(data, dict) and now_ts is not None and not data.get("observed_at"):
            data["observed_at"] = now_ts
        normalized.append(normalize_observation(data))
    with _write_lock(project_root):
        ledger = read_bootstrap_ledger(project_root)
        seen = set(ledger["seen_event_ids"])
        added = 0
        skipped = 0
        for observation in normalized:
            event_id = observation["event_id"]
            if event_id in seen:
                skipped += 1
                continue
            seen.add(event_id)
            ledger["seen_event_ids"].append(event_id)
            ledger["observations"].append(observation)
            added += 1
        if added:
            ledger["seen_event_ids"].sort()
            ledger["ingested_evidence_digest"] = canonical_digest(
                ledger["seen_event_ids"])
            _save_ledger(project_root, ledger)
        return {
            "added": added,
            "skipped_duplicates": skipped,
            "total_observations": len(ledger["observations"]),
            "ingested_evidence_digest": ledger.get("ingested_evidence_digest"),
            "consumed_evidence_digest": ledger.get("consumed_evidence_digest"),
        }


def mark_evidence_consumed(project_root, digest: str, *,
                           now_ts: int | None = None) -> dict:
    """锁内标记当前 ingested 证据摘要已被消费。"""
    clean = _require_text(digest, "evidence_digest")
    with _write_lock(project_root):
        ledger = read_bootstrap_ledger(project_root)
        ledger["consumed_evidence_digest"] = clean
        _save_ledger(project_root, ledger)
        return {
            "ingested_evidence_digest": ledger.get("ingested_evidence_digest"),
            "consumed_evidence_digest": clean,
            "has_pending_evidence": _pending(ledger),
        }


def upsert_lesson(project_root, lesson: dict, *,
                  now_ts: int | None = None) -> dict:
    """锁内新增或按状态机推进经验，强制 ``citation_only: True``。"""
    normalized = normalize_lesson(lesson)
    lesson_id = normalized["lesson_id"]
    with _write_lock(project_root):
        ledger = read_bootstrap_ledger(project_root)
        existing = ledger["lessons"].get(lesson_id)
        if isinstance(existing, dict):
            validate_lesson_transition(existing.get("state"), normalized["state"])
            if not normalized.get("created_at"):
                normalized["created_at"] = existing.get("created_at", "")
        if now_ts is not None:
            normalized["updated_at"] = now_ts
            if not normalized.get("created_at"):
                normalized["created_at"] = now_ts
        normalized = project_citation_only_entry(normalized)
        ledger["lessons"][lesson_id] = normalized
        _save_ledger(project_root, ledger)
        return copy.deepcopy(normalized)


def transition_lesson_state(project_root, lesson_id: str, new_state: str, *,
                            reason: str = "", now_ts: int | None = None) -> dict:
    """锁内显式执行经验状态转移。"""
    clean_id = _require_text(lesson_id, "lesson_id")
    if new_state not in LESSON_STATES:
        raise BootstrapPolicyError("invalid_lesson_transition")
    with _write_lock(project_root):
        ledger = read_bootstrap_ledger(project_root)
        existing = ledger["lessons"].get(clean_id)
        if not isinstance(existing, dict):
            raise BootstrapPolicyError("lesson_not_found")
        validate_lesson_transition(existing.get("state"), new_state)
        updated = project_citation_only_entry(existing)
        updated["state"] = new_state
        if now_ts is not None:
            updated["updated_at"] = now_ts
        if reason:
            updated["transition_reason"] = str(reason)
        ledger["lessons"][clean_id] = updated
        _save_ledger(project_root, ledger)
        return copy.deepcopy(updated)


def list_lessons(project_root, *, state: str | None = None) -> list[dict]:
    """只读列出经验；每条均经 citation-only 投影。"""
    if state is not None and state not in LESSON_STATES:
        raise BootstrapPolicyError("invalid_lesson_state")
    ledger = read_bootstrap_ledger(project_root)
    entries = []
    for lesson in ledger["lessons"].values():
        if not isinstance(lesson, dict):
            continue
        if state is not None and lesson.get("state") != state:
            continue
        entries.append(project_citation_only_entry(lesson))
    entries.sort(key=lambda item: str(item.get("lesson_id", "")))
    return entries
