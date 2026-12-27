"""Layer 2: pure scheduler priority queue classification and aging.

Stdlib only, no filesystem or network IO, and no Layer >= 3 imports.
"""

from __future__ import annotations

import math
from collections.abc import Mapping

PRIORITY_CLASSES = (
    "human_unblock",
    "audit_closeout",
    "checkpoint_resume",
    "session_rotation",
    "execution_wave",
    "background_gc",
)

PRIORITY_RANKS = {
    "human_unblock": 0,
    "audit_closeout": 0,
    "checkpoint_resume": 1,
    "session_rotation": 1,
    "execution_wave": 2,
    "background_gc": 3,
}

DEFAULT_PRIORITY_QUEUE_POLICY = {
    "enabled": True,
    "aging_sec": 300,
    "max_aging_boost": 1,
}

_POLICY_KEYS = frozenset(DEFAULT_PRIORITY_QUEUE_POLICY)
_DEFAULT_RANK = PRIORITY_RANKS["execution_wave"]


class SchedulerPriorityQueueError(ValueError):
    """Priority queue policy failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(message or code)


def _finite_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


def normalize_priority_queue_policy(raw=None) -> dict:
    """Validate queue policy fields, failing closed on malformed input."""
    if raw is None:
        return dict(DEFAULT_PRIORITY_QUEUE_POLICY)
    if not isinstance(raw, Mapping):
        raise SchedulerPriorityQueueError("priority_queue_policy_invalid")
    if set(raw) - _POLICY_KEYS:
        raise SchedulerPriorityQueueError("priority_queue_policy_unknown_field")
    enabled = raw.get("enabled", DEFAULT_PRIORITY_QUEUE_POLICY["enabled"])
    if type(enabled) is not bool:
        raise SchedulerPriorityQueueError("priority_queue_policy_invalid")
    aging_sec = raw.get("aging_sec", DEFAULT_PRIORITY_QUEUE_POLICY["aging_sec"])
    if not _finite_number(aging_sec) or aging_sec < 0:
        raise SchedulerPriorityQueueError("priority_queue_policy_invalid")
    max_aging_boost = raw.get(
        "max_aging_boost", DEFAULT_PRIORITY_QUEUE_POLICY["max_aging_boost"])
    if type(max_aging_boost) is not int or max_aging_boost < 0:
        raise SchedulerPriorityQueueError("priority_queue_policy_invalid")
    return {
        "enabled": enabled,
        "aging_sec": aging_sec,
        "max_aging_boost": max_aging_boost,
    }


def _copy_items_unchanged(items) -> list[dict]:
    if items is None or isinstance(items, (str, bytes, Mapping)):
        raise SchedulerPriorityQueueError("priority_queue_items_invalid")
    try:
        raw_items = list(items)
    except TypeError:
        raise SchedulerPriorityQueueError(
            "priority_queue_items_invalid") from None
    result = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            raise SchedulerPriorityQueueError("priority_queue_item_invalid")
        result.append(dict(item))
    return result


def _base_rank(item: Mapping) -> int:
    priority_class = item.get("priority_class")
    if not isinstance(priority_class, str):
        return _DEFAULT_RANK
    return PRIORITY_RANKS.get(priority_class, _DEFAULT_RANK)


def _enqueued_at(item: Mapping, now_value: float) -> float:
    value = item.get("enqueued_at")
    if value is None:
        return now_value
    if not _finite_number(value):
        raise SchedulerPriorityQueueError(
            "priority_queue_enqueued_at_invalid")
    return float(value)


def _fifo_index(item: Mapping, index: int) -> float:
    seq = item.get("seq")
    if seq is not None:
        if not _finite_number(seq):
            raise SchedulerPriorityQueueError("priority_queue_seq_invalid")
        return float(seq)
    return float(index)


def _effective_rank(base: int, wait_sec: float,
                    policy: Mapping) -> tuple[int, int]:
    if base == 0:
        return 0, 0
    aging_sec = policy["aging_sec"]
    if aging_sec > 0:
        elapsed_boost = int(wait_sec // aging_sec)
        boost = min(policy["max_aging_boost"], max(0, elapsed_boost))
    else:
        boost = 0
    effective = max(1, base - boost)
    return effective, boost


def rank_scheduler_queue(items, *, now_ts: int | float,
                         policy: dict | None = None) -> list[dict]:
    """Return deterministic queue order with an exact disabled fallback."""
    norm = normalize_priority_queue_policy(policy)
    if norm["enabled"] is False:
        return _copy_items_unchanged(items)
    if not _finite_number(now_ts):
        raise SchedulerPriorityQueueError("priority_queue_now_ts_invalid")
    if items is None or isinstance(items, (str, bytes, Mapping)):
        raise SchedulerPriorityQueueError("priority_queue_items_invalid")
    try:
        raw_items = list(items)
    except TypeError:
        raise SchedulerPriorityQueueError(
            "priority_queue_items_invalid") from None
    now_value = float(now_ts)
    decorated = []
    for index, item in enumerate(raw_items):
        if not isinstance(item, Mapping):
            raise SchedulerPriorityQueueError("priority_queue_item_invalid")
        row = dict(item)
        base = _base_rank(row)
        enqueued_at = _enqueued_at(row, now_value)
        wait_sec = max(0.0, now_value - enqueued_at)
        effective, boost = _effective_rank(base, wait_sec, norm)
        sort_key = (
            effective,
            base,
            enqueued_at,
            _fifo_index(row, index),
            index,
        )
        row["effective_priority_rank"] = effective
        row["base_priority_rank"] = base
        row["aging_boost"] = boost
        decorated.append((sort_key, row))
    decorated.sort(key=lambda entry: entry[0])
    return [entry[1] for entry in decorated]
