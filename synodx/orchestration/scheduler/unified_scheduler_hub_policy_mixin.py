"""Extracted submodule ``unified_scheduler_hub_policy_mixin`` from ``unified_scheduler_hub.py``."""

from __future__ import annotations

import os
import time
from collections.abc import Mapping
from pathlib import Path
from synodx.orchestration.scheduler import scheduler_hub_capacity as capacity
from synodx.orchestration.mobile.mobile_task_bridge import MobileTaskBridge
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError, resolve_turn_store_dir
from synodx.orchestration.projects.project_capability_matrix import fallback_runtime_paths
from synodx.storage.fencing.scheduler_instance_lease import (
    acquire_or_renew_lease,
    is_lease_current,
    record_child_process,
    remove_child_process,
)
from synodx.policy.routing.scheduler_priority_queue import rank_scheduler_queue
from synodx.orchestration.scheduler.scheduler_hub_helpers import (
    DEFAULT_MAX_PROJECTS,
    _LEASE_ERRORS,
    _extract_priority_policy,
    _persisted_lease_epoch,
    _has_persisted_lease_files,
    _raw_priority_policy,
    _normalize_priority_policy,
    _priority_item,
    _Project,
)


class UnifiedSchedulerHubPolicyMixin:
    """Mixin for UnifiedSchedulerHub (unified_scheduler_hub_policy_mixin)."""

    def _register(self, entry: dict) -> None:
        project_id, raw = str(entry.get("project_id") or "").strip(), entry.get("target_root") or ""
        if not project_id or not str(raw).strip():
            return
        project = _Project()
        project.project_id, project.root = project_id, Path(str(raw))
        project.mode, project.config_path = str(entry.get("mode") or "observe"), entry.get("config_path") or None
        project.bridge, self._projects[project_id] = self._bridge(project), project

    def register_project(self, entry: dict) -> bool:
        with self._lock:
            project_id, raw = str(entry.get("project_id") or "").strip(), str(entry.get("target_root") or "").strip()
            if not project_id or not raw or project_id in self._projects:
                return False
            self._register(entry)
            project = self._projects[project_id]
            if self._running:
                if self._distributed_lease:
                    self._acquire_lease(project)
                project.bridge.start()
            return True

    def _is_primary(self, project: _Project) -> bool:
        return project.root.resolve() == self._primary.resolve()

    def _project_config_path(self, project: _Project | None):
        explicit = self._paths.get("project_config_path")
        return explicit if project is None else ((explicit or project.config_path) if self._is_primary(project) else project.config_path)

    def _bridge(self, project: _Project) -> MobileTaskBridge:
        pid, rev = project.project_id, self._revision_fn
        live = lambda: rev(self._projects[pid].root) if callable(rev) else None
        paths = {**self._paths, "project_config_path": self._project_config_path(project)}
        fallbacks = (fallback_runtime_paths("turn-executors.json", global_config_path=self._paths.get("global_config_path"), primary_root=self._primary, target_root=project.root) if self._state_dir is None else ())
        lease = {"lease_fence_fn": lambda: self._lease_current(pid), "child_process_hook": lambda action, **kw: self._child_hook(pid, action, **kw)} if self._distributed_lease else {}
        return MobileTaskBridge(project.root, state_dir=self._state_dir, executor_fn=self._executor_fn, event_sink=self._event_sink, hub_paced=True, project_id=pid, project_mode=project.mode, live_revision_fn=live, **paths, **lease, fallback_executor_paths=fallbacks,
            lease_epoch_fn=lambda: (self._leases.get(pid) or {}).get("epoch"),
            pool_acquirer=lambda pool: self._acquire(pid, pool), pool_releaser=lambda pool: self._release(pid, pool), isolation_latch_fn=lambda code="": self._latch(pid, code))

    def matches_project_identity(self, project_root, project_id: str) -> bool:
        """纯内存身份核对：绝不调 ``bridge.status()``、绝不取 ``bridge._guard``，供路由层避免锁序成环。"""
        wanted = str(project_id or "").strip()
        try:
            resolved = str(Path(project_root).resolve()) if project_root is not None else ""
        except (OSError, ValueError, TypeError):
            return False
        return bool(wanted and resolved) and any(p.project_id == wanted and str(p.root.resolve()) == resolved for p in self._projects.values())

    def _lease_current(self, project_id: str) -> bool:
        lease = self._leases.get(project_id)
        try:
            return lease is not None and is_lease_current(resolve_turn_store_dir(self._projects[project_id].root, self._state_dir), project_id=project_id, instance_id=self._instance_id, epoch=lease["epoch"])
        except _LEASE_ERRORS:
            return False

    def _acquire_lease(self, project: _Project) -> None:
        try:
            self._leases[project.project_id] = acquire_or_renew_lease(resolve_turn_store_dir(project.root, self._state_dir), project_id=project.project_id, instance_id=self._instance_id, owner_pid=os.getpid(), owner_create_time_ns=self._owner_ct, ttl_sec=self._lease_ttl, platform_name=self._platform_name)
        except _LEASE_ERRORS:
            self._latch(project.project_id, "lease_acquire_failed")

    def _child_hook(self, project_id: str, action: str, **kw) -> dict | None:
        lease, project = self._leases.get(project_id), self._projects[project_id]
        if lease is None or action not in ("register", "unregister"):
            return None
        turns, args = resolve_turn_store_dir(project.root, self._state_dir), {"project_id": project_id, "instance_id": self._instance_id, "epoch": lease["epoch"], "pid": int(kw["pid"])}
        if action == "unregister":
            return remove_child_process(turns, **args)
        return record_child_process(turns, turn_id=str(kw.get("turn_id") or getattr(project.bridge, "_active_id", None) or ""), create_time_ns=kw.get("create_time_ns"), **args)

    def _latch(self, project_id: str, code: str = "") -> bool:
        with self._lock:
            self._latched[project_id] = str(code) if code else self._latched.get(project_id) or ""
            return bool(self._latched[project_id])

    def _project_by_root(self, project_root) -> _Project | None:
        wanted = str(Path(project_root).resolve())
        return next((p for p in self._projects.values() if str(p.root.resolve()) == wanted), None)

    def _require(self, project_root) -> _Project:
        project = self._project_by_root(project_root)
        if project is None:
            raise TaskTurnError("unknown_project", status_code=404)
        return project

    def _max_projects(self, config: dict | None = None) -> int:
        effective = self._effective() if config is None else config
        return int((None if effective is None else (effective.get("scheduler_routing") or {}).get("max_concurrent_projects")) or DEFAULT_MAX_PROJECTS)

    def _resolve_priority_queue_policy(self, primary_cfg=None) -> dict:
        for attr in ("_priority_queue_policy_override", "_priority_queue_policy"):
            raw = self.__dict__.get(attr)
            if raw is not None:
                return _normalize_priority_policy(raw)
        raw = _extract_priority_policy(primary_cfg)
        if raw is None:
            effective = self._effective()
            if isinstance(effective, Mapping):
                raw = _extract_priority_policy(effective)
        if raw is None:
            paths = dict(self._paths) if isinstance(self._paths, Mapping) else {}
            if not paths.get("project_config_path"):
                project = self._project_by_root(self._primary)
                explicit = self._project_config_path(project)
                if explicit:
                    paths["project_config_path"] = explicit
            raw = _raw_priority_policy(self._primary, paths)
        return _normalize_priority_policy(raw)

    def _project_lease_epoch(self, project: _Project) -> int | None:
        turns = resolve_turn_store_dir(project.root, self._state_dir)
        persisted = _persisted_lease_epoch(turns, project.project_id)
        if persisted is not None:
            return persisted
        if _has_persisted_lease_files(turns):
            return None
        held = self._leases.get(project.project_id)
        if isinstance(held, dict):
            epoch = held.get("epoch")
            if type(epoch) is int:
                return epoch
        return None

    def _runnable_rows(self, rows: list[dict]) -> list[dict]:
        return [row for row in rows if row.get("status") == "queued"
                and not row.get("cancel_requested")
                and not (row.get("paused_deferred") and row.get("pause_reason"))]

    def _rank_eligible_projects(self, order: list, state: dict, active: set,
                                policy: dict) -> list:
        now = time.time()
        candidates = []
        by_id = {}
        dispatch_counts = getattr(self, "_project_dispatches", None) or {}
        for project in order:
            pid = project.project_id
            rows = state["rows"].get(pid) or []
            if pid in state["blocked"] or self._gated(project, rows):
                continue
            runnable = self._runnable_rows(rows)
            if pid in active or not runnable:
                continue
            ranked_turns = rank_scheduler_queue(
                [_priority_item(row) for row in runnable], now_ts=now, policy=policy)
            if not ranked_turns:
                continue
            best = ranked_turns[0]
            item = {"project_id": pid, "priority_class": best.get("priority_class")}
            for field in ("enqueued_at", "seq", "estimated_service_sec"):
                if field in best:
                    item[field] = best[field]
            candidates.append(item)
            by_id[pid] = project
        aging_sec = float(policy.get("aging_sec") or 0.0)
        if aging_sec > 0.0 and len(candidates) > 1:
            max_disp = max(int(dispatch_counts.get(c["project_id"], 0)) for c in candidates)
            for item in candidates:
                deficit = max(0, max_disp - int(dispatch_counts.get(item["project_id"], 0)))
                if deficit > 0:
                    item["fairness_wait_bonus_sec"] = min(aging_sec, deficit * aging_sec * 0.5)
        ranked = rank_scheduler_queue(candidates, now_ts=now, policy=policy)
        return [by_id[row.get("project_id")] for row in ranked
                if row.get("project_id") in by_id]

    def _launch_disabled_order(self, order: list, state: dict, active: set,
                               limit: int) -> list:
        rr = self._rr
        self._rr = (rr + 1) % max(1, len(order))
        launch = []
        for project in order[rr:] + order[:rr]:
            pid, rows = project.project_id, state["rows"].get(project.project_id) or []
            if (pid in state["blocked"] or self._gated(project, rows) or pid in active
                    or len(active) >= limit or not capacity.has_runnable_rows(rows)):
                continue
            self._busy[pid] = True
            active.add(pid)
            launch.append(project)
        return launch
