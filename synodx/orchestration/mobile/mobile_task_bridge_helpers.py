"""Extracted submodule ``mobile_task_bridge_helpers`` from ``mobile_task_bridge.py``."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.policy.routing.scheduler_priority_queue import (
    SchedulerPriorityQueueError,
    normalize_priority_queue_policy,
)


__all__ = ("MobileTaskBridge", "build_turn_prompt", "load_turn_executors",
           "resolve_turn_executors_path", "run_declarative_executor", "select_turn_executor")


_PRIORITY_POLICY_KEYS = ("scheduler_priority_queue", "priority_queue_policy", "priority_queue")


def _extract_priority_policy(config):
    if isinstance(config, Mapping):
        for key in _PRIORITY_POLICY_KEYS:
            value = config.get(key)
            if value is not None:
                return value
    return None


def _read_json_object(path) -> dict | None:
    try:
        raw = Path(path).read_text(encoding="utf-8-sig")
        payload = json.loads(raw)
    except (OSError, UnicodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _raw_priority_policy(project_root, config_paths):
    root = Path(project_root)
    paths = config_paths if isinstance(config_paths, Mapping) else {}
    candidates = []
    if paths.get("project_config_path"):
        candidates.append(Path(paths["project_config_path"]))
    candidates.append(root / "coordination" / "project-config.json")
    candidates.append(root / ".synodx" / "project-config.json")
    try:
        candidates.append(resolve_project_runtime_dir(root) / "project-config.json")
    except (OSError, ValueError):
        pass
    seen = set()
    for path in candidates:
        marker = str(path)
        if marker in seen:
            continue
        seen.add(marker)
        raw = _extract_priority_policy(_read_json_object(path))
        if raw is not None:
            return raw
    return None


def _normalize_priority_policy(raw) -> dict:
    try:
        return normalize_priority_queue_policy(raw)
    except SchedulerPriorityQueueError:
        return normalize_priority_queue_policy({"enabled": False})


_PRIORITY_ALIASES = {
    "P0": "human_unblock", "P1": "checkpoint_resume",
    "P2": "execution_wave", "P3": "background_gc",
}


def _priority_item(item: dict) -> dict:
    row = dict(item)
    cls = row.get("priority_class")
    if isinstance(cls, str) and cls in _PRIORITY_ALIASES:
        row["priority_class"] = _PRIORITY_ALIASES[cls]
    return row
