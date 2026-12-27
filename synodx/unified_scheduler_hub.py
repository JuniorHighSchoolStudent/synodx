"""Layer 4：单进程多项目调度枢纽 —— 每项目托管 hub_paced 桥，统一门禁与共享池容量。"""
from __future__ import annotations
import os, threading, time, uuid
from collections.abc import Mapping
from pathlib import Path
from . import scheduler_hub_capacity as capacity
from .layered_config_manager import LayeredConfigError, load_effective_config
from .mobile_task_bridge import MobileTaskBridge
from .mobile_task_turn_approval import expire_stale_approvals
from .mobile_task_turn_isolation import IsolationError, clear_worktree_isolation, get_active_isolation, record_worktree_isolation
from .mobile_task_turn_store import TaskTurnError, get_task_turn, iter_active_turns, resolve_turn_store_dir, update_task_turn
from .onboarded_project_registry import list_registered_projects
from .owner_intent_gateway import get_mobile_sync_summary
from .project_capability_matrix import fallback_runtime_paths
from .scheduler_instance_lease import LeaseConflictError, LeaseCorruptError, LeaseFencingError, LeaseTakeoverBlockedError, acquire_or_renew_lease, is_lease_current, read_lease_state, record_child_process, release_lease, remove_child_process, takeover_stale_lease
from .scheduler_priority_queue import (
    SchedulerPriorityQueueError, normalize_priority_queue_policy, rank_scheduler_queue)
