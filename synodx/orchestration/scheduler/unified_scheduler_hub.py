"""Layer 4：单进程多项目调度枢纽 —— 每项目托管 hub_paced 桥，统一门禁与共享池容量。"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Mapping
from pathlib import Path
from synodx.orchestration.scheduler import scheduler_hub_capacity as capacity
from synodx.orchestration.scheduler.feature_lifecycle import read_feature
from synodx.orchestration.plan_review.review_trigger import parent_anchor, route_work
from synodx.policy.lifecycle.stage_review_budget import evaluate_stage_budget
from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
from synodx.orchestration.mobile.mobile_task_turn_approval import expire_stale_approvals
from synodx.orchestration.mobile.mobile_task_turn_isolation import (
    IsolationError,
    clear_worktree_isolation,
    get_active_isolation,
    record_worktree_isolation,
)
from synodx.orchestration.mobile.mobile_task_turn_store import (
    TaskTurnError,
    get_task_turn,
    iter_active_turns,
    resolve_turn_store_dir,
    update_task_turn,
)
from synodx.orchestration.projects.onboarded_project_registry import list_registered_projects
from synodx.orchestration.scheduler.owner_intent_gateway import get_mobile_sync_summary
from synodx.storage.fencing.scheduler_instance_lease import (
    LeaseConflictError,
    LeaseCorruptError,
    LeaseFencingError,
    LeaseTakeoverBlockedError,
    read_lease_state,
    release_lease,
    takeover_stale_lease,
)
from synodx.policy.routing.scheduler_priority_queue import (
    SchedulerPriorityQueueError,
    normalize_priority_queue_policy,
)
from synodx.orchestration.sessions.session_rotation_coordinator import (
    SessionRotationError,
    reconcile_pending_rotations,
    plan_and_commit_proactive_rotation,
    _drain_conflict,
    _derive_rotation_id,
    _verify_injected_stop_proof,
)
from synodx.storage.ledgers.store_semantic_checkpoints import list_pending_rotation_intents
from synodx.orchestration.scheduler.scheduler_hub_helpers import (
    HUB_SCHEMA,
    DEFAULT_POOL_LIMIT,
    _LEASE_ERRORS,
    _PRIORITY_POLICY_KEYS,
    _LEDGER_IDENTITY_ERROR_CODES,
    _TRANSIENT_ROTATION_LATCHES,
    _read_json_object,
    _PRIORITY_ALIASES,
    _session_ledger_path,
    _Project,
)
from synodx.orchestration.scheduler.scheduler_hub_rotation import SchedulerHubRotationMixin
from synodx.orchestration.scheduler.scheduler_hub_staged_reconcile import SchedulerHubStagedReconcileMixin

from synodx.orchestration.scheduler.unified_scheduler_hub_policy_mixin import (
    UnifiedSchedulerHubPolicyMixin,
)

from synodx.orchestration.scheduler import (
    unified_scheduler_hub_policy_mixin as _unified_scheduler_hub_policy_mixin,
)
from synodx.runtime.facade_bridge import install_facade_bridge


class UnifiedSchedulerHub(UnifiedSchedulerHubPolicyMixin, SchedulerHubRotationMixin, SchedulerHubStagedReconcileMixin):

    def __init__(self, primary_root, *, registry_path=None, state_dir=None, project_entries=None, executor_fn=None, event_sink=None, poll_interval_sec: float = 0.2,
                 revision_fn=None, config_paths: dict | None = None, enable_distributed_lease: bool = False, lease_ttl_sec: float = 15.0, instance_id: str | None = None, owner_create_time_ns: int | None = None, platform_name: str | None = None,
                 priority_queue_policy=None, stop_proof_fn=None,
                 context_window_resolver=None, session_ledger_path=None):
        self._primary, self._state_dir, self._registry_path = Path(primary_root), state_dir, registry_path
        self._session_ledger_path = Path(session_ledger_path) if session_ledger_path is not None else None
        self._reconcile_state_lock = threading.Lock()
        self._pending_staged_reconcile: dict[str, dict] = {}
        self._reconcile_in_progress: set[str] = set()
        self._reconcile_max_items = 32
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
        self._project_dispatches: dict[str, int] = {}
        self._lock, self._thread, self._running, self._processed = threading.RLock(), None, False, 0
        self._wake_event, self._stop_event = threading.Event(), threading.Event()
        entries = project_entries if project_entries is not None else list_registered_projects(registry_path=registry_path, primary_root=self._primary)
        for entry in entries:
            self._register(entry)

    def start(self) -> None:
        for project in self._projects.values():
            if self._distributed_lease:
                self._acquire_lease(project)
            project.bridge.start()
        # Happens-before edge: initial bounded chunk per authoritative ledger completes BEFORE thread starts.
        self._run_startup_staged_reconcile()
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

    def tick_once(self) -> dict:
        self._run_pending_staged_reconcile_step()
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
            for project in launch:
                pid = project.project_id
                self._project_dispatches[pid] = self._project_dispatches.get(pid, 0) + 1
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
        isolation = self.active_isolation(project.root)
        saved = (self._effective(project.project_id) or {}).get("mode")
        lease = self._leases.get(project.project_id)
        row_lease = {"enabled": True, "instance_id": self._instance_id, "epoch": lease.get("epoch"), "lease_expires_at": lease.get("lease_expires_at")} if self._distributed_lease and lease is not None else {"enabled": bool(self._distributed_lease), "epoch": None}
        return {"project_id": project.project_id, "project_root": str(project.root), "config_path": str(project.config_path) if project.config_path else None, "execution_mode": str(saved or "observe"), "bridge": project.bridge.status(), "worktree_isolated": isolation is not None, "isolation": isolation, "latched_code": self._latched.get(project.project_id, ""), "busy": bool(self._busy.get(project.project_id)), "lease": row_lease}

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

    def feature_stage_decision(self, project_root, *, task_id, paths, state, policy, action):
        """只读阶段准入建议：复验绑定计划批准并仅在合规后评估后端预算。"""
        try:
            project = self._project_by_root(project_root) if project_root is not None else None
        except (OSError, TypeError, ValueError):
            project = None
        if project is None:
            return {"decision": "hold", "reason": "project_not_managed"}
        root = project.root
        read = read_feature(root, task_id=task_id)
        if not read.get("ok"):
            return {"decision": "hold", "reason": str(read.get("code") or "feature_unavailable")}
        snapshot = read.get("snapshot")
        if not isinstance(snapshot, dict):
            return {"decision": "hold", "reason": "feature_corrupt"}
        if snapshot.get("state") != "plan_bound":
            reason = "feature_paused" if snapshot.get("state") == "paused" else "feature_not_plan_bound"
            return {"decision": "hold", "reason": reason}
        plan = snapshot.get("plan")
        if not isinstance(plan, dict) or not isinstance(plan.get("plan_sha256"), str):
            return {"decision": "hold", "reason": "feature_plan_missing"}
        plan_id, plan_sha256 = plan.get("plan_id"), plan["plan_sha256"]
        if task_id != plan_id:
            return {"decision": "hold", "reason": "task_plan_mismatch"}
        revision = snapshot.get("revision")
        if not isinstance(state, Mapping) or state.get("version") != revision:
            return {"decision": "hold", "reason": "state_version_mismatch"}
        if not isinstance(policy, Mapping) or policy.get("version") != revision:
            return {"decision": "hold", "reason": "policy_version_mismatch"}
        if state.get("scope") != project.project_id or policy.get("scope") != project.project_id:
            return {"decision": "hold", "reason": "project_scope_mismatch"}
        try:
            anchor = parent_anchor(root, plan_id)
        except (OSError, ValueError, RuntimeError):
            return {"decision": "hold", "reason": "parent_plan_unverifiable"}
        if not isinstance(anchor, dict) or anchor.get("plan_sha256") != plan_sha256 or not anchor.get("base_commit"):
            return {"decision": "hold", "reason": "parent_anchor_mismatch"}
        effective = self._effective(project.project_id)
        if effective is None:
            return {"decision": "hold", "reason": "config_unavailable"}
        metadata = {"kind": "implementation", "task_id": task_id, "stage_id": state.get("stage"), "wp_id": task_id,
                    "parent_plan_id": plan_id, "parent_plan_sha256": plan_sha256,
                    "base_commit": anchor["base_commit"]}
        try:
            routed = route_work(root, effective, metadata, paths, parent_id=plan_id, anchor_digest=plan_sha256)
        except (OSError, ValueError, RuntimeError):
            return {"decision": "hold", "reason": "parent_plan_unverifiable"}
        if not routed.get("ok"):
            return {"decision": "hold", "reason": str(routed.get("reason") or routed.get("code") or "parent_plan_not_approved")}
        return evaluate_stage_budget(dict(state, plan_approved=True), policy, action=action)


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


install_facade_bridge(__name__, (_unified_scheduler_hub_policy_mixin,))
