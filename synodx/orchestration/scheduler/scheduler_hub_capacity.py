"""Layer 4: 枢纽共享池容量扫描与双约束准入（含损坏隔离占用保留）。"""
from __future__ import annotations

from pathlib import Path

from synodx.orchestration.mobile.mobile_task_turn_isolation import IsolationError, get_active_isolation, isolate_orphan_turn
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError, iter_active_turns, resolve_turn_store_dir

CORRUPT_SCAN_REASON = "recovery_scan_corrupt_or_unreadable"


def _limit(table, pool: str, fallback: int) -> int:
    value = table.get(pool) if isinstance(table, dict) else None
    if type(value) is int and value >= 0:
        return value
    return fallback


def _held_floor(project_id: str, held_items) -> dict[str, int]:
    floors: dict[str, int] = {}
    for (pid, pool), count in (held_items or {}).items():
        if pid == project_id:
            floors[pool] = max(floors.get(pool, 0), count)
    return floors


def _apply_isolation_floor(isolation: dict | None, floors: dict[str, int]) -> bool:
    if not isinstance(isolation, dict):
        return False
    pool = str(isolation.get("pool_id") or "")
    if pool:
        floors[pool] = max(floors.get(pool, 0), 1)
    return not pool or bool(isolation.get("unknown_pool_occupancy"))


def _merge_running_counts(rows: list[dict], counts: dict[str, int]) -> bool:
    blocked, running = False, {}
    for row in rows:
        if row.get("status") != "running":
            continue
        pool = str(row.get("selected_pool") or "")
        if not pool:
            blocked = True
            continue
        running[pool] = running.get(pool, 0) + 1
    for pool, count in running.items():
        counts[pool] = max(counts.get(pool, 0), count)
    return blocked


def persist_corrupt_isolation(project_id: str, root, turns_dir, isolation) -> bool:
    existing_pool = isolation.get("pool_id") if isinstance(isolation, dict) else None
    try:
        isolate_orphan_turn(
            turns_dir,
            {"turn_id": "corrupt_scan", "worktree_path": str(root),
             "selected_pool": existing_pool},
            project_id=project_id, reason=CORRUPT_SCAN_REASON,
            unknown_pool_occupancy=True)
        return False
    except (OSError, IsolationError):
        return True


def isolate_corrupt_scan(project_id: str, root, state_dir=None) -> bool:
    try:
        turns_dir = resolve_turn_store_dir(Path(root), state_dir)
        isolation = get_active_isolation(turns_dir)
        return persist_corrupt_isolation(project_id, root, turns_dir, isolation)
    except IsolationError:
        return True


def has_runnable_rows(rows) -> bool:
    return any(row.get("status") == "queued" and not row.get("cancel_requested")
               and not (row.get("paused_deferred") and row.get("pause_reason")) for row in rows)


def scan_project_occupancy(project_id: str, root, *, state_dir=None, held_items=None) -> dict:
    """扫描单项目活动回合与持久隔离占用；损坏扫描保留已持久 pool_id 与 held 占位。"""
    root_path = Path(root)
    turns_dir = resolve_turn_store_dir(root_path, state_dir)
    floors = _held_floor(project_id, held_items)
    blocked = False
    isolation = None
    try:
        isolation = get_active_isolation(turns_dir)
    except IsolationError:
        blocked = True
    if _apply_isolation_floor(isolation, floors):
        blocked = True
    counts = dict(floors)
    try:
        rows = iter_active_turns(root_path, state_dir=state_dir, strict_corrupt=True)
    except TaskTurnError:
        failed = persist_corrupt_isolation(project_id, root_path, turns_dir, isolation)
        return {"pools": counts, "rows": [], "blocked": True, "persist_failed": failed}
    if _merge_running_counts(rows, counts):
        blocked = True
    return {"pools": counts, "rows": rows, "blocked": blocked, "persist_failed": False}


def check_pool_admission(pool: str, hub_config: dict, project_config: dict, *,
                         state: dict, busy: dict, project_id: str,
                         max_projects: int, fallback: int) -> bool:
    """双约束准入：最大并发项目、枢纽池上限与项目池上限同时满足才放行。"""
    if not pool or project_id in state["blocked"]:
        return False
    active = {pid for pid, _pool in state["project"]}
    active.update(pid for pid, is_busy in busy.items() if is_busy)
    if project_id not in active and len(active) >= max_projects:
        return False
    hub_pool = hub_config.get("pool_concurrency_limits") or {}
    if state["total"].get(pool, 0) >= _limit(hub_pool, pool, fallback):
        return False
    project_pool = project_config.get("pool_concurrency_limits") or {}
    return state["project"].get((project_id, pool), 0) < _limit(project_pool, pool, fallback)