from .session_rotation_coordinator import SessionRotationError, reconcile_pending_rotations, plan_and_commit_proactive_rotation, _drain_conflict, _derive_rotation_id, _verify_injected_stop_proof
from .store_semantic_checkpoints import list_pending_rotation_intents
from .orchestration.scheduler_hub_helpers import (
    HUB_SCHEMA, DEFAULT_POOL_LIMIT, DEFAULT_MAX_PROJECTS, _LEASE_ERRORS,
    _PRIORITY_POLICY_KEYS, _LEDGER_IDENTITY_ERROR_CODES,
    _TRANSIENT_ROTATION_LATCHES, _extract_priority_policy,
    _read_json_object, _persisted_lease_epoch, _has_persisted_lease_files,
    _raw_priority_policy, _normalize_priority_policy, _PRIORITY_ALIASES,
    _priority_item, _session_ledger_path, _Project,
)
from .orchestration.scheduler_hub_rotation import SchedulerHubRotationMixin
class UnifiedSchedulerHub(SchedulerHubRotationMixin):
    def __init__(self, primary_root, *, registry_path=None, state_dir=None, project_entries=None, executor_fn=None, event_sink=None, poll_interval_sec: float = 0.2,
                 revision_fn=None, config_paths: dict | None = None, enable_distributed_lease: bool = False, lease_ttl_sec: float = 15.0, instance_id: str | None = None, owner_create_time_ns: int | None = None, platform_name: str | None = None,
                 priority_queue_policy=None, stop_proof_fn=None,
                 context_window_resolver=None):
        self._primary, self._state_dir, self._registry_path = Path(primary_root), state_dir, registry_path
        self._executor_fn, self._event_sink = executor_fn, event_sink
        self._stop_proof_fn = stop_proof_fn
        self._context_window_resolver = context_window_resolver
        self._rotation_decisions, self._rotation_failures = {}, {}
        self._rotation_commit_fn = lambda *args, **kwargs: plan_and_commit_proactive_rotation(*args, **kwargs)
        self._poll, self._revision_fn = float(poll_interval_sec), revision_fn
        self._distributed_lease, self._lease_ttl = bool(enable_distributed_lease), float(lease_ttl_sec)
        self._instance_id = str(instance_id or f"hub-{os.getpid()}-{uuid.uuid4().hex[:8]}")
        self._owner_ct, self._platform_name, self._leases = owner_create_time_ns, platform_name, {}
        self._priority_queue_policy_override = priority_queue_policy
        self._paths, self._projects, self._held, self._busy, self._latched, self._rr = dict(config_paths or {}), {}, {}, {}, {}, 0
        self._lock, self._thread, self._running, self._processed = threading.RLock(), None, False, 0
        self._wake_event, self._stop_event = threading.Event(), threading.Event()
        entries = project_entries if project_entries is not None else list_registered_projects(registry_path=registry_path, primary_root=self._primary)
        for entry in entries:
            self._register(entry)
    def _register(self, entry: dict) -> None:
        project_id, raw = str(entry.get("project_id") or "").strip(), entry.get("target_root") or ""
        if not project_id or not str(raw).strip():
            return
        project = _Project()
        project.project_id, project.root = project_id, Path(str(raw))
        project.mode, project.config_path = str(entry.get("mode") or "active"), entry.get("config_path") or None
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
    def start(self) -> None:
        for project in self._projects.values():
            if self._distributed_lease:
                self._acquire_lease(project)
            project.bridge.start()
        self._stop_event.clear()
        self._running = True
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._loop, name="unified-scheduler-hub", daemon=True)
            self._thread.start()
    def stop(self, timeout_sec: float = 3.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None:
            self._thread.join(float(timeout_sec))
        with self._lock:
            projects = list(self._projects.values())
        for project in projects:
            project.bridge.stop(timeout_sec=float(timeout_sec))
        self._running = False
        for project_id, lease in dict(self._leases).items():
            try:
                release_lease(resolve_turn_store_dir(self._projects[project_id].root, self._state_dir), project_id=project_id, instance_id=self._instance_id, epoch=lease["epoch"])
            except _LEASE_ERRORS:
                continue
        self._leases.clear()
    def _loop(self) -> None:
        while not self._stop_event.is_set():
            self.tick_once()
            self._wake_event.wait(self._poll)
            self._wake_event.clear()
    def wake_project(self, project_root) -> None:
        project = self._project_by_root(project_root)
        if project is not None:
            project.bridge.wake()
        self._wake_event.set()
    def cancel_turn(self, project_root, turn_id: str, reason: str = "cancelled_by_user") -> dict:
        return self._require(project_root).bridge.cancel_turn(turn_id, reason=reason)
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
            if "enqueued_at" in best:
                item["enqueued_at"] = best["enqueued_at"]
            if "seq" in best:
                item["seq"] = best["seq"]
            candidates.append(item)
            by_id[pid] = project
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

    def tick_once(self) -> dict:
        with self._lock:
            primary_cfg = self._effective()
            if primary_cfg is None:
                return {"schema": HUB_SCHEMA, "started": [], "processed_count": self._processed, "config_error": "primary_config_unavailable"}
            self._reconcile_project_rotations()
            candidates = self._prepare_auto_rotations_phase_a(primary_cfg)
        proofs = [(snap, self._rotation_proof(snap)) for snap in candidates]
        with self._lock:
            if self._stop_event.is_set():
                return {"schema": HUB_SCHEMA, "started": [], "processed_count": self._processed}
            for snap, proof in proofs:
                if self._stop_event.is_set():
                    return {"schema": HUB_SCHEMA, "started": [], "processed_count": self._processed}
                self._rotation_commit(snap, proof)
            state = self._scan()
            active = {pid for pid, _pool in state["project"]} | {pid for pid, busy in self._busy.items() if busy}
            limit, order = self._max_projects(primary_cfg), list(self._projects.values())
            policy = self._resolve_priority_queue_policy(primary_cfg)
            if policy.get("enabled") is True:
                try:
                    ranked = self._rank_eligible_projects(order, state, active, policy)
                except SchedulerPriorityQueueError:
                    ranked = None
                if ranked is not None:
                    launch = []
                    for project in ranked:
                        if len(active) >= limit:
                            break
                        self._busy[project.project_id] = True
                        active.add(project.project_id)
                        launch.append(project)
                else:
                    launch = self._launch_disabled_order(order, state, active, limit)
            else:
                launch = self._launch_disabled_order(order, state, active, limit)
            self._processed += 1
        for project in launch:
            self._launch(project)
        return {"schema": HUB_SCHEMA, "started": [p.project_id for p in launch], "processed_count": self._processed}
    def _gated(self, project: _Project, rows: list[dict]) -> bool:
        update = lambda turn_id, patch: update_task_turn(project.root, turn_id, patch, state_dir=self._state_dir)
        read_turn = lambda tid, strict_corrupt=True: get_task_turn(project.root, tid, state_dir=self._state_dir, strict_corrupt=strict_corrupt)
        try:
            summary = get_mobile_sync_summary(project.root, state_dir=self._state_dir)
            expire_stale_approvals(resolve_turn_store_dir(project.root, self._state_dir), active_turns=rows, update_turn=update, read_turn=read_turn)  # noqa: E501
        except (TaskTurnError, OSError, ValueError, IsolationError) as exc:
            if isinstance(exc, TaskTurnError) and exc.code == "turn_record_corrupt":
                self._isolate_corrupt_scan(project)
            return True
        if not str(summary.get("dispatch_state") or "").startswith("paused"):
            return False
        for row in rows:
            if row.get("status") == "queued" and not row.get("paused_deferred"):
                try:
                    update(str(row["turn_id"]), {"paused_deferred": True})
                except TaskTurnError:
                    continue
        return True
    def _launch(self, project: _Project) -> None:
        def work() -> None:
            try:
                project.bridge.run_next_turn_once()
            finally:
                with self._lock:
                    self._busy.pop(project.project_id, None)
                self._wake_event.set()
        threading.Thread(target=work, daemon=True, name=f"hub-{project.project_id}").start()
    def _acquire(self, project_id: str, pool: str) -> bool:
        with self._lock:
            if (primary_cfg := self._effective()) is None or (project_cfg := self._effective(project_id)) is None:
                return False
            state = self._scan()
            if not capacity.check_pool_admission(pool, primary_cfg, project_cfg, state=state, busy=self._busy, project_id=project_id, max_projects=self._max_projects(primary_cfg), fallback=DEFAULT_POOL_LIMIT):  # noqa: E501
                return False
            self._held[(project_id, pool)] = self._held.get((project_id, pool), 0) + 1
            return True
    def _release(self, project_id: str, pool: str) -> None:
        with self._lock:
            key, held = (project_id, pool), self._held.get((project_id, pool), 0)
            if held <= 1:
                self._held.pop(key, None)
            else:
                self._held[key] = held - 1
    def _scan(self) -> dict:
        total, per, blocked, rows = {}, {}, set(), {}
        for project_id, project in self._projects.items():
            with self._lock:
                held = dict(self._held)
            result = capacity.scan_project_occupancy(project.project_id, project.root, state_dir=self._state_dir, held_items=held)
            if result["blocked"]:
                blocked.add(project.project_id)
            if result["persist_failed"]:
                self._latch(project.project_id, "worktree_isolation_persist_failed")
            rows[project_id] = result["rows"]
            for pool, count in result["pools"].items():
                total[pool] = total.get(pool, 0) + count
                per[(project_id, pool)] = count
        return {"total": total, "project": per, "blocked": blocked, "rows": rows}
    def _isolate_corrupt_scan(self, project: _Project) -> None:
        if capacity.isolate_corrupt_scan(project.project_id, project.root, self._state_dir):
            self._latch(project.project_id, "worktree_isolation_persist_failed")
    def _effective(self, project_id=None, key: str = "effective") -> dict | None:
        project = self._projects.get(project_id) if project_id is not None else self._project_by_root(self._primary)
        path = self._project_config_path(project)
        try:
            return load_effective_config(project.root if project else self._primary, **{**self._paths, "project_config_path": Path(path) if path else None})[key]
        except (LayeredConfigError, OSError, ValueError):
            return None
    def status(self, project_root=None) -> dict:
        projects = [self._project_by_root(project_root)] if project_root is not None else list(self._projects.values())
        return {"schema": HUB_SCHEMA, "running": bool(self._running), "processed_count": self._processed, "project_count": len(projects), "projects": [self._project_row(p) for p in projects if p]}
    def _project_row(self, project: _Project) -> dict:
        isolation, source = self.active_isolation(project.root), (self._effective(project.project_id, "provenance") or {}).get("mode")
        layer = source.get("layer") if isinstance(source, dict) else source
        saved = (self._effective(project.project_id) or {}).get("mode") if layer != "default" else None
        lease = self._leases.get(project.project_id)
        row_lease = {"enabled": True, "instance_id": self._instance_id, "epoch": lease.get("epoch"), "lease_expires_at": lease.get("lease_expires_at")} if self._distributed_lease and lease is not None else {"enabled": bool(self._distributed_lease), "epoch": None}
        return {"project_id": project.project_id, "project_root": str(project.root), "config_path": str(project.config_path) if project.config_path else None, "execution_mode": str(saved or project.mode), "bridge": project.bridge.status(), "worktree_isolated": isolation is not None, "isolation": isolation, "latched_code": self._latched.get(project.project_id, ""), "busy": bool(self._busy.get(project.project_id)), "lease": row_lease}
    def active_isolation(self, project_root) -> dict | None:
        try:
            return get_active_isolation(resolve_turn_store_dir(Path(project_root), self._state_dir))
        except IsolationError:
            return {"isolation_id": "unreadable", "unknown_pool_occupancy": True}
    def clear_isolation(self, project_root, **kwargs) -> dict:
        project = self._require(project_root)
        iso_pool = str((self.active_isolation(project.root) or {}).get("pool_id") or "")
        result = clear_worktree_isolation(resolve_turn_store_dir(project.root, self._state_dir), **{"project_id": project.project_id, **dict(kwargs or {})})
        if not result.get("idempotent_replay"):
            with self._lock:
                was_latched = bool(self._latched.pop(project.project_id, None))
                pools = [pool for (pid, pool) in self._held if pid == project.project_id and (was_latched or pool == iso_pool)]
            for pool in pools:
                self._release(project.project_id, pool)
        return result
    def takeover_project_lease(self, project_root, stop_proof_fn, *, ttl_sec=None, now_ts=None, alive_fn=None, create_time_fn=None, platform_name=None) -> dict:
        """接管前先证否未登记 ``launch_intent_at``，再由 L3 在单次锁内推进 epoch 并写新租约。"""
        project = self._require(project_root)
        turns = resolve_turn_store_dir(project.root, self._state_dir)
        self._assert_launch_intents_proven(project, turns)
        result = takeover_stale_lease(turns, project_id=project.project_id, new_instance_id=self._instance_id, new_owner_pid=os.getpid(), new_owner_create_time_ns=self._owner_ct, stop_proof_fn=stop_proof_fn, ttl_sec=self._lease_ttl if ttl_sec is None else ttl_sec, now_ts=now_ts, alive_fn=alive_fn, create_time_fn=create_time_fn, platform_name=self._platform_name if platform_name is None else platform_name)
        if result.get("blocked") is not True:
            self._leases[project.project_id] = result["lease"]
            return result
        self._block_takeover(project, turns, str(result.get("reason") or "stop_unproven"), list(result.get("unproven_children") or []))
    def _assert_launch_intents_proven(self, project: _Project, turns: Path) -> None:
        try:
            lease, rows = read_lease_state(turns, project_id=project.project_id), iter_active_turns(project.root, state_dir=self._state_dir, strict_corrupt=True)
        except (LeaseConflictError, LeaseCorruptError, LeaseFencingError, TaskTurnError, OSError, ValueError):
            self._block_takeover(project, turns, "unregistered_launch_intent_unproven")
        registered = {str(c.get("turn_id") or "") for c in (lease or {}).get("child_processes") or [] if isinstance(c, dict)}
        if any(r.get("status") == "running" and r.get("launch_intent_at") is not None and r.get("process_spawned") is None and str(r.get("turn_id") or "") not in registered for r in rows):
            self._block_takeover(project, turns, "unregistered_launch_intent_unproven")
    def _block_takeover(self, project: _Project, turns: Path, reason: str, unproven: list | None = None) -> None:
        try:
            record_worktree_isolation(turns, project_id=project.project_id, worktree_path=str(project.root), turn_id=getattr(project.bridge, "_active_id", None) or "", attempt_id="lease_takeover_blocked", pool_id=None, reason=reason, unknown_pool_occupancy=True)
        except (OSError, ValueError, IsolationError):
            self._latch(project.project_id, "worktree_isolation_persist_failed")
            raise IsolationError("worktree_isolation_persist_failed", status_code=500)
        err = LeaseTakeoverBlockedError("lease_takeover_blocked", reason, status_code=409)
        err.reason, err.unproven_children = reason, list(unproven or [])
        raise err
class HubBridgeProxy:
    def __init__(self, hub: UnifiedSchedulerHub, primary_root):
        self._hub, self._root = hub, Path(primary_root)
    def status(self) -> dict:
        return self._hub.status(self._root)
    def wake(self) -> None:
        self._hub.wake_project(self._root)
    def cancel_turn(self, turn_id: str, reason: str = "cancelled_by_user") -> dict:
        return self._hub.cancel_turn(self._root, turn_id, reason=reason)
    def stop(self, timeout_sec: float = 3.0) -> None:
        self._hub.stop(timeout_sec=float(timeout_sec))
