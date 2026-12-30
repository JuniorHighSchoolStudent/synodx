"""WP-C2A-ROTATION-HUB-BRIDGE: rotation coordinator, priority queue wiring and launch record forwarding."""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import cli_session_commands as session_cli
from synodx.orchestration.mobile import mobile_task_bridge, mobile_task_executor, mobile_task_executor_render as render
from synodx.orchestration.mobile import mobile_task_turn_approval as approval
from synodx.storage.fencing import scheduler_instance_lease as lease
from synodx.orchestration.sessions import session_intent_consumer as intent_consumer
from synodx.orchestration.sessions import session_rotation_coordinator as rotation
from synodx.orchestration.scheduler import unified_scheduler_hub
from synodx.orchestration.sessions.cross_session_messenger import register_session_thread
from synodx.storage.fencing.epoch_authority_registry import shared_advance_epoch
from synodx.orchestration.mobile.mobile_task_bridge import MobileTaskBridge
from synodx.orchestration.mobile.mobile_task_executor import run_declarative_executor
from synodx.orchestration.mobile.mobile_task_turn_approval import ApprovalError, transition_approval_turn
from synodx.orchestration.mobile.mobile_task_turn_approval_session import expire_stale_approvals, transition_approval_with_session_grant
from synodx.orchestration.mobile.mobile_task_turn_store import cancel_task_turn, create_task_turn, get_task_turn, list_task_turns, resolve_turn_store_dir, update_task_turn
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.policy.lifecycle.semantic_checkpoint_policy import build_checkpoint_handoff_envelope, normalize_semantic_checkpoint
from synodx.orchestration.sessions.session_intent_consumer import consume_pending_session_intents, enqueue_rotation_turn
from synodx.telemetry.trace.session_lifecycle_projector import list_project_sessions
from synodx.orchestration.sessions.session_rotation_coordinator import SessionRotationError, plan_and_commit_session_rotation, reconcile_pending_rotations, reconcile_rotation_intent, recover_aborted_rotation
from synodx.orchestration.sessions.session_thread_handoff import SessionHandoffError, validate_serialized_handoff_bytes
from synodx.storage.store.store import resolve_project_store
from synodx.storage.ledgers.store_semantic_checkpoints import ProjectSemanticStoreError, advance_rotation_intent_stage, commit_rotation_intent, freeze_execution_anchor, list_pending_rotation_intents, read_execution_anchor, read_rotation_intent
from synodx.storage.ledgers.store_session_thread_ledger import SessionThreadLedgerLockError, empty_session_ledger, load_session_ledger, save_session_ledger
from synodx.orchestration.scheduler.unified_scheduler_hub import UnifiedSchedulerHub

PLAN_SHA = "a" * 64


def setUpModule():
    from tests._owner_auth_helper import set_module_owner_key
    set_module_owner_key(__name__)


def tearDownModule():
    from tests._owner_auth_helper import clear_module_owner_key
    clear_module_owner_key(__name__)
BASE_COMMIT = "b" * 40
WS_HEAD = "c" * 40
ROTATION_ID = "rot-test-1"


def _anchor(anchor_id="ea-1", project_id="project-1"):
    return {
        "anchor_id": anchor_id, "project_id": project_id, "plan_id": "plan-1",
        "plan_sha256": PLAN_SHA, "base_commit": BASE_COMMIT, "goal_digest": "goal-1",
        "plan_anchor_digest": "d" * 64, "plan_receipt_digest": "r" * 64,
        "write_set": ["synodx/session.py"],
        "execution_roster_intent": {
            "declared_by": "owner", "preferred_profiles": ["p1"],
            "cost_preference": None, "notes": None,
        },
        "superseded_by": None,
    }


def _checkpoint(anchor, checkpoint_id="cp-1", session_id="sess-old", workspace_head=WS_HEAD,
                attempt_id="attempt-1", **overrides):
    raw = {
        "checkpoint_id": checkpoint_id, "anchor_id": anchor["anchor_id"],
        "execution_anchor_digest": anchor["execution_anchor_digest"],
        "session_id": session_id, "workspace_head": workspace_head,
        "verified_at": 1000, "satisfied_criteria": [], "open_gaps": [],
        "open_findings": [], "failed_fingerprints": [],
        "next_recommended_action": "continue implementation",
        "roster_utilization": {}, "supersedes_checkpoint_id": None,
    }
    if attempt_id is not None:
        raw["attempt_id"] = attempt_id
    raw.update(overrides)
    return raw


def _stop_proof(attempt_id="attempt-1", lease_epoch=7, worktree="", **overrides):
    proof = {
        "qualified_stop_proven": True, "checked_count": 1,
        "attempt_id": attempt_id, "owner_pid": 4321,
        "lease_epoch": lease_epoch, "worktree_path": str(worktree),
        "reason": "verified_stopped", "unproven_pids": [],
    }
    proof.update(overrides)
    return proof


def _write_ledger(path, *, status="active", permission_set="full_write"):
    payload = empty_session_ledger()
    payload["sessions"]["sess-old"] = {
        "session_id": "sess-old", "project_id": "project-1", "pool": "pool-a",
        "model": "model-a", "permission_set": permission_set, "revision": "rev-1",
        "native_session_id": "native-old", "registered_at": 100, "status": status,
    }
    save_session_ledger(path, payload)
    return payload


def _append_ledger_session(path, session_id, *, permission_set="full_write"):
    payload = load_session_ledger(path)
    payload["sessions"][session_id] = {
        "session_id": session_id, "project_id": "project-1", "pool": "pool-a",
        "model": "model-a", "permission_set": permission_set, "revision": "rev-1",
        "native_session_id": "native-" + session_id, "registered_at": 100,
        "status": "active",
    }
    save_session_ledger(path, payload)


def _commit_test_intent(root, *, rotation_id, old_session_id, new_session_id,
                        new_turn_id, permission_set="readonly"):
    anchor = read_execution_anchor(root, "ea-1")
    envelope = {
        "anchor_id": anchor["anchor_id"], "goal_digest": anchor["goal_digest"],
        "plan_anchor_digest": anchor["plan_anchor_digest"],
        "execution_anchor_digest": anchor["execution_anchor_digest"],
        "execution_roster_intent": anchor["execution_roster_intent"],
        "checkpoint_id": "cp-test", "workspace_head": WS_HEAD,
        "open_gaps": [], "open_findings": [], "open_finding_ids": [],
        "next_recommended_action": "continue",
    }
    return commit_rotation_intent(root, {
        "rotation_id": rotation_id, "project_id": "project-1",
        "old_session_id": old_session_id, "new_session_id": new_session_id,
        "new_turn_id": new_turn_id, "anchor_id": anchor["anchor_id"],
        "execution_anchor_digest": anchor["execution_anchor_digest"],
        "checkpoint_id": "cp-test", "expected_head": WS_HEAD,
        "worktree_path": str(root), "lease_epoch": 7,
        "new_permission_set": permission_set, "handoff_envelope": envelope,
    })


@contextlib.contextmanager
def _legacy_rotation_resolver():
    """Test-only double for pre-existing no-Store/no-anchor synthetic rotation inputs."""
    real = approval.resolve_rotation_handoff

    def double(project_root, turn, *, allowed_stages=approval.ROTATION_EXECUTION_STAGES):
        rotation_id = turn.get("rotation_id") if isinstance(turn, dict) else None
        legacy = (
            isinstance(turn, dict) and isinstance(rotation_id, str) and rotation_id.strip()
            and not turn.get("anchor_id") and not turn.get("execution_anchor_digest")
            and approval.read_rotation_intent(project_root, rotation_id.strip()) is None
        )
        if not legacy:
            return real(project_root, turn, allowed_stages=allowed_stages)
        envelope = {"legacy_synthetic_hint": "work"}
        text = approval.canonical_rotation_envelope_text(envelope)
        return {
            "intent": {"stage": "ledger_marked"}, "envelope": envelope,
            "envelope_text": text, "envelope_sha256": approval.canonical_prompt_sha256(text),
            "reference": approval.build_rotation_reference(rotation_id.strip(), text),
            "rotation_id": rotation_id.strip(),
            "target_session_id": turn.get("target_session_id"),
        }

    with mock.patch.object(intent_consumer, "resolve_rotation_handoff", side_effect=double), \
            mock.patch.object(approval, "resolve_rotation_handoff", side_effect=double):
        yield


def _write_rotation_test_config(root, *, readonly=False):
    from tests._owner_auth_helper import write_active_test_config
    config_dir = root / "coordination"
    write_active_test_config(root, {
        "schema": "project-coop-config/1", "enforce_pool_gates": False,
        "default_pool_enabled": True, "pool_usage_weights": {},
        "scheduler_routing": {"default_route": "direct_turn", "default_preferred_pool": None,
                              "allow_auto_failover": False, "max_concurrent_projects": 2},
    }, config_path=config_dir / "project-config.json")
    runtime = resolve_project_runtime_dir(root)
    runtime.mkdir(parents=True, exist_ok=True)
    rows = [{"pool": "pool-a", "model_id": "m-a", "modes": ["ask", "work"],
             "declared_readonly": readonly,
             "argv_template": [sys.executable, "-c", "pass"], "skip_which_check": True}]
    (runtime / "turn-executors.json").write_text(json.dumps(rows), encoding="utf-8")


def _canonical_envelope_text(envelope):
    return json.dumps(envelope, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def _tamper_store_record(root, collection, match, mutate):
    store = resolve_project_store(root)
    conn = sqlite3.connect(str(store.db_path), timeout=30)
    try:
        row = conn.execute("SELECT snapshot FROM state WHERE id=1").fetchone()
        snapshot = json.loads(row[0])
        rows = snapshot.get("data", {}).get(collection, [])
        for item in rows:
            if match(item):
                mutate(item)
                break
        else:
            raise AssertionError(f"{collection} record not found")
        conn.execute("UPDATE state SET snapshot=? WHERE id=1",
                     (json.dumps(snapshot, ensure_ascii=False),))
        conn.commit()
    finally:
        conn.close()


def _tamper_rotation_intent(root, rotation_id, mutate):
    _tamper_store_record(
        root, "rotation_intents",
        lambda item: item.get("rotation_id") == rotation_id, mutate)


def _tamper_execution_anchor(root, anchor_id, mutate):
    _tamper_store_record(
        root, "execution_anchors",
        lambda item: item.get("anchor_id") == anchor_id, mutate)


def _tamper_turn_file(root, turn_id, mutate):
    path = resolve_turn_store_dir(root, None) / f"{turn_id}.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    mutate(payload)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _approve_rotation(env, turn_id, action="allow_once", digest=None, now_ts=None,
                      project_root=True):
    kwargs = {"project_root": env.root} if project_root is True else (
        {"project_root": project_root} if project_root is not None else {})
    return transition_approval_with_session_grant(
        resolve_turn_store_dir(env.root, None), turn_id=turn_id, action=action,
        actor_id="owner", actor_role="owner", live_revision=WS_HEAD,
        approval_digest=digest, now_ts=now_ts, **kwargs,
        read_turn=lambda tid, strict_corrupt=False: get_task_turn(
            env.root, tid, strict_corrupt=strict_corrupt),
        update_turn=lambda tid, patch: update_task_turn(env.root, tid, patch))


class _PromptRecorder:
    def __init__(self):
        self.calls = []

    def __call__(self, spec, prompt, root, **kwargs):
        self.calls.append({"spec": dict(spec), "prompt": prompt, "kwargs": dict(kwargs)})
        return {"ok": True, "cancelled": False, "reply_text": "done", "exit_code": 0,
                "error_code": None, "stderr_excerpt": "", "duration_ms": 1,
                "process_spawned": True, "qualified_stop_proven": True}


def _write_work_executor(root):
    runtime = resolve_project_runtime_dir(root)
    runtime.mkdir(parents=True, exist_ok=True)
    rows = [{"pool": "pool-a", "model_id": "m-a", "modes": ["ask", "work"],
             "declared_readonly": False,
             "argv_template": [sys.executable, "-c", "pass"],
             "skip_which_check": True}]
    (runtime / "turn-executors.json").write_text(json.dumps(rows), encoding="utf-8")


def _write_pool_gate_config(root, *, pool_a_enabled):
    config_dir = root / "coordination"
    config_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": "project-coop-config/1", "enforce_pool_gates": True,
        "default_pool_enabled": True, "pool_gates": {"pool-a": pool_a_enabled},
    }
    (config_dir / "project-config.json").write_text(
        json.dumps(payload), encoding="utf-8")


def _persist_epoch_eight_takeover(root, project_id="hub-rot"):
    turns = resolve_turn_store_dir(root, None)
    lease.acquire_or_renew_lease(
        turns, project_id=project_id, instance_id="old-hub", owner_pid=100,
        owner_create_time_ns=1, ttl_sec=15.0, now_ts=100.0,
        alive_fn=lambda _pid: False, platform_name="nt")
    journal = lease.lease_journal_dir(turns)
    shared_advance_epoch(
        journal, f"scheduler-hub:{project_id}", "claim-7", "old-hub",
        min_base_epoch=6, require_owner_match=False)
    result = lease.takeover_stale_lease(
        turns, project_id=project_id, new_instance_id="new-hub",
        new_owner_pid=200, new_owner_create_time_ns=2,
        stop_proof_fn=lambda _records: {
            "qualified_stop_proven": True, "reason": "verified_stopped",
            "unproven_pids": []},
        ttl_sec=15.0, now_ts=106.0, alive_fn=lambda _pid: False,
        platform_name="nt")
    return turns, result


class _RotationEnv:
    def __init__(self, base: Path, name="project", *, status="active",
                 permission_set="full_write", ledger_path: Path | None = None):
        self.root = base / name
        self.root.mkdir(parents=True, exist_ok=True)
        self.ledger = Path(ledger_path) if ledger_path is not None else base / (name + "-state") / "session-ledger.json"
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        _write_ledger(self.ledger, status=status, permission_set=permission_set)
        self.anchor = freeze_execution_anchor(self.root, _anchor())
        self.worktree = str(self.root)
        self.checkpoint = _checkpoint(self.anchor)
        self.stop_proof = _stop_proof(worktree=self.worktree)
        self.new_permission_set = "readonly"

    def plan(self, **overrides):
        params = {
            "project_root": self.root, "session_ledger_path": self.ledger,
            "old_session_id": "sess-old", "anchor_id": self.anchor["anchor_id"],
            "checkpoint_data": self.checkpoint, "stop_proof": self.stop_proof,
            "new_permission_set": self.new_permission_set, "expected_head": WS_HEAD,
            "worktree_path": self.worktree, "lease_epoch": 7,
            "rotation_id": ROTATION_ID,
        }
        params.update(overrides)
        return plan_and_commit_session_rotation(**params)


def _new_session_id(rotation_id=ROTATION_ID):
    return "rot-" + hashlib.sha256(rotation_id.encode("utf-8")).hexdigest()[:12]


def _new_turn_id(rotation_id=ROTATION_ID):
    return "turn-" + hashlib.sha256(("intent:" + rotation_id).encode("utf-8")).hexdigest()[:12]


def _enqueue_and_record(env):
    """测试内显式隔离的合成回调：记录入参并创建真实回合，不伪造成功。"""
    enqueued = []

    def enqueue(intent):
        enqueued.append(intent["new_turn_id"])
        return enqueue_rotation_turn(env.root, intent)

    return enqueued, enqueue


def _crash_after_ledger_marked(env):
    def enqueue(_intent):
        raise RuntimeError("crash after ledger_marked")
    with unittest.TestCase().assertRaises(RuntimeError):
        env.plan(turn_enqueue_fn=enqueue)


def _seed_ledger_marked_with_write_turn(env, permission):
    real_advance = rotation.advance_rotation_intent_stage

    def crash_before_turn_enqueued(project_root, rotation_id, next_stage, **kwargs):
        if next_stage == "turn_enqueued":
            raise RuntimeError("crash after turn created")
        return real_advance(project_root, rotation_id, next_stage, **kwargs)

    _write_work_executor(env.root)
    with mock.patch.object(
            rotation, "advance_rotation_intent_stage",
            side_effect=crash_before_turn_enqueued):
        with unittest.TestCase().assertRaises(RuntimeError):
            env.plan(new_permission_set=permission)
    return _new_turn_id()


class _Hub:
    def __init__(self, projects):
        self.projects = list(projects)
        self.waked = []

    def status(self, root=None):
        return {"projects": self.projects}

    def wake_project(self, root):
        self.waked.append(str(Path(root).resolve()))


class _Recorder:
    def __init__(self, outcomes=None, gate=None):
        self.outcomes = list(outcomes or [])
        self.calls = []
        self.gate = gate

    def __call__(self, spec, prompt, root, **kwargs):
        self.calls.append({"pool": spec.get("pool")})
        if self.gate is not None:
            self.gate.wait(5.0)
        if self.outcomes:
            return dict(self.outcomes.pop(0))
        return {"ok": True, "cancelled": False, "reply_text": "done", "exit_code": 0,
                "error_code": None, "stderr_excerpt": "", "duration_ms": 1,
                "process_spawned": True, "qualified_stop_proven": True}


def _wait(pred, timeout=6.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _hub_project(base: Path, name: str, priority_class: str, *, max_projects=4):
    root = base / name
    (root / "coordination").mkdir(parents=True, exist_ok=True)
    config = {
        "schema": "project-coop-config/1", "enforce_pool_gates": False,
        "default_pool_enabled": True, "pool_usage_weights": {}, "mode": "active",
        "scheduler_routing": {"default_route": "direct_turn", "default_preferred_pool": None,
                              "allow_auto_failover": False, "max_concurrent_projects": max_projects},
    }
    config_path = root / "coordination" / "project-config.json"
    from tests._owner_auth_helper import write_active_test_config
    write_active_test_config(root, config, config_path=config_path, project_id=name)
    rows = [{"pool": "pool-a", "model_id": "m-a", "modes": ["ask", "work"],
             "declared_readonly": True, "argv_template": [sys.executable, "-c", "pass"],
             "skip_which_check": True}]
    (root / ".synodx").mkdir(exist_ok=True)
    (root / ".synodx" / "turn-executors.json").write_text(json.dumps(rows), encoding="utf-8")
    create_task_turn(root, prompt=name, extra_fields={"priority_class": priority_class})
    return {"project_id": name, "target_root": str(root), "mode": "active",
            "config_path": str(config_path)}


def _wire_hub_rotation_project(env: _RotationEnv, *, project_id="hub-rot"):
    (env.root / "coordination").mkdir(parents=True, exist_ok=True)
    config = {
        "schema": "project-coop-config/1", "enforce_pool_gates": False,
        "default_pool_enabled": True, "pool_usage_weights": {}, "mode": "active",
        "scheduler_routing": {"default_route": "direct_turn", "default_preferred_pool": None,
                              "allow_auto_failover": False, "max_concurrent_projects": 2},
    }
    cfg_path = env.root / "coordination" / "project-config.json"
    from tests._owner_auth_helper import write_active_test_config
    write_active_test_config(env.root, config, config_path=cfg_path, project_id=project_id)
    rows = [{"pool": "pool-a", "model_id": "m-a", "modes": ["ask", "work"],
             "declared_readonly": True, "argv_template": [sys.executable, "-c", "pass"],
             "skip_which_check": True}]
    (env.root / ".synodx").mkdir(exist_ok=True)
    (env.root / ".synodx" / "turn-executors.json").write_text(
        json.dumps(rows), encoding="utf-8")
    return {"project_id": project_id, "target_root": str(env.root), "mode": "active",
            "config_path": str(cfg_path)}


class SessionRotationCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="rot-hub-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_stop_proof_empty_forged_and_unregistered_are_hard_blocked(self):
        env = _RotationEnv(self.base, "proof")
        env.checkpoint = _checkpoint(env.anchor, attempt_id="attempt-1")
        cases = [
            ("empty", _stop_proof(checked_count=0, worktree=env.worktree)),
            ("missing", None),
            ("launch_missing", _stop_proof(reason="launch_record_missing", worktree=env.worktree)),
            ("owner_pid", _stop_proof(owner_pid=0, worktree=env.worktree)),
            ("mismatch", _stop_proof(attempt_id="attempt-2", worktree=env.worktree)),
            ("epoch", _stop_proof(lease_epoch=8, worktree=env.worktree)),
            ("worktree", _stop_proof(worktree=str(env.root / "other"))),
        ]
        for label, proof in cases:
            with self.subTest(label=label):
                with self.assertRaises(SessionRotationError) as caught:
                    env.plan(stop_proof=proof)
                self.assertEqual(caught.exception.code, "stop_proof_unproven")
                ledger = load_session_ledger(env.ledger)
                self.assertEqual(ledger["sessions"]["sess-old"]["status"], "active")
                self.assertIsNone(read_rotation_intent(env.root, ROTATION_ID))

    def test_permission_escalation_and_unknown_permission_are_rejected(self):
        env = _RotationEnv(self.base, "perm", permission_set="readonly")
        with self.assertRaises(SessionRotationError) as caught:
            env.plan(new_permission_set="workspace_write")
        self.assertEqual(caught.exception.code, "permission_escalation_denied")
        with self.assertRaises(SessionRotationError) as caught:
            env.plan(new_permission_set="root")
        self.assertEqual(caught.exception.code, "unknown_permission_set")

    def test_head_or_approval_conflict_before_mark_aborts_cleanly(self):
        env = _RotationEnv(self.base, "precheck")
        result = env.plan(expected_head="e" * 40)
        self.assertEqual(result["stage"], "aborted_conflict")
        self.assertEqual(load_session_ledger(env.ledger)["sessions"]["sess-old"]["status"], "active")
        self.assertNotIn("superseded_by", load_session_ledger(env.ledger)["sessions"]["sess-old"])
        result = env.plan(rotation_id="rot-denied", approval_valid=False)
        self.assertEqual(result["stage"], "aborted_conflict")
        self.assertEqual(load_session_ledger(env.ledger)["sessions"]["sess-old"]["status"], "active")

    def test_crash_recovery_after_committed(self):
        env = _RotationEnv(self.base, "crash-committed")
        with mock.patch.object(rotation, "reconcile_rotation_intent", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                env.plan()
        intent = read_rotation_intent(env.root, ROTATION_ID)
        self.assertEqual(intent["stage"], "committed")
        self.assertEqual(load_session_ledger(env.ledger)["sessions"]["sess-old"]["status"], "active")
        enqueued, enqueue = _enqueue_and_record(env)
        results = reconcile_pending_rotations(
            env.root, env.ledger, turn_enqueue_fn=enqueue)
        self.assertEqual([row["stage"] for row in results], ["completed"])
        self.assertEqual(enqueued, [_new_turn_id()])
        ledger = load_session_ledger(env.ledger)
        old, new = ledger["sessions"]["sess-old"], ledger["sessions"][_new_session_id()]
        self.assertEqual(old["status"], "superseded")
        self.assertEqual(old["superseded_by"], new["session_id"])
        self.assertEqual(new["supersedes_session_id"], "sess-old")
        self.assertEqual(new["permission_set"], "readonly")
        self.assertNotIn("grants", new)
        self.assertNotIn("session_grant_id", new)

    def test_crash_recovery_after_ledger_marked(self):
        env = _RotationEnv(self.base, "crash-ledger")
        with self.assertRaises(RuntimeError):
            env.plan(turn_enqueue_fn=lambda _intent: (_ for _ in ()).throw(RuntimeError("crash")))
        self.assertEqual(read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
        self.assertEqual(load_session_ledger(env.ledger)["sessions"]["sess-old"]["status"], "superseded")
        enqueued, enqueue = _enqueue_and_record(env)
        results = reconcile_pending_rotations(
            env.root, env.ledger, turn_enqueue_fn=enqueue)
        self.assertEqual([row["stage"] for row in results], ["completed"])
        self.assertEqual(enqueued, [_new_turn_id()])
        self.assertEqual(load_session_ledger(env.ledger)["sessions"]["sess-old"]["status"], "superseded")

    def test_crash_recovery_after_turn_enqueued_does_not_duplicate(self):
        env = _RotationEnv(self.base, "crash-enqueued")
        real_advance = rotation.advance_rotation_intent_stage

        def crash_completed(project_root, rotation_id, next_stage, **kwargs):
            if next_stage == "completed":
                raise RuntimeError("crash after turn_enqueued")
            return real_advance(project_root, rotation_id, next_stage, **kwargs)

        with mock.patch.object(rotation, "advance_rotation_intent_stage", side_effect=crash_completed):
            with self.assertRaises(RuntimeError):
                env.plan()
        self.assertEqual(read_rotation_intent(env.root, ROTATION_ID)["stage"], "turn_enqueued")
        self.assertIsNotNone(get_task_turn(env.root, _new_turn_id()))
        results = reconcile_pending_rotations(env.root, env.ledger)
        self.assertEqual([row["stage"] for row in results], ["completed"])
        self.assertEqual(len(list_task_turns(env.root)), 1)
        self.assertEqual(load_session_ledger(env.ledger)["sessions"]["sess-old"]["status"], "superseded")

    def test_late_conflict_after_ledger_marked_compensates_to_resumable(self):
        cases = [
            ("head_drift", {"current_head": "d" * 40}),
            ("approval_denied", {"approval_valid": False}),
            ("lease_epoch_changed", {"current_lease_epoch": 999}),
        ]
        for label, extra in cases:
            with self.subTest(label=label):
                env = _RotationEnv(self.base, "late-" + label)
                with self.assertRaises(RuntimeError):
                    env.plan(turn_enqueue_fn=lambda _intent: (_ for _ in ()).throw(RuntimeError("crash")))
                self.assertEqual(read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
                record = reconcile_rotation_intent(env.root, env.ledger, ROTATION_ID, **extra)
                self.assertEqual(record["stage"], "aborted_conflict")
                ledger = load_session_ledger(env.ledger)
                old = ledger["sessions"]["sess-old"]
                self.assertEqual(old["status"], "resumable")
                self.assertNotIn("superseded_by", old)
                self.assertNotIn("superseded", old)
                self.assertEqual(old["compensation_reason"], label)
                self.assertNotIn(_new_session_id(), ledger["sessions"])
                projection = list_project_sessions(
                    env.root, project_id="project-1", session_ledger_path=env.ledger)
                row = next(item for item in projection["sessions"] if item["session_id"] == "sess-old")
                self.assertEqual(row["lifecycle_bucket"], "resumable")
                self.assertNotEqual(row["lifecycle_bucket"], "gc_candidate")

    def test_disabled_rotation_policy_still_recovers_committed_intents(self):
        env = _RotationEnv(self.base, "policy-disabled")
        ledger = load_session_ledger(env.ledger)
        ledger["policy"] = {"session_rotation_policy": {"enabled": False}}
        save_session_ledger(env.ledger, ledger)
        with mock.patch.object(rotation, "reconcile_rotation_intent", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                env.plan()
        self.assertEqual(read_rotation_intent(env.root, ROTATION_ID)["stage"], "committed")
        _enqueued, enqueue = _enqueue_and_record(env)
        results = reconcile_pending_rotations(
            env.root, env.ledger, turn_enqueue_fn=enqueue)
        self.assertEqual([row["stage"] for row in results], ["completed"])
        self.assertEqual(load_session_ledger(env.ledger)["sessions"]["sess-old"]["status"], "superseded")

    def test_default_enqueue_binds_target_session_and_is_idempotent(self):
        env = _RotationEnv(self.base, "default-enqueue")
        result = env.plan()
        self.assertEqual(result["stage"], "completed")
        turn = get_task_turn(env.root, _new_turn_id())
        self.assertEqual(turn["session_id"], _new_session_id())
        self.assertEqual(turn["actor_id"], _new_session_id())
        self.assertEqual(turn["idempotency_key"], "intent:" + ROTATION_ID)
        self.assertIsNone(turn.get("session_grant_id"))
        replay = reconcile_rotation_intent(env.root, env.ledger, ROTATION_ID)
        self.assertEqual(replay["stage"], "completed")
        self.assertEqual(len(list_task_turns(env.root)), 1)

    def test_session_intent_consumer_binds_rotation_target_session(self):
        with _legacy_rotation_resolver():
            root = self.base / "intent-project"
            root.mkdir()
            ledger_path = self.base / "intent-ledger.json"
            payload = empty_session_ledger()
            revision = "r" * 40
            payload["intents"].append({
                "intent_id": "intent-rot-1", "intent_digest": "digest-1",
                "rotation_id": "rot-abc", "target_session_id": "rot-target",
                "deterministic_turn_id": "turn-rot-123",
                "requester_session_id": "sess-requester", "project_id": "p1",
                "permission_set": "readonly", "status": "pending_scheduler",
                "prompt_summary": "rotate", "revision": revision,
                "created_at": 100, "expires_at": 999, "ttl_seconds": 10,
            })
            save_session_ledger(ledger_path, payload)
            hub = _Hub([{"project_id": "p1", "project_root": str(root.resolve())}])
            result = consume_pending_session_intents(
                ledger_path,
                project_resolver=lambda pid: {"project_root": root, "effective_config": {}} if pid == "p1" else None,
                live_revision_fn=lambda _root: revision, hub=hub, now_ts=105)
            self.assertEqual(result["enqueued"][0]["turn_id"], "turn-rot-123")
            turn = get_task_turn(root, "turn-rot-123")
            self.assertEqual(turn["session_id"], "rot-target")
            self.assertEqual(turn["actor_id"], "rot-target")
            self.assertEqual(turn["idempotency_key"], "intent:rot-abc")
            self.assertNotIn("session_grant_id", turn)

    def test_owner_only_recovery_restores_clean_resumable(self):
        env = _RotationEnv(self.base, "recover")
        with self.assertRaises(RuntimeError):
            env.plan(turn_enqueue_fn=lambda _intent: (_ for _ in ()).throw(RuntimeError("crash")))
        reconcile_rotation_intent(env.root, env.ledger, ROTATION_ID, current_head="e" * 40)
        with self.assertRaises(SessionRotationError) as caught:
            recover_aborted_rotation(env.root, env.ledger, ROTATION_ID, actor_role="operator")
        self.assertEqual(caught.exception.code, "owner_required")
        result = recover_aborted_rotation(env.root, env.ledger, ROTATION_ID, actor_role="owner")
        self.assertTrue(result["recovered"])
        old = load_session_ledger(env.ledger)["sessions"]["sess-old"]
        self.assertEqual(old["status"], "resumable")
        self.assertNotIn("superseded_by", old)
        self.assertNotIn("superseded", old)
        rerotated = env.plan(rotation_id="rot-test-2", checkpoint_data=_checkpoint(env.anchor, checkpoint_id="cp-2"))
        self.assertEqual(rerotated["stage"], "completed")

    def test_stop_proof_attempt_id_is_not_trusted_without_checkpoint_attempt(self):
        env = _RotationEnv(self.base, "attempt-binding")
        env.checkpoint = _checkpoint(env.anchor, attempt_id=None)
        with self.assertRaises(SessionRotationError) as caught:
            env.plan()
        self.assertEqual(caught.exception.code, "stop_proof_unproven")
        self.assertIsNone(read_rotation_intent(env.root, ROTATION_ID))
        explicit = env.plan(expected_attempt_id="attempt-1")
        self.assertEqual(explicit["stage"], "completed")

    def test_registered_session_without_status_rotates_cleanly(self):
        root = self.base / "b3-register"
        root.mkdir(parents=True)
        ledger = self.base / "b3-register-ledger.json"
        register_session_thread(
            ledger, session_id="sess-real", project_id="project-1", pool="pool-a",
            context_fingerprint="a" * 64, skill_bindings_digest="b" * 64,
            model="model-a", permission_set="full_write", revision="rev-1",
            native_session_id="native-real", now_ts=100)
        self.assertNotIn("status", load_session_ledger(ledger)["sessions"]["sess-real"])
        anchor = freeze_execution_anchor(root, _anchor())
        checkpoint = _checkpoint(
            anchor, checkpoint_id="cp-b3", session_id="sess-real", attempt_id="attempt-b3")
        proof = _stop_proof("attempt-b3", lease_epoch=7, worktree=str(root))
        result = plan_and_commit_session_rotation(
            root, ledger, "sess-real", anchor["anchor_id"], checkpoint, proof,
            "readonly", WS_HEAD, str(root), lease_epoch=7, rotation_id="rot-b3")
        self.assertEqual(result["stage"], "completed")
        sessions = load_session_ledger(ledger)["sessions"]
        new_id = _new_session_id("rot-b3")
        self.assertEqual(sessions["sess-real"]["status"], "superseded")
        self.assertEqual(sessions["sess-real"]["superseded_by"], new_id)
        self.assertEqual(sessions[new_id]["permission_set"], "readonly")

    def test_compensate_failure_keeps_intent_pending_for_retry(self):
        env = _RotationEnv(self.base, "compensate-retry")
        with self.assertRaises(RuntimeError):
            env.plan(turn_enqueue_fn=lambda _intent: (_ for _ in ()).throw(RuntimeError("crash")))
        self.assertEqual(read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
        with mock.patch.object(rotation, "_compensate_ledger", side_effect=OSError("ledger lock")):
            with self.assertRaises(OSError):
                reconcile_rotation_intent(
                    env.root, env.ledger, ROTATION_ID, current_head="e" * 40)
        self.assertEqual(read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
        old = load_session_ledger(env.ledger)["sessions"]["sess-old"]
        self.assertEqual(old["status"], "superseded")
        results = reconcile_pending_rotations(env.root, env.ledger, current_head="e" * 40)
        self.assertEqual([row["stage"] for row in results], ["aborted_conflict"])
        old = load_session_ledger(env.ledger)["sessions"]["sess-old"]
        self.assertEqual(old["status"], "resumable")
        self.assertNotIn("superseded_by", old)
        self.assertEqual(old["compensation_reason"], "head_drift")

    def test_compensate_ledger_real_lock_error_keeps_intent_pending_for_retry(self):
        env = _RotationEnv(self.base, "compensate-real-lock")
        with self.assertRaises(RuntimeError):
            env.plan(turn_enqueue_fn=lambda _intent: (_ for _ in ()).throw(RuntimeError("crash")))
        self.assertEqual(read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
        with mock.patch.object(
                rotation, "locked_session_ledger",
                side_effect=SessionThreadLedgerLockError("session_ledger_lock_failed")):
            with self.assertRaises(SessionThreadLedgerLockError):
                reconcile_rotation_intent(
                    env.root, env.ledger, ROTATION_ID, current_head="e" * 40)
        self.assertEqual(read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
        old = load_session_ledger(env.ledger)["sessions"]["sess-old"]
        self.assertEqual(old["status"], "superseded")
        results = reconcile_pending_rotations(env.root, env.ledger, current_head="e" * 40)
        self.assertEqual([row["stage"] for row in results], ["aborted_conflict"])
        intent = read_rotation_intent(env.root, ROTATION_ID)
        self.assertEqual(intent.get("metadata", {}).get("conflict_reason"), "head_drift")
        old = load_session_ledger(env.ledger)["sessions"]["sess-old"]
        self.assertEqual(old["status"], "resumable")
        self.assertNotIn("superseded_by", old)
        self.assertNotIn("superseded", old)
        self.assertEqual(old["compensation_reason"], "head_drift")
        self.assertNotIn(_new_session_id(), load_session_ledger(env.ledger)["sessions"])

    def test_competing_intents_do_not_block_remaining_pending_intents(self):
        env = _RotationEnv(self.base, "competing")
        self.assertEqual(env.plan()["stage"], "completed")
        _append_ledger_session(env.ledger, "sess-other")
        _commit_test_intent(
            env.root, rotation_id="rot-competing", old_session_id="sess-old",
            new_session_id="rot-comp-new", new_turn_id="turn-competing")
        _commit_test_intent(
            env.root, rotation_id="rot-other", old_session_id="sess-other",
            new_session_id="rot-other-new", new_turn_id="turn-other")
        results = reconcile_pending_rotations(env.root, env.ledger)
        by_id = {row["rotation_id"]: row for row in results}
        self.assertEqual(by_id["rot-competing"]["stage"], "aborted_conflict")
        self.assertEqual(
            by_id["rot-competing"].get("metadata", {}).get("conflict_reason"),
            "old_session_already_superseded")
        self.assertEqual(by_id["rot-other"]["stage"], "completed")
        sessions = load_session_ledger(env.ledger)["sessions"]
        self.assertEqual(sessions["sess-old"]["status"], "superseded")
        self.assertEqual(sessions["sess-old"]["superseded_by"], _new_session_id())
        self.assertNotIn("rot-comp-new", sessions)
        self.assertEqual(sessions["sess-other"]["superseded_by"], "rot-other-new")
        self.assertIn("rot-other-new", sessions)

    def test_recover_refuses_to_clobber_newer_superseded_by(self):
        env = _RotationEnv(self.base, "recover-newer")
        aborted = env.plan(expected_head="e" * 40, rotation_id="rot-old-abort")
        self.assertEqual(aborted["stage"], "aborted_conflict")
        self.assertEqual(env.plan(rotation_id="rot-newer")["stage"], "completed")
        newer_id = _new_session_id("rot-newer")
        sessions = load_session_ledger(env.ledger)["sessions"]
        self.assertEqual(sessions["sess-old"]["superseded_by"], newer_id)
        with self.assertRaises(SessionRotationError) as caught:
            recover_aborted_rotation(
                env.root, env.ledger, "rot-old-abort", actor_role="owner")
        self.assertEqual(caught.exception.code, "old_session_superseded_by_another_rotation")
        sessions = load_session_ledger(env.ledger)["sessions"]
        self.assertEqual(sessions["sess-old"]["status"], "superseded")
        self.assertEqual(sessions["sess-old"]["superseded_by"], newer_id)
        self.assertIn(newer_id, sessions)

    def test_full_write_target_rejected_before_ledger_marking(self):
        env = _RotationEnv(self.base, "full-write-target")
        with self.assertRaises(SessionRotationError) as caught:
            env.plan(new_permission_set="full_write")
        self.assertEqual(caught.exception.code, "unsupported_permission_set")
        self.assertIsNone(read_rotation_intent(env.root, ROTATION_ID))
        old = load_session_ledger(env.ledger)["sessions"]["sess-old"]
        self.assertEqual(old["status"], "active")
        self.assertNotIn("superseded_by", old)

    def test_workspace_write_requires_work_executor_and_binds_approval(self):
        with _legacy_rotation_resolver():
            env = _RotationEnv(self.base, "work-exec")
            direct = {
                "rotation_id": "rot-m4-direct", "project_id": "project-1",
                "old_session_id": "sess-old", "new_session_id": "rot-m4-new",
                "new_turn_id": "turn-m4-direct", "new_permission_set": "workspace_write",
                "expected_head": WS_HEAD, "handoff_envelope": {"next_recommended_action": "work"},
            }
            rejected = enqueue_rotation_turn(env.root, direct)
            self.assertEqual((rejected["action"], rejected["reason"]),
                             ("rejected", "work_executor_unavailable"))
            self.assertIsNone(get_task_turn(env.root, "turn-m4-direct"))
            aborted = env.plan(new_permission_set="workspace_write")
            self.assertEqual(aborted["stage"], "aborted_conflict")
            self.assertEqual(
                aborted.get("metadata", {}).get("conflict_reason"),
                "work_executor_unavailable")
            old = load_session_ledger(env.ledger)["sessions"]["sess-old"]
            self.assertEqual(old["status"], "resumable")
            self.assertNotIn("superseded_by", old)
            self.assertNotIn("superseded", old)
            self.assertEqual(old["compensation_reason"], "work_executor_unavailable")
            self.assertNotIn(_new_session_id(), load_session_ledger(env.ledger)["sessions"])
            self.assertEqual(list_task_turns(env.root), [])
            ready = _RotationEnv(self.base, "work-exec-ok")
            _write_work_executor(ready.root)
            self.assertEqual(ready.plan(new_permission_set="workspace_write")["stage"], "completed")
            turn = get_task_turn(ready.root, _new_turn_id())
            self.assertEqual(turn["status"], "awaiting_approval")
            self.assertEqual(turn["required_permission"], "workspace_write")
            self.assertEqual(turn["approved_pool"], "pool-a")
            self.assertEqual(turn["approved_model"], "m-a")
            self.assertTrue(turn.get("approval_digest"))
            self.assertTrue(turn.get("executor_fingerprint"))
            self.assertTrue(turn.get("approval_required"))

    def test_work_enqueue_compensation_does_not_block_next_pending_intent(self):
        env = _RotationEnv(self.base, "work-compensate-next")
        aborted = env.plan(new_permission_set="workspace_write")
        self.assertEqual(aborted["stage"], "aborted_conflict")
        self.assertEqual(
            aborted.get("metadata", {}).get("conflict_reason"),
            "work_executor_unavailable")
        old = load_session_ledger(env.ledger)["sessions"]["sess-old"]
        self.assertEqual(old["status"], "resumable")
        self.assertNotIn("superseded_by", old)
        self.assertNotIn("superseded", old)
        self.assertEqual(list_task_turns(env.root), [])
        self.assertNotIn(_new_session_id(), load_session_ledger(env.ledger)["sessions"])
        _append_ledger_session(env.ledger, "sess-other")
        _commit_test_intent(
            env.root, rotation_id="rot-m4-other", old_session_id="sess-other",
            new_session_id="rot-m4-other-new", new_turn_id="turn-m4-other",
            permission_set="readonly")
        results = reconcile_pending_rotations(env.root, env.ledger)
        by_id = {row["rotation_id"]: row for row in results}
        self.assertEqual(by_id["rot-m4-other"]["stage"], "completed")
        sessions = load_session_ledger(env.ledger)["sessions"]
        self.assertEqual(sessions["sess-other"]["status"], "superseded")
        self.assertEqual(sessions["sess-other"]["superseded_by"], "rot-m4-other-new")
        self.assertEqual(sessions["sess-old"]["status"], "resumable")
        self.assertIn("turn-m4-other", {row["turn_id"] for row in list_task_turns(env.root)})

    def test_enqueue_rotation_turn_uses_project_pool_gates_when_config_omitted(self):
        with _legacy_rotation_resolver():
            env = _RotationEnv(self.base, "pool-gate-default-config")
            _write_work_executor(env.root)
            intent = {
                "rotation_id": "rot-gate", "project_id": "project-1",
                "old_session_id": "sess-old", "new_session_id": "rot-gate-new",
                "new_turn_id": "turn-gate", "new_permission_set": "workspace_write",
                "expected_head": WS_HEAD,
                "handoff_envelope": {"next_recommended_action": "work"},
            }
            _write_pool_gate_config(env.root, pool_a_enabled=False)
            blocked = enqueue_rotation_turn(env.root, intent, effective_config=None)
            self.assertEqual((blocked["action"], blocked["reason"]),
                             ("rejected", "work_executor_unavailable"))
            self.assertIsNone(get_task_turn(env.root, "turn-gate"))
            self.assertEqual(list_task_turns(env.root), [])
            _write_pool_gate_config(env.root, pool_a_enabled=True)
            allowed = enqueue_rotation_turn(env.root, intent, effective_config=None)
            self.assertEqual(allowed["action"], "enqueued")
            turn = get_task_turn(env.root, "turn-gate")
            self.assertEqual(turn["status"], "awaiting_approval")
            self.assertEqual(turn["approved_pool"], "pool-a")

    def test_write_rotations_bind_approval_and_transition_to_queued(self):
        for permission in ("workspace_write", "network_write"):
            with self.subTest(permission=permission):
                env = _RotationEnv(self.base, "write-bind-" + permission)
                _write_work_executor(env.root)
                self.assertEqual(env.plan(new_permission_set=permission)["stage"], "completed")
                turn_id = _new_turn_id()
                turn = get_task_turn(env.root, turn_id)
                self.assertEqual(turn["status"], "awaiting_approval")
                self.assertEqual(turn["required_permission"], permission)
                for field in ("approved_pool", "approved_model", "approval_digest",
                              "approval_expires_at"):
                    self.assertTrue(turn.get(field), field)
                transition_approval_turn(
                    resolve_turn_store_dir(env.root, None), turn_id=turn_id,
                    action="allow_once", actor_id="owner", actor_role="owner",
                    live_revision=WS_HEAD, project_root=env.root,
                    read_turn=lambda tid, strict_corrupt=False: get_task_turn(
                        env.root, tid, strict_corrupt=strict_corrupt),
                    update_turn=lambda tid, patch: update_task_turn(env.root, tid, patch))
                self.assertEqual(get_task_turn(env.root, turn_id)["status"], "queued")

    def test_m4_replay_existing_write_turn_recovers_idempotently_when_pool_disabled(self):
        real_advance = rotation.advance_rotation_intent_stage

        def crash_before_turn_enqueued(project_root, rotation_id, next_stage, **kwargs):
            if next_stage == "turn_enqueued":
                raise RuntimeError("crash after turn created")
            return real_advance(project_root, rotation_id, next_stage, **kwargs)

        for permission in ("workspace_write", "network_write"):
            with self.subTest(permission=permission):
                env = _RotationEnv(self.base, "replay-pool-off-" + permission)
                _write_work_executor(env.root)
                _write_pool_gate_config(env.root, pool_a_enabled=True)
                with mock.patch.object(
                        rotation, "advance_rotation_intent_stage",
                        side_effect=crash_before_turn_enqueued):
                    with self.assertRaises(RuntimeError):
                        env.plan(new_permission_set=permission)
                self.assertEqual(
                    read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
                turn_id = _new_turn_id()
                turn = get_task_turn(env.root, turn_id)
                self.assertEqual(turn["status"], "awaiting_approval")
                self.assertEqual(turn["required_permission"], permission)
                _write_pool_gate_config(env.root, pool_a_enabled=False)
                results = reconcile_pending_rotations(env.root, env.ledger)
                self.assertEqual([row["stage"] for row in results], ["completed"])
                sessions = load_session_ledger(env.ledger)["sessions"]
                new_id = _new_session_id()
                self.assertEqual(sessions["sess-old"]["status"], "superseded")
                self.assertEqual(sessions["sess-old"]["superseded_by"], new_id)
                self.assertIn(new_id, sessions)
                self.assertEqual(sessions[new_id]["status"], "active")
                self.assertEqual(len(list_task_turns(env.root)), 1)
                self.assertEqual(get_task_turn(env.root, turn_id)["status"], "awaiting_approval")

    def test_m4_abort_with_existing_write_turn_cancels_turn_so_it_cannot_be_approved(self):
        real_advance = rotation.advance_rotation_intent_stage

        def crash_before_turn_enqueued(project_root, rotation_id, next_stage, **kwargs):
            if next_stage == "turn_enqueued":
                raise RuntimeError("crash after turn created")
            return real_advance(project_root, rotation_id, next_stage, **kwargs)

        for permission in ("workspace_write", "network_write"):
            with self.subTest(permission=permission):
                env = _RotationEnv(self.base, "abort-orphan-" + permission)
                _write_work_executor(env.root)
                with mock.patch.object(
                        rotation, "advance_rotation_intent_stage",
                        side_effect=crash_before_turn_enqueued):
                    with self.assertRaises(RuntimeError):
                        env.plan(new_permission_set=permission)
                self.assertEqual(
                    read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
                turn_id = _new_turn_id()
                self.assertEqual(get_task_turn(env.root, turn_id)["status"], "awaiting_approval")
                aborted = reconcile_rotation_intent(
                    env.root, env.ledger, ROTATION_ID, current_head="e" * 40)
                self.assertEqual(aborted["stage"], "aborted_conflict")
                sessions = load_session_ledger(env.ledger)["sessions"]
                self.assertEqual(sessions["sess-old"]["status"], "resumable")
                self.assertNotIn(_new_session_id(), sessions)
                turn = get_task_turn(env.root, turn_id)
                self.assertEqual(turn["status"], "cancelled")
                self.assertTrue(turn.get("cancel_requested"))
                self.assertEqual(turn.get("error_code"), "rotation_aborted:head_drift")
                turns_dir = resolve_turn_store_dir(env.root, None)

                def read_turn(tid, strict_corrupt=False):
                    return get_task_turn(env.root, tid, strict_corrupt=strict_corrupt)

                def update_turn(tid, patch):
                    return update_task_turn(env.root, tid, patch)

                with self.assertRaises(ApprovalError) as caught:
                    transition_approval_with_session_grant(
                        turns_dir, turn_id=turn_id, action="allow_once", actor_id="owner",
                        actor_role="owner", live_revision=WS_HEAD, read_turn=read_turn,
                        update_turn=update_turn)
                self.assertEqual(caught.exception.code, "approval_already_settled")
                with self.assertRaises(ApprovalError) as caught:
                    transition_approval_turn(
                        turns_dir, turn_id=turn_id, action="allow_once", actor_id="owner",
                        actor_role="owner", live_revision=WS_HEAD, read_turn=read_turn,
                        update_turn=update_turn)
                self.assertEqual(caught.exception.code, "approval_already_settled")
                self.assertEqual(get_task_turn(env.root, turn_id)["status"], "cancelled")

    def test_m4_replay_a_unreadable_turn_blocks_aborted_conflict_until_readable(self):
        for permission in ("workspace_write", "network_write"):
            with self.subTest(permission=permission):
                env = _RotationEnv(self.base, "replay-a-" + permission)
                turn_id = _seed_ledger_marked_with_write_turn(env, permission)
                self.assertEqual(
                    read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
                self.assertEqual(
                    get_task_turn(env.root, turn_id)["status"], "awaiting_approval")
                with mock.patch.object(
                        rotation, "get_task_turn",
                        side_effect=OSError("simulated unreadable turn")):
                    with self.assertRaises(SessionRotationError) as caught:
                        reconcile_rotation_intent(
                            env.root, env.ledger, ROTATION_ID, current_lease_epoch=8)
                self.assertEqual(
                    caught.exception.code, "rotation_turn_cancel_unverifiable")
                self.assertEqual(
                    read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
                self.assertEqual(
                    get_task_turn(env.root, turn_id)["status"], "awaiting_approval")
                record = reconcile_rotation_intent(env.root, env.ledger, ROTATION_ID)
                self.assertEqual(record["stage"], "aborted_conflict")
                sessions = load_session_ledger(env.ledger)["sessions"]
                self.assertEqual(sessions["sess-old"]["status"], "resumable")
                self.assertNotIn("superseded_by", sessions["sess-old"])
                self.assertNotIn(_new_session_id(), sessions)
                turn = get_task_turn(env.root, turn_id)
                self.assertEqual(turn["status"], "cancelled")
                with self.assertRaises(ApprovalError) as rejected:
                    transition_approval_turn(
                        resolve_turn_store_dir(env.root, None), turn_id=turn_id,
                        action="allow_once", actor_id="owner", actor_role="owner",
                        live_revision=WS_HEAD,
                        read_turn=lambda tid, strict_corrupt=False: get_task_turn(
                            env.root, tid, strict_corrupt=strict_corrupt),
                        update_turn=lambda tid, patch: update_task_turn(
                            env.root, tid, patch))
                self.assertEqual(rejected.exception.code, "approval_already_settled")

    def test_m4_replay_b_post_compensation_sqlite_lock_failure_converges_to_aborted_conflict(self):
        real_advance = rotation.advance_rotation_intent_stage
        for permission in ("workspace_write", "network_write"):
            with self.subTest(permission=permission):
                env = _RotationEnv(self.base, "replay-b-" + permission)
                turn_id = _seed_ledger_marked_with_write_turn(env, permission)
                failed = {"done": False}

                def fail_aborted_once(project_root, rotation_id, next_stage, **kwargs):
                    if next_stage == "aborted_conflict" and not failed["done"]:
                        failed["done"] = True
                        raise ProjectSemanticStoreError("sqlite_write_locked")
                    return real_advance(project_root, rotation_id, next_stage, **kwargs)

                with mock.patch.object(
                        rotation, "advance_rotation_intent_stage",
                        side_effect=fail_aborted_once):
                    with self.assertRaises(SessionRotationError) as caught:
                        reconcile_rotation_intent(
                            env.root, env.ledger, ROTATION_ID, current_lease_epoch=8)
                self.assertEqual(caught.exception.code, "sqlite_write_locked")
                self.assertEqual(
                    read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
                ledger = load_session_ledger(env.ledger)
                self.assertEqual(ledger["sessions"]["sess-old"]["status"], "resumable")
                self.assertNotIn("superseded_by", ledger["sessions"]["sess-old"])
                self.assertNotIn(_new_session_id(), ledger["sessions"])
                self.assertEqual(
                    get_task_turn(env.root, turn_id)["status"], "cancelled")
                results = reconcile_pending_rotations(env.root, env.ledger)
                self.assertEqual([row["stage"] for row in results], ["aborted_conflict"])
                intent = read_rotation_intent(env.root, ROTATION_ID)
                self.assertEqual(intent["stage"], "aborted_conflict")
                ledger = load_session_ledger(env.ledger)
                self.assertEqual(ledger["sessions"]["sess-old"]["status"], "resumable")
                self.assertNotIn("superseded_by", ledger["sessions"]["sess-old"])
                self.assertNotIn(_new_session_id(), ledger["sessions"])
                self.assertEqual(
                    get_task_turn(env.root, turn_id)["status"], "cancelled")
                self.assertEqual(list_pending_rotation_intents(env.root), [])

    def test_m4_replay_b_enqueue_rejects_cancelled_or_unreadable_turn(self):
        with _legacy_rotation_resolver():
            for permission in ("readonly", "workspace_write", "network_write"):
                with self.subTest(permission=permission):
                    env = _RotationEnv(self.base, "enqueue-replay-" + permission)
                    if permission != "readonly":
                        _write_work_executor(env.root)
                    intent = {
                        "rotation_id": "rot-enq-" + permission, "project_id": "project-1",
                        "old_session_id": "sess-old", "new_session_id": "rot-enq-new",
                        "new_turn_id": "turn-enq-" + permission,
                        "new_permission_set": permission, "expected_head": WS_HEAD,
                        "handoff_envelope": {"next_recommended_action": "work"},
                    }
                    first = enqueue_rotation_turn(env.root, intent)
                    self.assertEqual(first["action"], "enqueued")
                    cancel_task_turn(
                        env.root, intent["new_turn_id"], reason="test_cancel")
                    cancelled = enqueue_rotation_turn(env.root, intent)
                    self.assertEqual(
                        (cancelled["action"], cancelled["reason"]),
                        ("rejected", "rotation_turn_already_cancelled"))
                    with mock.patch(
                            "synodx.orchestration.sessions.session_intent_consumer.get_task_turn",
                            side_effect=OSError("unreadable")):
                        unreadable = enqueue_rotation_turn(env.root, intent)
                    self.assertEqual(
                        (unreadable["action"], unreadable["reason"]),
                        ("rejected", "turn_read_unverifiable"))

    def test_r5_custom_ledger_hub_reconcile_fails_closed_and_cli_retry_completes(self):
        real_advance = rotation.advance_rotation_intent_stage

        def lock_before_turn_enqueued(project_root, rotation_id, next_stage, **kwargs):
            if next_stage == "turn_enqueued":
                raise ProjectSemanticStoreError("sqlite_write_locked")
            return real_advance(project_root, rotation_id, next_stage, **kwargs)

        for permission in ("workspace_write", "network_write"):
            with self.subTest(permission=permission):
                name = "r5-custom-" + permission
                custom_ledger = self.base / (name + "-custom") / "custom-ledger.json"
                env = _RotationEnv(self.base, name, ledger_path=custom_ledger)
                default_ledger = unified_scheduler_hub._session_ledger_path(env.root)
                self.assertNotEqual(
                    rotation._normalize_worktree(custom_ledger),
                    rotation._normalize_worktree(default_ledger))
                entry = _wire_hub_rotation_project(env)
                _write_work_executor(env.root)
                with mock.patch.object(
                        rotation, "advance_rotation_intent_stage",
                        side_effect=lock_before_turn_enqueued):
                    with self.assertRaises(SessionRotationError) as caught:
                        env.plan(new_permission_set=permission)
                self.assertEqual(caught.exception.code, "sqlite_write_locked")
                turn_id = _new_turn_id()
                new_id = _new_session_id()
                self.assertEqual(
                    read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
                self.assertEqual(
                    get_task_turn(env.root, turn_id)["status"], "awaiting_approval")
                hub = UnifiedSchedulerHub(
                    env.root, project_entries=[entry], executor_fn=_Recorder(),
                    poll_interval_sec=0.02, priority_queue_policy={"enabled": False})
                self.addCleanup(hub.stop, 0.5)
                hub._reconcile_project_rotations()
                with self.assertRaises(SessionRotationError) as mismatched:
                    reconcile_rotation_intent(env.root, default_ledger, ROTATION_ID)
                self.assertEqual(mismatched.exception.code, "rotation_ledger_mismatch")
                self.assertEqual(
                    read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
                self.assertEqual(
                    get_task_turn(env.root, turn_id)["status"], "awaiting_approval")
                sessions = load_session_ledger(env.ledger)["sessions"]
                self.assertEqual(sessions["sess-old"]["status"], "superseded")
                self.assertEqual(sessions["sess-old"]["superseded_by"], new_id)
                self.assertEqual(sessions[new_id]["status"], "active")
                pending = list_pending_rotation_intents(env.root)
                self.assertEqual([row["rotation_id"] for row in pending], [ROTATION_ID])
                results = reconcile_pending_rotations(
                    env.root, env.ledger, current_head=WS_HEAD)
                self.assertEqual([row["stage"] for row in results], ["completed"])
                self.assertEqual(
                    read_rotation_intent(env.root, ROTATION_ID)["stage"], "completed")
                self.assertEqual(
                    get_task_turn(env.root, turn_id)["status"], "awaiting_approval")
                sessions = load_session_ledger(env.ledger)["sessions"]
                self.assertEqual(sessions["sess-old"]["status"], "superseded")
                self.assertEqual(sessions["sess-old"]["superseded_by"], new_id)
                self.assertEqual(sessions[new_id]["status"], "active")
                self.assertEqual(list_pending_rotation_intents(env.root), [])

    def test_r5_legacy_intent_missing_old_session_unverifiable_then_converges(self):
        real_advance = rotation.advance_rotation_intent_stage
        real_build = rotation._build_intent_record

        def legacy_build(**kwargs):
            record = real_build(**kwargs)
            record.pop("session_ledger_path", None)
            return record

        def lock_before_turn_enqueued(project_root, rotation_id, next_stage, **kwargs):
            if next_stage == "turn_enqueued":
                raise ProjectSemanticStoreError("sqlite_write_locked")
            return real_advance(project_root, rotation_id, next_stage, **kwargs)

        for permission in ("workspace_write", "network_write"):
            with self.subTest(permission=permission):
                name = "r5-legacy-" + permission
                env = _RotationEnv(self.base, name)
                _write_work_executor(env.root)
                with mock.patch.object(
                        rotation, "_build_intent_record", side_effect=legacy_build), \
                        mock.patch.object(
                            rotation, "advance_rotation_intent_stage",
                            side_effect=lock_before_turn_enqueued):
                    with self.assertRaises(SessionRotationError) as caught:
                        env.plan(new_permission_set=permission)
                self.assertEqual(caught.exception.code, "sqlite_write_locked")
                intent = read_rotation_intent(env.root, ROTATION_ID)
                self.assertNotIn("session_ledger_path", intent)
                self.assertEqual(intent["stage"], "ledger_marked")
                turn_id = _new_turn_id()
                self.assertEqual(
                    get_task_turn(env.root, turn_id)["status"], "awaiting_approval")
                other_ledger = self.base / (name + "-other") / "empty-ledger.json"
                other_ledger.parent.mkdir(parents=True, exist_ok=True)
                save_session_ledger(other_ledger, empty_session_ledger())
                with self.assertRaises(SessionRotationError) as unverifiable:
                    reconcile_rotation_intent(env.root, other_ledger, ROTATION_ID)
                self.assertEqual(
                    unverifiable.exception.code, "rotation_ledger_unverifiable")
                self.assertEqual(
                    read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
                self.assertEqual(
                    get_task_turn(env.root, turn_id)["status"], "awaiting_approval")
                results = reconcile_pending_rotations(
                    env.root, env.ledger, current_head=WS_HEAD)
                self.assertEqual([row["stage"] for row in results], ["completed"])
                sessions = load_session_ledger(env.ledger)["sessions"]
                new_id = _new_session_id()
                self.assertEqual(sessions["sess-old"]["status"], "superseded")
                self.assertEqual(sessions["sess-old"]["superseded_by"], new_id)
                self.assertEqual(sessions[new_id]["status"], "active")
                self.assertEqual(
                    get_task_turn(env.root, turn_id)["status"], "awaiting_approval")
                self.assertEqual(list_pending_rotation_intents(env.root), [])

    def test_r6_hub_latch_recovers_after_reconcile_and_preserves_real_isolation(self):
        real_advance = rotation.advance_rotation_intent_stage

        def lock_before_turn_enqueued(project_root, rotation_id, next_stage, **kwargs):
            if next_stage == "turn_enqueued":
                raise ProjectSemanticStoreError("sqlite_write_locked")
            return real_advance(project_root, rotation_id, next_stage, **kwargs)

        for permission in ("workspace_write", "network_write"):
            with self.subTest(permission=permission):
                name = "r6-latch-" + permission
                custom_ledger = self.base / (name + "-custom") / "custom-ledger.json"
                env = _RotationEnv(self.base, name, ledger_path=custom_ledger)
                entry = _wire_hub_rotation_project(env)
                _write_work_executor(env.root)
                with mock.patch.object(
                        rotation, "advance_rotation_intent_stage",
                        side_effect=lock_before_turn_enqueued):
                    with self.assertRaises(SessionRotationError):
                        env.plan(new_permission_set=permission)
                self.assertEqual(
                    read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
                recorder = _Recorder()
                hub = UnifiedSchedulerHub(
                    env.root, project_entries=[entry], executor_fn=recorder,
                    poll_interval_sec=0.02, priority_queue_policy={"enabled": False})
                self.addCleanup(hub.stop, 0.5)
                project_id = entry["project_id"]
                hub._reconcile_project_rotations()
                self.assertEqual(
                    hub.status(env.root)["projects"][0]["latched_code"],
                    "session_rotation_ledger_unverifiable")
                create_task_turn(env.root, prompt="normal-turn",
                                 extra_fields={"priority_class": "P2"})
                bridge = hub._projects[project_id].bridge
                self.assertFalse(bridge.run_next_turn_once())
                self.assertEqual(recorder.calls, [])
                results = reconcile_pending_rotations(
                    env.root, env.ledger, current_head=WS_HEAD)
                self.assertEqual([row["stage"] for row in results], ["completed"])
                hub._reconcile_project_rotations()
                self.assertEqual(
                    hub.status(env.root)["projects"][0]["latched_code"], "")
                self.assertTrue(bridge.run_next_turn_once())
                self.assertEqual(len(recorder.calls), 1)
                hub._latch(project_id, "worktree_isolation_persist_failed")
                create_task_turn(env.root, prompt="blocked-turn",
                                 extra_fields={"priority_class": "P2"})
                hub._reconcile_project_rotations()
                self.assertEqual(
                    hub.status(env.root)["projects"][0]["latched_code"],
                    "worktree_isolation_persist_failed")
                self.assertFalse(bridge.run_next_turn_once())
                self.assertEqual(len(recorder.calls), 1)

    def test_r6_legacy_intent_same_session_id_in_other_ledger_stays_unverifiable(self):
        real_advance = rotation.advance_rotation_intent_stage
        real_build = rotation._build_intent_record

        def legacy_build(**kwargs):
            record = real_build(**kwargs)
            record.pop("session_ledger_path", None)
            return record

        def lock_before_turn_enqueued(project_root, rotation_id, next_stage, **kwargs):
            if next_stage == "turn_enqueued":
                raise ProjectSemanticStoreError("sqlite_write_locked")
            return real_advance(project_root, rotation_id, next_stage, **kwargs)

        for permission in ("workspace_write", "network_write"):
            with self.subTest(permission=permission):
                name = "r6-legacy-collision-" + permission
                custom_ledger = self.base / (name + "-custom") / "custom-ledger.json"
                env = _RotationEnv(self.base, name, ledger_path=custom_ledger)
                entry = _wire_hub_rotation_project(env)
                _write_work_executor(env.root)
                default_ledger = unified_scheduler_hub._session_ledger_path(env.root)
                self.assertNotEqual(
                    rotation._normalize_worktree(custom_ledger),
                    rotation._normalize_worktree(default_ledger))
                default_ledger.parent.mkdir(parents=True, exist_ok=True)
                _write_ledger(default_ledger, status="active", permission_set="full_write")
                with mock.patch.object(
                        rotation, "_build_intent_record", side_effect=legacy_build), \
                        mock.patch.object(
                            rotation, "advance_rotation_intent_stage",
                            side_effect=lock_before_turn_enqueued):
                    with self.assertRaises(SessionRotationError):
                        env.plan(new_permission_set=permission)
                intent = read_rotation_intent(env.root, ROTATION_ID)
                self.assertNotIn("session_ledger_path", intent)
                self.assertEqual(intent["stage"], "ledger_marked")
                turn_id, new_id = _new_turn_id(), _new_session_id()
                self.assertEqual(
                    get_task_turn(env.root, turn_id)["status"], "awaiting_approval")
                hub = UnifiedSchedulerHub(
                    env.root, project_entries=[entry], executor_fn=_Recorder(),
                    poll_interval_sec=0.02, priority_queue_policy={"enabled": False})
                self.addCleanup(hub.stop, 0.5)
                hub._reconcile_project_rotations()
                self.assertEqual(
                    hub.status(env.root)["projects"][0]["latched_code"],
                    "session_rotation_ledger_unverifiable")
                with self.assertRaises(SessionRotationError) as unverifiable:
                    reconcile_rotation_intent(env.root, default_ledger, ROTATION_ID)
                self.assertEqual(
                    unverifiable.exception.code, "rotation_ledger_unverifiable")
                self.assertEqual(
                    read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
                self.assertEqual(
                    get_task_turn(env.root, turn_id)["status"], "awaiting_approval")
                custom_sessions = load_session_ledger(env.ledger)["sessions"]
                self.assertEqual(custom_sessions["sess-old"]["status"], "superseded")
                self.assertEqual(custom_sessions["sess-old"]["superseded_by"], new_id)
                self.assertEqual(custom_sessions[new_id]["status"], "active")
                results = reconcile_pending_rotations(
                    env.root, env.ledger, current_head=WS_HEAD)
                self.assertEqual([row["stage"] for row in results], ["completed"])
                hub._reconcile_project_rotations()
                self.assertEqual(
                    hub.status(env.root)["projects"][0]["latched_code"], "")

    def test_r6_legacy_replay_b_after_compensation_converges(self):
        real_advance = rotation.advance_rotation_intent_stage
        real_build = rotation._build_intent_record

        def legacy_build(**kwargs):
            record = real_build(**kwargs)
            record.pop("session_ledger_path", None)
            return record

        def crash_before_turn_enqueued(project_root, rotation_id, next_stage, **kwargs):
            if next_stage == "turn_enqueued":
                raise RuntimeError("crash after turn created")
            return real_advance(project_root, rotation_id, next_stage, **kwargs)

        for permission in ("workspace_write", "network_write"):
            with self.subTest(permission=permission):
                env = _RotationEnv(self.base, "r6-legacy-replay-b-" + permission)
                _write_work_executor(env.root)
                with mock.patch.object(
                        rotation, "_build_intent_record", side_effect=legacy_build), \
                        mock.patch.object(
                            rotation, "advance_rotation_intent_stage",
                            side_effect=crash_before_turn_enqueued):
                    with self.assertRaises(RuntimeError):
                        env.plan(new_permission_set=permission)
                intent = read_rotation_intent(env.root, ROTATION_ID)
                self.assertNotIn("session_ledger_path", intent)
                self.assertEqual(intent["stage"], "ledger_marked")
                failed = {"done": False}

                def fail_aborted_once(project_root, rotation_id, next_stage, **kwargs):
                    if next_stage == "aborted_conflict" and not failed["done"]:
                        failed["done"] = True
                        raise ProjectSemanticStoreError("sqlite_write_locked")
                    return real_advance(project_root, rotation_id, next_stage, **kwargs)

                with mock.patch.object(
                        rotation, "advance_rotation_intent_stage",
                        side_effect=fail_aborted_once):
                    with self.assertRaises(SessionRotationError) as caught:
                        reconcile_rotation_intent(
                            env.root, env.ledger, ROTATION_ID, current_lease_epoch=8)
                self.assertEqual(caught.exception.code, "sqlite_write_locked")
                self.assertEqual(
                    read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
                old = load_session_ledger(env.ledger)["sessions"]["sess-old"]
                self.assertEqual(old["status"], "resumable")
                self.assertNotIn("superseded_by", old)
                self.assertEqual(old["rotation_meta"]["rotation_id"], ROTATION_ID)
                results = reconcile_pending_rotations(env.root, env.ledger)
                self.assertEqual([row["stage"] for row in results], ["aborted_conflict"])
                self.assertEqual(
                    read_rotation_intent(env.root, ROTATION_ID)["stage"], "aborted_conflict")
                self.assertEqual(list_pending_rotation_intents(env.root), [])

    def test_validate_serialized_handoff_bytes(self):
        payload = {"a": "中"}
        expected = len(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        self.assertEqual(validate_serialized_handoff_bytes(payload), expected)
        with self.assertRaises(SessionHandoffError) as caught:
            validate_serialized_handoff_bytes({"a": "中" * 2000})
        self.assertEqual(caught.exception.code, "handoff_envelope_exceeds_limit")


class _HandoffBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="rot-handoff-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        env_patch = mock.patch.dict(os.environ, {
            "SYNODX_WATCHDOG_TELEMETRY_PATH": str(self.base / "telemetry.json")})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def _bridge(self, root, recorder):
        return MobileTaskBridge(root, executor_fn=recorder,
                                live_revision_fn=lambda: WS_HEAD)

    def _rendered_for_turn(self, root, turn, envelope):
        raw = _canonical_envelope_text(envelope)
        return render.build_turn_prompt(root, {**turn, "prompt": raw})


class RotationHandoffContractTests(_HandoffBase):
    def test_checkpoint_session_mismatch_rejected_and_visibility_inherited(self):
        env = _RotationEnv(self.base, "session-check")
        ledger = load_session_ledger(env.ledger)
        old = ledger["sessions"]["sess-old"]
        old.update(owner_actor_id="owner-a", owner_id="owner-b",
                   authorized_actors=["alice"], authorized_actor_ids=["bob"],
                   grants=[{"grant_id": "old-grant"}], session_grant_id="sgr-old")
        save_session_ledger(env.ledger, ledger)
        mismatched = _checkpoint(env.anchor, session_id="sess-unrelated")
        with self.assertRaises(SessionRotationError) as caught:
            env.plan(checkpoint_data=mismatched)
        self.assertEqual(caught.exception.code, "checkpoint_session_mismatch")
        self.assertIsNone(read_rotation_intent(env.root, ROTATION_ID))
        self.assertEqual(list_task_turns(env.root), [])
        self.assertEqual(
            load_session_ledger(env.ledger)["sessions"]["sess-old"]["status"], "active")
        result = env.plan()
        self.assertEqual(result["stage"], "completed")
        sessions = load_session_ledger(env.ledger)["sessions"]
        new_session = sessions[_new_session_id()]
        self.assertEqual(new_session["owner_actor_id"], "owner-a")
        self.assertEqual(new_session["owner_id"], "owner-b")
        self.assertEqual(new_session["authorized_actors"], ["alice"])
        self.assertEqual(new_session["authorized_actor_ids"], ["bob"])
        self.assertNotIn("grants", new_session)
        self.assertNotIn("session_grant_id", new_session)
        self.assertEqual(new_session["permission_set"], "readonly")

    def test_empty_rotation_verifier_result_rejects_approval(self):
        env = _RotationEnv(self.base, "empty-verifier")
        _write_rotation_test_config(env.root, readonly=False)
        self.assertEqual(env.plan(new_permission_set="workspace_write")["stage"], "completed")
        turn_id = _new_turn_id()
        with self.assertRaises(ApprovalError) as caught:
            transition_approval_with_session_grant(
                resolve_turn_store_dir(env.root, None), turn_id=turn_id, action="allow_once",
                actor_id="owner", actor_role="owner", live_revision=WS_HEAD,
                rotation_verifier=lambda turn: None,
                read_turn=lambda tid, strict_corrupt=False: get_task_turn(
                    env.root, tid, strict_corrupt=strict_corrupt),
                update_turn=lambda tid, patch: update_task_turn(env.root, tid, patch))
        self.assertEqual(caught.exception.code, "rotation_evidence_invalid")
        self.assertEqual(get_task_turn(env.root, turn_id)["status"], "awaiting_approval")

    def test_rotation_inherits_links_once_without_copying_grants(self):
        env = _RotationEnv(self.base, "inherit-links")
        _append_ledger_session(env.ledger, "sess-peer")
        ledger = load_session_ledger(env.ledger)
        ledger["links"].append({"sessions": ["sess-old", "sess-peer"], "linked_at": 42})
        ledger["sessions"]["sess-old"]["store_session_grants"] = [{"grant_id": "secret"}]
        save_session_ledger(env.ledger, ledger)
        result = env.plan()
        self.assertEqual(result["stage"], "completed")
        rotation._mark_ledger_rotation(env.ledger, result)
        ledger = load_session_ledger(env.ledger)
        pairs = [link["sessions"] for link in ledger["links"]]
        self.assertEqual(pairs.count(sorted(["sess-old", "sess-peer"])), 1)
        self.assertEqual(pairs.count(sorted([_new_session_id(), "sess-peer"])), 1)
        self.assertNotIn("store_session_grants", ledger["sessions"][_new_session_id()])

    def test_envelope_4096_accepted_4097_manifest_and_nonfinite_rejected(self):
        env = _RotationEnv(self.base, "bound-ok")
        anchor_obj = read_execution_anchor(env.root, "ea-1")
        anchor_norm = {key: value for key, value in anchor_obj.items()}
        base_cp = normalize_semantic_checkpoint(
            _checkpoint(env.anchor, next_recommended_action="z"))
        base_env = build_checkpoint_handoff_envelope(anchor_norm, base_cp)
        pad = 4096 - len(_canonical_envelope_text(base_env).encode("utf-8"))
        exact_cp = _checkpoint(env.anchor, next_recommended_action="z" * (1 + pad))
        exact_env = build_checkpoint_handoff_envelope(
            anchor_norm, normalize_semantic_checkpoint(exact_cp))
        self.assertEqual(len(_canonical_envelope_text(exact_env).encode("utf-8")), 4096)
        self.assertEqual(env.plan(checkpoint_data=exact_cp)["stage"], "completed")
        stored = read_rotation_intent(env.root, ROTATION_ID)["handoff_envelope"]
        self.assertEqual(len(_canonical_envelope_text(stored).encode("utf-8")), 4096)
        over = _RotationEnv(self.base, "bound-over")
        over_cp = _checkpoint(over.anchor, next_recommended_action="z" * (2 + pad))
        with self.assertRaises(SessionRotationError) as caught:
            over.plan(checkpoint_data=over_cp)
        self.assertEqual(caught.exception.code, "handoff_envelope_exceeds_limit")
        self.assertIsNone(read_rotation_intent(over.root, ROTATION_ID))
        self.assertEqual(list_task_turns(over.root), [])
        manifest_env = _RotationEnv(self.base, "bound-manifest")
        huge = [{"finding_id": f"F{i}", "detail": "x" * 200} for i in range(100)]
        manifest_ref = {"ref": "manifests/cp.json", "sha256": "e" * 64,
                        "open_finding_ids": [item["finding_id"] for item in huge]}
        bulky_cp = _checkpoint(manifest_env.anchor, open_findings=huge)
        self.assertEqual(manifest_env.plan(
            checkpoint_data=bulky_cp, external_manifest_ref=manifest_ref)["stage"],
            "completed")
        stored_manifest = read_rotation_intent(
            manifest_env.root, ROTATION_ID)["handoff_envelope"]
        self.assertEqual(stored_manifest["external_manifest_ref"], manifest_ref)
        too_big_env = _RotationEnv(self.base, "bound-manifest-over")
        bulky_over = _checkpoint(
            too_big_env.anchor, open_findings=huge, next_recommended_action="y" * 3900)
        with self.assertRaises(SessionRotationError) as caught:
            too_big_env.plan(checkpoint_data=bulky_over,
                             external_manifest_ref=manifest_ref)
        self.assertEqual(caught.exception.code, "handoff_envelope_exceeds_limit")
        self.assertIsNone(read_rotation_intent(too_big_env.root, ROTATION_ID))
        self.assertEqual(list_task_turns(too_big_env.root), [])
        nonfinite = _RotationEnv(self.base, "nonfinite")
        bad_cp = _checkpoint(nonfinite.anchor,
                             open_gaps=[{"gap": float("nan")}])
        with self.assertRaises(SessionRotationError) as caught:
            nonfinite.plan(checkpoint_data=bad_cp)
        self.assertEqual(caught.exception.code, "rotation_envelope_invalid")
        self.assertIsNone(read_rotation_intent(nonfinite.root, ROTATION_ID))
        self.assertEqual(list_task_turns(nonfinite.root), [])

    def test_real_rotation_ask_end_to_end_render_and_chinese_sentinel(self):
        env = _RotationEnv(self.base, "ask-e2e")
        _write_rotation_test_config(env.root, readonly=True)
        sentinel = "未决事项-秘密哨兵-中文"
        env.checkpoint = _checkpoint(
            env.anchor, open_gaps=[sentinel],
            open_findings=[{"finding_id": "F-中文", "detail": "待办-" + sentinel}],
            next_recommended_action="继续执行-" + sentinel)
        self.assertEqual(env.plan()["stage"], "completed")
        intent = read_rotation_intent(env.root, ROTATION_ID)
        raw = _canonical_envelope_text(intent["handoff_envelope"])
        reference = approval.build_rotation_reference(ROTATION_ID, raw)
        turn_id = _new_turn_id()
        turn = get_task_turn(env.root, turn_id)
        self.assertEqual(turn["prompt"], reference)
        self.assertEqual(approval.parse_rotation_reference(turn["prompt"]),
                         (ROTATION_ID, approval.canonical_prompt_sha256(raw)))
        self.assertEqual(turn["priority_class"], "session_rotation")
        self.assertEqual(turn["mode"], "ask")
        self.assertEqual(turn["status"], "queued")
        self.assertNotIn("handoff_envelope", turn)
        self.assertNotIn("session_grant_id", turn)
        listing = json.dumps(list_task_turns(env.root, limit=100), ensure_ascii=False)
        self.assertNotIn(sentinel, listing)
        self.assertNotIn("goal_digest", listing)
        recorder = _PromptRecorder()
        bridge = self._bridge(env.root, recorder)
        self.assertTrue(bridge.run_next_turn_once())
        self.assertEqual(len(recorder.calls), 1)
        received = recorder.calls[0]["prompt"]
        expected = self._rendered_for_turn(env.root, turn, intent["handoff_envelope"])
        self.assertEqual(received, expected)
        self.assertIn(sentinel, received)
        self.assertIn("goal-1", received)
        self.assertIn(raw, received)
        self.assertEqual(get_task_turn(env.root, turn_id)["status"], "completed")
        self.assertFalse(bridge.run_next_turn_once())
        self.assertEqual(len(recorder.calls), 1)
        telemetry_path = self.base / "telemetry.json"
        if telemetry_path.is_file():
            self.assertNotIn(sentinel, telemetry_path.read_text(encoding="utf-8"))

    def test_real_rotation_work_binds_new_digest_and_executes_after_approval(self):
        env = _RotationEnv(self.base, "work-e2e")
        _write_rotation_test_config(env.root, readonly=False)
        env.checkpoint = _checkpoint(
            env.anchor, open_gaps=["工作未决-中文哨兵"],
            next_recommended_action="下一步-中文哨兵")
        self.assertEqual(env.plan(new_permission_set="workspace_write")["stage"],
                         "completed")
        intent = read_rotation_intent(env.root, ROTATION_ID)
        raw = _canonical_envelope_text(intent["handoff_envelope"])
        turn_id = _new_turn_id()
        turn = get_task_turn(env.root, turn_id)
        self.assertEqual(turn["status"], "awaiting_approval")
        self.assertEqual(turn["priority_class"], "session_rotation")
        self.assertEqual(turn["required_permission"], "workspace_write")
        self.assertEqual(turn["prompt"], approval.build_rotation_reference(ROTATION_ID, raw))
        expected = self._rendered_for_turn(env.root, turn, intent["handoff_envelope"])
        self.assertEqual(turn["frozen_prompt_sha256"],
                         render.canonical_prompt_sha256(expected))
        self.assertTrue(turn["approval_digest"])
        self.assertNotIn("session_grant_id", turn)
        recorder = _PromptRecorder()
        bridge = self._bridge(env.root, recorder)
        self.assertIsNone(bridge._next_turn())
        self.assertFalse(bridge.run_next_turn_once())
        self.assertEqual(recorder.calls, [])
        approved = _approve_rotation(env, turn_id, digest=turn["approval_digest"])
        self.assertEqual(approved["status"], "queued")
        self.assertTrue(bridge.run_next_turn_once())
        self.assertEqual(len(recorder.calls), 1)
        received = recorder.calls[0]["prompt"]
        self.assertEqual(received, expected)
        self.assertIn("工作未决-中文哨兵", received)
        self.assertIn("goal-1", received)
        self.assertEqual(get_task_turn(env.root, turn_id)["status"], "completed")
        self.assertFalse(bridge.run_next_turn_once())
        self.assertEqual(len(recorder.calls), 1)

    def test_cross_turn_old_digest_replay_rejected(self):
        old = _RotationEnv(self.base, "old-digest")
        _write_rotation_test_config(old.root, readonly=False)
        self.assertEqual(old.plan(new_permission_set="workspace_write")["stage"],
                         "completed")
        old_turn = get_task_turn(old.root, _new_turn_id())
        new = _RotationEnv(self.base, "new-digest")
        _write_rotation_test_config(new.root, readonly=False)
        self.assertEqual(new.plan(
            new_permission_set="workspace_write", rotation_id="rot-new-digest")["stage"],
            "completed")
        new_turn = get_task_turn(new.root, _new_turn_id("rot-new-digest"))
        self.assertNotEqual(old_turn["turn_id"], new_turn["turn_id"])
        self.assertNotEqual(old_turn["approval_digest"], new_turn["approval_digest"])
        with self.assertRaises(ApprovalError) as caught:
            _approve_rotation(new, new_turn["turn_id"],
                              digest=old_turn["approval_digest"])
        self.assertEqual((caught.exception.code, caught.exception.status_code),
                         ("approval_digest_mismatch", 409))
        self.assertEqual(get_task_turn(new.root, new_turn["turn_id"])["status"],
                         "awaiting_approval")
        recorder = _PromptRecorder()
        self.assertIsNone(self._bridge(new.root, recorder)._next_turn())
        self.assertEqual(recorder.calls, [])

    def test_approval_post_drift_text_anchor_and_frozen_digest_zero_calls(self):
        cases = ("text_drift", "anchor_drift", "frozen_digest_drift")
        for label in cases:
            with self.subTest(label=label):
                env = _RotationEnv(self.base, "drift-" + label)
                _write_rotation_test_config(env.root, readonly=False)
                self.assertEqual(env.plan(
                    new_permission_set="workspace_write")["stage"], "completed")
                turn_id = _new_turn_id()
                _approve_rotation(env, turn_id)
                self.assertEqual(get_task_turn(env.root, turn_id)["status"], "queued")
                if label == "text_drift":
                    _tamper_rotation_intent(
                        env.root, ROTATION_ID,
                        lambda item: item["handoff_envelope"].update(
                            {"next_recommended_action": "tampered"}))
                elif label == "anchor_drift":
                    _tamper_execution_anchor(
                        env.root, "ea-1",
                        lambda item: item.update({"goal_digest": "tampered-goal"}))
                else:
                    _tamper_turn_file(
                        env.root, turn_id,
                        lambda item: item.update({"frozen_prompt_sha256": "0" * 64}))
                recorder = _PromptRecorder()
                bridge = self._bridge(env.root, recorder)
                self.assertFalse(bridge._isolated())
                bridge.run_next_turn_once()
                self.assertEqual(recorder.calls, [])
                saved = get_task_turn(env.root, turn_id)
                self.assertEqual(saved["status"], "failed")
                self.assertIsNotNone(saved.get("error_code"))

    def test_forged_reference_empty_anchor_missing_evidence_and_prefix_prompt(self):
        env = _RotationEnv(self.base, "forged")
        _write_rotation_test_config(env.root, readonly=True)
        self.assertEqual(env.plan()["stage"], "completed")
        turn_id = _new_turn_id()
        forged = f"{approval.ROTATION_REF_PREFIX}{ROTATION_ID}:" + "0" * 64
        _tamper_turn_file(env.root, turn_id,
                          lambda item: item.update({"prompt": forged}))
        recorder = _PromptRecorder()
        bridge = self._bridge(env.root, recorder)
        # 伪造引用在取走前即校验失败：不可见、不执行，落失败终态并留原因。
        self.assertIsNone(bridge._next_turn())
        bridge.run_next_turn_once()
        self.assertEqual(recorder.calls, [])
        self.assertEqual(get_task_turn(env.root, turn_id)["status"], "failed")
        self.assertIsNotNone(get_task_turn(env.root, turn_id).get("error_code"))
        empty = _RotationEnv(self.base, "empty-anchor")
        _write_rotation_test_config(empty.root, readonly=True)
        self.assertEqual(empty.plan()["stage"], "completed")
        _tamper_rotation_intent(
            empty.root, ROTATION_ID,
            lambda item: item["handoff_envelope"].update({"anchor_id": ""}))
        recorder = _PromptRecorder()
        bridge = self._bridge(empty.root, recorder)
        bridge.run_next_turn_once()
        self.assertEqual(recorder.calls, [])
        self.assertEqual(get_task_turn(empty.root, _new_turn_id())["status"], "failed")
        missing = _RotationEnv(self.base, "missing-evidence")
        _write_rotation_test_config(missing.root, readonly=True)
        self.assertEqual(missing.plan()["stage"], "completed")
        recorder = _PromptRecorder()
        with mock.patch.object(approval, "read_rotation_intent", return_value=None):
            bridge = self._bridge(missing.root, recorder)
            bridge.run_next_turn_once()
        self.assertEqual(recorder.calls, [])
        self.assertEqual(get_task_turn(missing.root, _new_turn_id())["status"], "failed")
        ordinary = _RotationEnv(self.base, "ordinary-prefix")
        _write_rotation_test_config(ordinary.root, readonly=True)
        literal = f"{approval.ROTATION_REF_PREFIX}{ROTATION_ID}:" + "a" * 64
        normal = create_task_turn(ordinary.root, prompt=literal, mode="ask",
                                  extra_fields={"required_permission": "readonly"})
        recorder = _PromptRecorder()
        with mock.patch.object(approval, "read_rotation_intent",
                               wraps=approval.read_rotation_intent) as spy:
            bridge = self._bridge(ordinary.root, recorder)
            self.assertTrue(bridge.run_next_turn_once())
            self.assertEqual(spy.call_count, 0)
        self.assertEqual(len(recorder.calls), 1)
        self.assertIn(literal, recorder.calls[0]["prompt"])
        self.assertEqual(get_task_turn(ordinary.root, normal["turn_id"])["status"],
                         "completed")

    def test_plan_signature_and_persisted_fields_exported(self):
        signature = inspect.signature(plan_and_commit_session_rotation)
        self.assertEqual(list(signature.parameters), [
            "project_root", "session_ledger_path", "old_session_id", "anchor_id",
            "checkpoint_data", "stop_proof", "new_permission_set", "expected_head",
            "worktree_path", "lease_epoch", "rotation_id", "approval_valid",
            "external_manifest_ref", "turn_enqueue_fn", "expected_attempt_id",
            "instruction_paths", "skill_manifest_path", "policy_digest"])
        for name in ("instruction_paths", "skill_manifest_path", "policy_digest"):
            self.assertEqual(signature.parameters[name].kind, inspect.Parameter.KEYWORD_ONLY)
            self.assertIsNone(signature.parameters[name].default)
        self.assertIsNone(signature.parameters["lease_epoch"].default)
        self.assertIsNone(signature.parameters["rotation_id"].default)
        self.assertIs(signature.parameters["approval_valid"].default, True)
        env = _RotationEnv(self.base, "fields")
        self.assertEqual(env.plan()["stage"], "completed")
        intent = read_rotation_intent(env.root, ROTATION_ID)
        for key in ("rotation_id", "project_id", "old_session_id", "new_session_id",
                    "new_turn_id", "anchor_id", "execution_anchor_digest",
                    "checkpoint_id", "expected_head", "worktree_path", "lease_epoch",
                    "new_permission_set", "handoff_envelope", "session_ledger_path"):
            self.assertIn(key, intent)
        self.assertEqual(intent["stage"], "completed")

    def test_manual_stop_proof_issuance_inputs_and_attempt_mismatch(self):
        env = _RotationEnv(self.base, "cli-proof")
        env.checkpoint = _checkpoint(env.anchor, attempt_id="attempt-1")
        spec = dict(
            old_session_id="sess-old", anchor_id=env.anchor["anchor_id"],
            checkpoint_data=env.checkpoint, new_permission_set="readonly",
            expected_head=WS_HEAD, worktree_path=env.worktree, lease_epoch=7,
            rotation_id="rot-cli-h1")
        spec_path = self.base / "rotate-spec.json"
        mismatch_path = self.base / "rotate-mismatch.json"
        mismatch = dict(spec, attempt_id="attempt-other")
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        mismatch_path.write_text(json.dumps(mismatch), encoding="utf-8")
        args = type("Args", (), {"project": env.root, "ledger": env.ledger,
                                 "spec": mismatch_path})()
        with mock.patch.object(session_cli, "issue_bound_stop_proof") as issued:
            with self.assertRaises(SessionRotationError) as caught:
                session_cli._rotate_spec(args)
            self.assertEqual(caught.exception.code, "attempt_id_mismatch")
            issued.assert_not_called()
        self.assertIsNone(read_rotation_intent(env.root, "rot-cli-h1"))
        args.spec = spec_path
        with mock.patch.object(session_cli, "issue_bound_stop_proof",
                               return_value={"forged": True}) as issued:
            with self.assertRaises(SessionRotationError) as caught:
                session_cli._rotate_spec(args)
            self.assertEqual(caught.exception.code, "stop_proof_unproven")
            self.assertEqual(issued.call_count, 1)
            self.assertEqual(issued.call_args.args[:2], (env.root, "attempt-1"))
            self.assertEqual(issued.call_args.kwargs.get("expected_lease_epoch"), 7)
            self.assertEqual(issued.call_args.kwargs.get("expected_worktree"), env.worktree)
            self.assertFalse(issued.call_args.kwargs.get("terminate", False))
        self.assertIsNone(read_rotation_intent(env.root, "rot-cli-h1"))
        with mock.patch.object(session_cli, "issue_bound_stop_proof",
                               return_value=dict(env.stop_proof)) as issued:
            result = session_cli._rotate_spec(args)
        self.assertEqual(result["stage"], "completed")
        self.assertEqual(issued.call_count, 1)
        intent = read_rotation_intent(env.root, "rot-cli-h1")
        self.assertEqual(intent["stage"], "completed")
        self.assertEqual(len(list_task_turns(env.root)), 1)


class RotationVisibilityAndRecoveryTests(_HandoffBase):
    def _crash_with_turn(self, env, permission, fail_stage, error=None):
        real_advance = rotation.advance_rotation_intent_stage

        def crash(project_root, rotation_id, next_stage, **kwargs):
            if next_stage == fail_stage:
                if error is not None:
                    raise error
                raise RuntimeError("crash at " + fail_stage)
            return real_advance(project_root, rotation_id, next_stage, **kwargs)

        with mock.patch.object(
                rotation, "advance_rotation_intent_stage", side_effect=crash):
            if isinstance(error, ProjectSemanticStoreError):
                # 底层 Store 错误由 _advance_stage 收敛为公共错误类型与稳定码。
                with self.assertRaises(SessionRotationError) as caught:
                    env.plan(new_permission_set=permission)
                self.assertEqual(caught.exception.code, error.code)
            else:
                expected = type(error) if error is not None else RuntimeError
                with self.assertRaises(expected):
                    env.plan(new_permission_set=permission)

    def test_preparatory_stages_isolate_queue_and_require_reapproval(self):
        for fail_stage, expected_stage in (
                ("turn_enqueued", "ledger_marked"), ("completed", "turn_enqueued")):
            for permission in ("readonly", "workspace_write"):
                with self.subTest(fail_stage=fail_stage, permission=permission):
                    name = f"prep-{fail_stage}-{permission}"
                    env = _RotationEnv(self.base, name)
                    _write_rotation_test_config(
                        env.root, readonly=permission == "readonly")
                    self._crash_with_turn(env, permission, fail_stage)
                    self.assertEqual(
                        read_rotation_intent(env.root, ROTATION_ID)["stage"],
                        expected_stage)
                    turn_id = _new_turn_id()
                    turn = get_task_turn(env.root, turn_id)
                    self.assertIsNotNone(turn)
                    expected_status = ("queued" if permission == "readonly"
                                       else "awaiting_approval")
                    self.assertEqual(turn["status"], expected_status)
                    recorder = _PromptRecorder()
                    bridge = self._bridge(env.root, recorder)
                    self.assertIsNone(bridge._next_turn())
                    self.assertFalse(bridge.run_next_turn_once())
                    self.assertEqual(recorder.calls, [])
                    if permission == "workspace_write":
                        with self.assertRaises(ApprovalError) as caught:
                            _approve_rotation(env, turn_id)
                        self.assertEqual(caught.exception.code, "rotation_not_ready")
                        with self.assertRaises(ApprovalError) as missing:
                            _approve_rotation(env, turn_id, project_root=None)
                        self.assertEqual(
                            missing.exception.code, "rotation_verification_unavailable")
                        saved = get_task_turn(env.root, turn_id)
                        self.assertEqual(saved["status"], "awaiting_approval")
                        self.assertIsNone(saved.get("approved_by"))
                        self.assertIsNone(saved.get("approval_action"))
                        self.assertIsNone(saved.get("session_grant_id"))
                        self.assertIsNone(saved.get("finished_at"))
                        self.assertIsNone(saved.get("error_code"))
                    results = reconcile_pending_rotations(
                        env.root, env.ledger, current_head=WS_HEAD)
                    self.assertEqual([row["stage"] for row in results], ["completed"])
                    self.assertEqual(len(list_task_turns(env.root)), 1)
                    self.assertEqual(get_task_turn(env.root, turn_id)["status"],
                                     expected_status)
                    if permission == "readonly":
                        self.assertTrue(bridge.run_next_turn_once())
                        self.assertEqual(len(recorder.calls), 1)
                        self.assertEqual(get_task_turn(env.root, turn_id)["status"],
                                         "completed")
                    else:
                        self.assertIsNone(bridge._next_turn())
                        self.assertFalse(bridge.run_next_turn_once())
                        self.assertEqual(recorder.calls, [])
                        approved = _approve_rotation(env, turn_id)
                        self.assertEqual(approved["status"], "queued")
                        self.assertTrue(bridge.run_next_turn_once())
                        self.assertEqual(len(recorder.calls), 1)
                        self.assertEqual(get_task_turn(env.root, turn_id)["status"],
                                         "completed")
                    self.assertFalse(bridge.run_next_turn_once())
                    self.assertEqual(len(recorder.calls), 1)

    def test_normal_candidate_continues_while_rotation_preparatory(self):
        env = _RotationEnv(self.base, "prep-normal")
        _write_rotation_test_config(env.root, readonly=False)
        self._crash_with_turn(env, "workspace_write", "turn_enqueued")
        rotation_turn_id = _new_turn_id()
        normal = create_task_turn(env.root, prompt="normal-candidate")
        recorder = _PromptRecorder()
        bridge = self._bridge(env.root, recorder)
        selected = bridge._next_turn()
        self.assertEqual(selected["turn_id"], normal["turn_id"])
        self.assertTrue(bridge.run_next_turn_once())
        self.assertEqual(len(recorder.calls), 1)
        self.assertIn("normal-candidate", recorder.calls[0]["prompt"])
        self.assertEqual(get_task_turn(env.root, normal["turn_id"])["status"],
                         "completed")
        self.assertEqual(get_task_turn(env.root, rotation_turn_id)["status"],
                         "awaiting_approval")
        self.assertEqual(len(list_task_turns(env.root)), 2)

    def test_completed_write_failure_restart_timeout_and_single_execution(self):
        env = _RotationEnv(self.base, "completed-fail")
        _write_rotation_test_config(env.root, readonly=False)
        self._crash_with_turn(
            env, "workspace_write", "completed",
            error=ProjectSemanticStoreError("sqlite_write_locked"))
        self.assertEqual(read_rotation_intent(env.root, ROTATION_ID)["stage"],
                         "turn_enqueued")
        pending = list_pending_rotation_intents(env.root)
        self.assertEqual([row["rotation_id"] for row in pending], [ROTATION_ID])
        turn_id = _new_turn_id()
        turn = get_task_turn(env.root, turn_id)
        self.assertEqual(turn["status"], "awaiting_approval")
        recorder = _PromptRecorder()
        restarted = self._bridge(env.root, recorder)
        self.assertIsNone(restarted._next_turn())
        self.assertFalse(restarted.run_next_turn_once())
        self.assertEqual(recorder.calls, [])
        turns_dir = resolve_turn_store_dir(env.root, None)
        expired = expire_stale_approvals(
            turns_dir, active_turns=[turn], update_turn=lambda tid, patch: update_task_turn(
                env.root, tid, patch), now_ts=time.time() + 100000,
            read_turn=lambda tid, strict_corrupt=False: get_task_turn(
                env.root, tid, strict_corrupt=strict_corrupt))
        self.assertEqual(expired, [])
        saved = get_task_turn(env.root, turn_id)
        self.assertEqual(saved["status"], "awaiting_approval")
        self.assertIsNone(saved.get("error_code"))
        with self.assertRaises(ApprovalError) as not_ready:
            _approve_rotation(env, turn_id, now_ts=time.time() + 100000)
        self.assertEqual(not_ready.exception.code, "rotation_not_ready")
        self.assertEqual(get_task_turn(env.root, turn_id)["status"],
                         "awaiting_approval")
        self.assertEqual(list_pending_rotation_intents(env.root)[0]["stage"],
                         "turn_enqueued")
        results = reconcile_pending_rotations(
            env.root, env.ledger, current_head=WS_HEAD)
        self.assertEqual([row["stage"] for row in results], ["completed"])
        self.assertEqual(list_pending_rotation_intents(env.root), [])
        self.assertEqual(len(list_task_turns(env.root)), 1)
        self.assertEqual(get_task_turn(env.root, turn_id)["status"],
                         "awaiting_approval")
        reconcile_pending_rotations(env.root, env.ledger, current_head=WS_HEAD)
        self.assertEqual(len(list_task_turns(env.root)), 1)
        _approve_rotation(env, turn_id)
        self.assertTrue(restarted.run_next_turn_once())
        self.assertEqual(len(recorder.calls), 1)
        self.assertEqual(get_task_turn(env.root, turn_id)["status"], "completed")
        self.assertFalse(restarted.run_next_turn_once())
        self.assertEqual(len(recorder.calls), 1)

    def test_completed_rotation_approval_expires_to_explainable_terminal(self):
        env = _RotationEnv(self.base, "expiry-completed")
        _write_rotation_test_config(env.root, readonly=False)
        self.assertEqual(env.plan(new_permission_set="workspace_write")["stage"],
                         "completed")
        turn_id = _new_turn_id()
        turn = get_task_turn(env.root, turn_id)
        self.assertEqual(turn["status"], "awaiting_approval")
        self.assertIsNone(turn.get("pause_reason"))
        turns_dir = resolve_turn_store_dir(env.root, None)
        expired = expire_stale_approvals(
            turns_dir, active_turns=[turn],
            update_turn=lambda tid, patch: update_task_turn(env.root, tid, patch),
            now_ts=float(turn["approval_expires_at"]) + 10,
            read_turn=lambda tid, strict_corrupt=False: get_task_turn(
                env.root, tid, strict_corrupt=strict_corrupt))
        self.assertEqual(len(expired), 1)
        saved = get_task_turn(env.root, turn_id)
        self.assertEqual(saved["status"], "cancelled")
        self.assertTrue(saved["cancel_requested"])
        self.assertEqual(saved["error_code"], "approval_expired")
        self.assertIsNone(saved.get("approved_by"))
        self.assertIsNone(saved.get("approval_action"))
        self.assertIsNone(saved.get("session_grant_id"))
        for action in ("allow_once", "deny"):
            with self.assertRaises(ApprovalError) as stale:
                _approve_rotation(env, turn_id, action=action)
            self.assertEqual(stale.exception.code, "approval_already_settled")
        recorder = _PromptRecorder()
        bridge = self._bridge(env.root, recorder)
        self.assertFalse(bridge.run_next_turn_once())
        self.assertEqual(recorder.calls, [])

    def test_preparatory_rotation_survives_timeout_until_reconcile_promotes(self):
        env = _RotationEnv(self.base, "expiry-prep")
        _write_rotation_test_config(env.root, readonly=False)
        self._crash_with_turn(env, "workspace_write", "completed")
        turn_id = _new_turn_id()
        turn = get_task_turn(env.root, turn_id)
        self.assertEqual(turn["status"], "awaiting_approval")
        self.assertEqual(turn.get("pause_reason"), "rotation_preparatory")
        turns_dir = resolve_turn_store_dir(env.root, None)
        expired = expire_stale_approvals(
            turns_dir, active_turns=[turn],
            update_turn=lambda tid, patch: update_task_turn(env.root, tid, patch),
            now_ts=float(turn["approval_expires_at"]) + 10,
            read_turn=lambda tid, strict_corrupt=False: get_task_turn(
                env.root, tid, strict_corrupt=strict_corrupt))
        self.assertEqual(expired, [])
        self.assertEqual(get_task_turn(env.root, turn_id)["status"], "awaiting_approval")
        results = reconcile_pending_rotations(env.root, env.ledger, current_head=WS_HEAD)
        self.assertEqual([row["stage"] for row in results], ["completed"])
        promoted = get_task_turn(env.root, turn_id)
        self.assertIsNone(promoted.get("pause_reason"))
        self.assertEqual(promoted["status"], "awaiting_approval")
        expired = expire_stale_approvals(
            turns_dir, active_turns=[promoted],
            update_turn=lambda tid, patch: update_task_turn(env.root, tid, patch),
            now_ts=float(promoted["approval_expires_at"]) + 10,
            read_turn=lambda tid, strict_corrupt=False: get_task_turn(
                env.root, tid, strict_corrupt=strict_corrupt))
        self.assertEqual(len(expired), 1)
        self.assertEqual(get_task_turn(env.root, turn_id)["error_code"], "approval_expired")

    def test_completed_replay_clears_only_residual_preparatory_marker(self):
        env = _RotationEnv(self.base, "completed-replay")
        _write_rotation_test_config(env.root, readonly=False)
        self.assertEqual(env.plan(new_permission_set="workspace_write")["stage"],
                         "completed")
        turn_id = _new_turn_id()
        update_task_turn(env.root, turn_id, {"pause_reason": "rotation_preparatory"})
        before = get_task_turn(env.root, turn_id)
        preserved_keys = (
            "status", "approval_expires_at", "approval_digest", "command_digest",
            "frozen_prompt_sha256", "revision", "prompt", "approved_by",
            "approval_action", "session_grant_id",
        )
        replayed = reconcile_rotation_intent(env.root, env.ledger, ROTATION_ID)
        self.assertEqual(replayed["stage"], "completed")
        cleared = get_task_turn(env.root, turn_id)
        self.assertIsNone(cleared.get("pause_reason"))
        for key in preserved_keys:
            self.assertEqual(cleared.get(key), before.get(key), key)
        recorder = _PromptRecorder()
        bridge = self._bridge(env.root, recorder)
        self.assertIsNone(bridge._next_turn())
        self.assertFalse(bridge.run_next_turn_once())
        self.assertEqual(recorder.calls, [])
        update_task_turn(env.root, turn_id, {
            "pause_reason": "manual_hold", "paused_deferred": True})
        held_before = get_task_turn(env.root, turn_id)
        replayed_again = reconcile_rotation_intent(env.root, env.ledger, ROTATION_ID)
        self.assertEqual(replayed_again["stage"], "completed")
        held = get_task_turn(env.root, turn_id)
        self.assertEqual(held.get("pause_reason"), "manual_hold")
        self.assertTrue(held.get("paused_deferred"))
        for key in preserved_keys:
            self.assertEqual(held.get(key), held_before.get(key), key)
        self.assertIsNone(bridge._next_turn())
        self.assertFalse(bridge.run_next_turn_once())
        self.assertEqual(recorder.calls, [])

    def test_aborted_conflict_no_self_heal_and_zero_duplicate_execution(self):
        env = _RotationEnv(self.base, "abort-terminal")
        aborted = env.plan(expected_head="e" * 40)
        self.assertEqual(aborted["stage"], "aborted_conflict")
        self.assertEqual(
            aborted.get("metadata", {}).get("conflict_reason"), "head_mismatch")
        self.assertEqual(list_task_turns(env.root), [])
        self.assertEqual(list_pending_rotation_intents(env.root), [])
        replay = reconcile_rotation_intent(env.root, env.ledger, ROTATION_ID)
        self.assertEqual(replay["stage"], "aborted_conflict")
        self.assertEqual(reconcile_pending_rotations(env.root, env.ledger), [])
        again = env.plan(expected_head="e" * 40)
        self.assertEqual(again["stage"], "aborted_conflict")
        self.assertEqual(list_task_turns(env.root), [])
        old = load_session_ledger(env.ledger)["sessions"]["sess-old"]
        self.assertEqual(old["status"], "active")
        ok = _RotationEnv(self.base, "no-duplicate")
        _write_rotation_test_config(ok.root, readonly=False)
        self.assertEqual(ok.plan(new_permission_set="workspace_write")["stage"],
                         "completed")
        turn_id = _new_turn_id()
        _approve_rotation(ok, turn_id)
        recorder = _PromptRecorder()
        bridge = self._bridge(ok.root, recorder)
        self.assertEqual(reconcile_rotation_intent(
            ok.root, ok.ledger, ROTATION_ID)["stage"], "completed")
        self.assertEqual(reconcile_pending_rotations(ok.root, ok.ledger), [])
        self.assertEqual(len(list_task_turns(ok.root)), 1)
        self.assertTrue(bridge.run_next_turn_once())
        self.assertEqual(len(recorder.calls), 1)
        self.assertFalse(bridge.run_next_turn_once())
        self.assertEqual(len(recorder.calls), 1)
        self.assertEqual(len(list_task_turns(ok.root)), 1)

    def test_aborted_conflict_cleanup_and_other_identity_untouched(self):
        other = _RotationEnv(self.base, "abort-other")
        _write_rotation_test_config(other.root, readonly=False)
        self._crash_with_turn(other, "workspace_write", "turn_enqueued")
        other_turn_id = _new_turn_id()
        _tamper_turn_file(
            other.root, other_turn_id,
            lambda item: item.update({"rotation_id": "rot-other"}))
        reconcile_rotation_intent(other.root, other.ledger, ROTATION_ID,
                                  current_head="e" * 40)
        foreign = get_task_turn(other.root, other_turn_id)
        self.assertEqual(foreign["status"], "awaiting_approval")
        self.assertEqual(foreign["rotation_id"], "rot-other")
        self.assertEqual(
            read_rotation_intent(other.root, ROTATION_ID)["stage"], "aborted_conflict")
        failed = _RotationEnv(self.base, "abort-cleanup-fail")
        _write_rotation_test_config(failed.root, readonly=False)
        self._crash_with_turn(failed, "workspace_write", "turn_enqueued")
        turn_id = _new_turn_id()
        self.assertEqual(get_task_turn(failed.root, turn_id)["status"],
                         "awaiting_approval")
        with mock.patch.object(rotation, "cancel_task_turn",
                               side_effect=OSError("cancel lock")):
            with self.assertRaises(OSError):
                reconcile_rotation_intent(
                    failed.root, failed.ledger, ROTATION_ID, current_head="e" * 40)
        self.assertEqual(read_rotation_intent(
            failed.root, ROTATION_ID)["stage"], "ledger_marked")
        self.assertEqual([row["rotation_id"] for row in
                          list_pending_rotation_intents(failed.root)], [ROTATION_ID])
        recorder = _PromptRecorder()
        bridge = self._bridge(failed.root, recorder)
        self.assertIsNone(bridge._next_turn())
        self.assertFalse(bridge.run_next_turn_once())
        self.assertEqual(recorder.calls, [])
        results = reconcile_pending_rotations(
            failed.root, failed.ledger, current_head="e" * 40)
        self.assertEqual([row["stage"] for row in results], ["aborted_conflict"])
        self.assertEqual(get_task_turn(failed.root, turn_id)["status"], "cancelled")
        self.assertEqual(list_pending_rotation_intents(failed.root), [])
        self.assertEqual(reconcile_pending_rotations(
            failed.root, failed.ledger, current_head="e" * 40), [])
        self.assertEqual(list_task_turns(failed.root)[0]["status"], "cancelled")

    def test_approval_missing_context_deny_replay_and_cancel_remain_usable(self):
        env = _RotationEnv(self.base, "approval-context")
        _write_rotation_test_config(env.root, readonly=False)
        self.assertEqual(env.plan(new_permission_set="workspace_write")["stage"],
                         "completed")
        turn_id = _new_turn_id()
        with self.assertRaises(ApprovalError) as missing:
            _approve_rotation(env, turn_id, project_root=None)
        self.assertEqual((missing.exception.code, missing.exception.status_code),
                         ("rotation_verification_unavailable", 409))
        self.assertEqual(get_task_turn(env.root, turn_id)["status"],
                         "awaiting_approval")
        self.assertIsNone(get_task_turn(env.root, turn_id).get("approved_by"))
        allowed = _approve_rotation(env, turn_id)
        self.assertEqual(allowed["status"], "queued")
        replay = _approve_rotation(env, turn_id, project_root=None)
        self.assertEqual((replay["status"], replay["approval_action"]),
                         ("queued", "allow_once"))
        with self.assertRaises(ApprovalError) as conflict:
            _approve_rotation(env, turn_id, action="deny", project_root=None)
        self.assertEqual(conflict.exception.code, "approval_already_settled")
        denied_env = _RotationEnv(self.base, "approval-deny-no-root")
        _write_rotation_test_config(denied_env.root, readonly=False)
        self.assertEqual(denied_env.plan(
            new_permission_set="workspace_write")["stage"], "completed")
        denied_id = _new_turn_id()
        denied = _approve_rotation(denied_env, denied_id, action="deny",
                                   project_root=None)
        self.assertEqual((denied["status"], denied["error_code"]),
                         ("cancelled", "approval_denied"))
        cancel_env = _RotationEnv(self.base, "approval-cancel-no-root")
        _write_rotation_test_config(cancel_env.root, readonly=False)
        self.assertEqual(cancel_env.plan(
            new_permission_set="workspace_write")["stage"], "completed")
        cancelled = cancel_task_turn(cancel_env.root, _new_turn_id(), reason="owner_cancel")
        self.assertEqual(cancelled["status"], "cancelled")
        recorder = _PromptRecorder()
        self.assertIsNone(self._bridge(cancel_env.root, recorder)._next_turn())
        self.assertEqual(recorder.calls, [])

    def test_legacy_synthetic_compat_is_explicit_test_only_and_production_rejects(self):
        env = _RotationEnv(self.base, "legacy-control")
        _write_work_executor(env.root)
        intent = {
            "rotation_id": "rot-legacy-direct", "project_id": "project-1",
            "old_session_id": "sess-old", "new_session_id": "rot-legacy-new",
            "new_turn_id": "turn-legacy-direct", "new_permission_set": "readonly",
            "expected_head": WS_HEAD,
            "handoff_envelope": {"next_recommended_action": "work"},
        }
        rejected = enqueue_rotation_turn(env.root, intent)
        self.assertEqual(rejected["action"], "rejected")
        self.assertEqual(rejected["reason"], "rotation_evidence_unavailable")
        self.assertIsNone(get_task_turn(env.root, "turn-legacy-direct"))
        incomplete_env = _RotationEnv(self.base, "legacy-incomplete")
        anchor = read_execution_anchor(incomplete_env.root, "ea-1")
        record = commit_rotation_intent(incomplete_env.root, {
            "rotation_id": "rot-incomplete", "project_id": "project-1",
            "old_session_id": "sess-old", "new_session_id": "rot-incomplete-new",
            "new_turn_id": "turn-incomplete", "anchor_id": anchor["anchor_id"],
            "execution_anchor_digest": anchor["execution_anchor_digest"],
            "checkpoint_id": "cp-1", "expected_head": WS_HEAD,
            "worktree_path": str(incomplete_env.root), "lease_epoch": 7,
            "new_permission_set": "readonly",
            "handoff_envelope": {"next_recommended_action": "work"},
        })
        advance_rotation_intent_stage(
            incomplete_env.root, "rot-incomplete", "ledger_marked", metadata={})
        incomplete = enqueue_rotation_turn(incomplete_env.root, record)
        self.assertEqual(incomplete["action"], "rejected")
        self.assertEqual(incomplete["reason"], "rotation_envelope_invalid")
        self.assertIsNone(get_task_turn(incomplete_env.root, "turn-incomplete"))
        with _legacy_rotation_resolver():
            allowed = enqueue_rotation_turn(env.root, intent)
        self.assertEqual(allowed["action"], "enqueued")
        self.assertIsNotNone(get_task_turn(env.root, "turn-legacy-direct"))

    def test_temporary_rotation_read_failure_keeps_preparatory_ask_queued(self):
        env = _RotationEnv(self.base, "vis-read-fail")
        _write_rotation_test_config(env.root, readonly=True)
        self._crash_with_turn(env, "readonly", "turn_enqueued")
        turn_id = _new_turn_id()
        self.assertEqual(get_task_turn(env.root, turn_id)["status"], "queued")
        self.assertEqual(
            read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")

        def unreadable(_project_root, _rotation_id):
            raise ProjectSemanticStoreError("sqlite_busy")

        recorder = _PromptRecorder()
        bridge = self._bridge(env.root, recorder)
        with mock.patch.object(approval, "read_rotation_intent", side_effect=unreadable):
            self.assertIsNone(bridge._next_turn())
            self.assertFalse(bridge.run_next_turn_once())
            self.assertEqual(get_task_turn(env.root, turn_id)["status"], "queued")
            self.assertEqual(recorder.calls, [])

        normal = create_task_turn(env.root, prompt="normal-while-unreadable")
        with mock.patch.object(approval, "read_rotation_intent", side_effect=unreadable):
            self.assertEqual(bridge._next_turn()["turn_id"], normal["turn_id"])
            self.assertTrue(bridge.run_next_turn_once())
        self.assertEqual(len(recorder.calls), 1)
        self.assertIn("normal-while-unreadable", recorder.calls[0]["prompt"])
        self.assertEqual(get_task_turn(env.root, turn_id)["status"], "queued")

        results = reconcile_pending_rotations(env.root, env.ledger, current_head=WS_HEAD)
        self.assertEqual([row["stage"] for row in results], ["completed"])
        self.assertTrue(bridge.run_next_turn_once())
        self.assertEqual(len(recorder.calls), 2)
        self.assertEqual(get_task_turn(env.root, turn_id)["status"], "completed")

    def test_temporary_anchor_read_keeps_completed_turn_queued(self):
        env = _RotationEnv(self.base, "vis-anchor-unreadable")
        _write_rotation_test_config(env.root, readonly=True)
        self.assertEqual(env.plan()["stage"], "completed")
        turn_id = _new_turn_id()
        recorder = _PromptRecorder()
        bridge = self._bridge(env.root, recorder)

        def unreadable(_project_root, _anchor_id):
            raise OSError("disk busy")

        # 暂时锚点读失败归为可重试：保持 queued，不落 failed，不执行。
        with mock.patch.object(approval, "read_execution_anchor", side_effect=unreadable):
            self.assertIsNone(bridge._next_turn())
            self.assertFalse(bridge.run_next_turn_once())
        saved = get_task_turn(env.root, turn_id)
        self.assertEqual(saved["status"], "queued")
        self.assertIsNone(saved.get("error_code"))
        self.assertEqual(recorder.calls, [])

        # 其他普通回合仍可调度，不受该轮换暂时不可读阻塞。
        normal = create_task_turn(env.root, prompt="normal-while-anchor-unreadable")
        with mock.patch.object(approval, "read_execution_anchor", side_effect=unreadable):
            self.assertEqual(bridge._next_turn()["turn_id"], normal["turn_id"])
            self.assertTrue(bridge.run_next_turn_once())
        self.assertEqual(len(recorder.calls), 1)
        self.assertIn("normal-while-anchor-unreadable", recorder.calls[0]["prompt"])
        self.assertEqual(get_task_turn(env.root, turn_id)["status"], "queued")

        # 恢复后同一回合恰好消费一次，不重复执行。
        self.assertTrue(bridge.run_next_turn_once())
        self.assertEqual(len(recorder.calls), 2)
        self.assertEqual(get_task_turn(env.root, turn_id)["status"], "completed")
        self.assertFalse(bridge.run_next_turn_once())
        self.assertEqual(len(recorder.calls), 2)

    def test_completed_ask_render_exception_fails_terminal_with_zero_calls(self):
        env = _RotationEnv(self.base, "vis-render-fail")
        _write_rotation_test_config(env.root, readonly=True)
        self.assertEqual(env.plan()["stage"], "completed")
        turn_id = _new_turn_id()
        recorder = _PromptRecorder()
        bridge = self._bridge(env.root, recorder)
        with mock.patch.object(
                mobile_task_bridge, "build_turn_prompt",
                side_effect=RuntimeError("render boom")):
            self.assertTrue(bridge.run_next_turn_once())
        self.assertEqual(recorder.calls, [])
        saved = get_task_turn(env.root, turn_id)
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(saved["error_code"], "prompt_render_failed")
        self.assertFalse(bridge.run_next_turn_once())
        self.assertEqual(recorder.calls, [])

    def test_running_render_failure_releases_capacity_for_ask_and_work(self):
        for permission in ("readonly", "workspace_write"):
            with self.subTest(permission=permission):
                env = _RotationEnv(self.base, "running-failure-" + permission)
                _write_rotation_test_config(env.root, readonly=permission == "readonly")
                self.assertEqual(env.plan(new_permission_set=permission)["stage"], "completed")
                turn_id = _new_turn_id()
                if permission != "readonly":
                    _approve_rotation(env, turn_id)
                recorder = _PromptRecorder()
                bridge = self._bridge(env.root, recorder)
                released = []
                bridge._release_fn = released.append
                with mock.patch.object(bridge, "_render_prompt", side_effect=OSError("unreadable")):
                    self.assertTrue(bridge.run_next_turn_once())
                self.assertEqual(recorder.calls, [])
                self.assertEqual(get_task_turn(env.root, turn_id)["status"], "failed")
                self.assertEqual(released, ["pool-a"])

    def test_cancelled_rotation_turn_blocks_completed_reconcile(self):
        env = _RotationEnv(self.base, "cancel-turn")
        _write_rotation_test_config(env.root, readonly=False)
        self._crash_with_turn(env, "workspace_write", "completed")
        turn_id = _new_turn_id()
        self.assertEqual(get_task_turn(env.root, turn_id)["status"],
                         "awaiting_approval")
        cancelled = cancel_task_turn(env.root, turn_id, reason="owner_cancel")
        self.assertEqual(cancelled["status"], "cancelled")
        recorder = _PromptRecorder()
        bridge = self._bridge(env.root, recorder)
        results = reconcile_pending_rotations(env.root, env.ledger, current_head=WS_HEAD)
        self.assertEqual([row["stage"] for row in results], ["aborted_conflict"])
        saved = get_task_turn(env.root, turn_id)
        self.assertEqual(saved["status"], "cancelled")
        self.assertEqual(saved["error_code"], "owner_cancel")
        self.assertEqual(
            load_session_ledger(env.ledger)["sessions"]["sess-old"]["status"],
            "resumable")
        self.assertIsNone(bridge._next_turn())
        self.assertFalse(bridge.run_next_turn_once())
        self.assertEqual(recorder.calls, [])
        self.assertEqual(reconcile_pending_rotations(env.root, env.ledger), [])
        self.assertEqual(len(list_task_turns(env.root)), 1)

    def test_completion_rejects_mismatched_turn_identity_and_status(self):
        for field, value in (("status", "completed"), ("idempotency_key", "wrong"),
                             ("revision", "wrong")):
            with self.subTest(field=field):
                env = _RotationEnv(self.base, "completion-conflict-" + field)
                _write_rotation_test_config(env.root, readonly=True)
                self._crash_with_turn(env, "readonly", "completed")
                turn = {**get_task_turn(env.root, _new_turn_id()), field: value}
                with mock.patch.object(rotation, "_read_rotation_turn_for_completion", return_value=turn):
                    result = reconcile_rotation_intent(env.root, env.ledger, ROTATION_ID)
                self.assertEqual(result["stage"], "aborted_conflict")
                self.assertEqual(load_session_ledger(env.ledger)["sessions"]["sess-old"]["status"],
                                 "resumable")

    def test_turn_read_error_and_invoked_missing_stay_retryable(self):
        env = _RotationEnv(self.base, "cancel-unreadable")
        _write_rotation_test_config(env.root, readonly=False)
        self._crash_with_turn(env, "workspace_write", "completed")
        turn_id = _new_turn_id()
        with mock.patch.object(rotation, "get_task_turn",
                               side_effect=OSError("disk busy")):
            with self.assertRaises(SessionRotationError) as caught:
                reconcile_pending_rotations(env.root, env.ledger, current_head=WS_HEAD)
        self.assertEqual(caught.exception.code, "rotation_turn_unverifiable")
        self.assertEqual(read_rotation_intent(env.root, ROTATION_ID)["stage"],
                         "turn_enqueued")

        turns_dir = resolve_turn_store_dir(env.root, None)
        (turns_dir / (turn_id + ".json")).unlink()
        calls = []

        def enqueue(_intent):
            calls.append(1)
            return {"action": "enqueued"}

        with self.assertRaises(SessionRotationError) as missing:
            reconcile_pending_rotations(
                env.root, env.ledger, current_head=WS_HEAD, turn_enqueue_fn=enqueue)
        self.assertEqual(missing.exception.code, "rotation_turn_missing")
        self.assertEqual(calls, [])
        self.assertEqual(read_rotation_intent(env.root, ROTATION_ID)["stage"],
                         "turn_enqueued")

    def test_temporary_intent_read_at_turn_enqueued_stays_retryable(self):
        env = _RotationEnv(self.base, "cancel-intent-unreadable")
        _write_rotation_test_config(env.root, readonly=False)
        self._crash_with_turn(env, "workspace_write", "completed")
        turn_id = _new_turn_id()
        self.assertEqual(
            read_rotation_intent(env.root, ROTATION_ID)["stage"], "turn_enqueued")
        self.assertEqual(get_task_turn(env.root, turn_id)["status"],
                         "awaiting_approval")

        def unreadable(_project_root, _rotation_id):
            raise OSError("disk busy")

        # 对账读取意图暂时失败：保留阶段与真实回合以便重试，不误判为冲突取消。
        with mock.patch.object(approval, "read_rotation_intent", side_effect=unreadable):
            with self.assertRaises(SessionRotationError) as caught:
                reconcile_pending_rotations(env.root, env.ledger, current_head=WS_HEAD)
        self.assertEqual(caught.exception.code, "rotation_turn_unverifiable")
        self.assertEqual(
            read_rotation_intent(env.root, ROTATION_ID)["stage"], "turn_enqueued")
        self.assertEqual(get_task_turn(env.root, turn_id)["status"],
                         "awaiting_approval")
        self.assertEqual(len(list_task_turns(env.root)), 1)

        # 恢复后同回合恰完成一次，不重建、不重复入队。
        results = reconcile_pending_rotations(env.root, env.ledger, current_head=WS_HEAD)
        self.assertEqual([row["stage"] for row in results], ["completed"])
        self.assertEqual(len(list_task_turns(env.root)), 1)
        self.assertEqual(get_task_turn(env.root, turn_id)["status"],
                         "awaiting_approval")
        self.assertEqual(reconcile_pending_rotations(
            env.root, env.ledger, current_head=WS_HEAD), [])

    def test_completed_preparatory_sync_failure_reconciled_on_restart(self):
        env = _RotationEnv(self.base, "prep-sync-fail")
        _write_rotation_test_config(env.root, readonly=False)
        # 工作轮换停在 turn_enqueued：Store 意图未完成，回合带预备标记等重批。
        self._crash_with_turn(env, "workspace_write", "turn_enqueued")
        turn_id = _new_turn_id()
        self.assertEqual(
            read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
        preparatory = get_task_turn(env.root, turn_id)
        self.assertEqual(preparatory["status"], "awaiting_approval")
        self.assertEqual(preparatory["pause_reason"], "rotation_preparatory")

        real_get = rotation.get_task_turn

        def flaky_get(project_root, tid, **kwargs):
            # Store 已变 completed 后回读回合暂时 OSError：同步必须显式失败。
            if read_rotation_intent(project_root, ROTATION_ID)["stage"] == "completed":
                raise OSError("disk busy")
            return real_get(project_root, tid, **kwargs)

        with mock.patch.object(rotation, "get_task_turn", side_effect=flaky_get):
            with self.assertRaises(SessionRotationError) as caught:
                reconcile_pending_rotations(env.root, env.ledger, current_head=WS_HEAD)
        self.assertEqual(caught.exception.code, "rotation_preparatory_sync_failed")
        # 意图已 completed，预备标记未清，落在两存储之间。
        self.assertEqual(read_rotation_intent(env.root, ROTATION_ID)["stage"], "completed")
        self.assertEqual(get_task_turn(env.root, turn_id)["pause_reason"],
                         "rotation_preparatory")

        # 正常重启：completed 不在 pending 列表，原对账入口仍补齐清理。
        self.assertEqual(reconcile_pending_rotations(
            env.root, env.ledger, current_head=WS_HEAD), [])
        promoted = get_task_turn(env.root, turn_id)
        self.assertIsNone(promoted.get("pause_reason"))
        self.assertEqual(promoted["status"], "awaiting_approval")
        for key in ("approval_expires_at", "approval_digest", "status"):
            self.assertEqual(promoted.get(key), preparatory.get(key), key)

        # 幂等：再次对账不再改动任何字段。
        self.assertEqual(reconcile_pending_rotations(
            env.root, env.ledger, current_head=WS_HEAD), [])
        self.assertEqual(get_task_turn(env.root, turn_id), promoted)

        # 单次清理后超时审批可过期、不能执行、不能授权。
        turns_dir = resolve_turn_store_dir(env.root, None)
        expired = expire_stale_approvals(
            turns_dir, active_turns=[promoted],
            update_turn=lambda tid, patch: update_task_turn(env.root, tid, patch),
            now_ts=float(promoted["approval_expires_at"]) + 10,
            read_turn=lambda tid, strict_corrupt=False: get_task_turn(
                env.root, tid, strict_corrupt=strict_corrupt))
        self.assertEqual(len(expired), 1)
        saved = get_task_turn(env.root, turn_id)
        self.assertEqual(saved["status"], "cancelled")
        self.assertEqual(saved["error_code"], "approval_expired")
        self.assertIsNone(saved.get("approved_by"))
        self.assertIsNone(saved.get("approval_action"))
        self.assertIsNone(saved.get("session_grant_id"))
        for action in ("allow_once", "deny"):
            with self.assertRaises(ApprovalError) as stale:
                _approve_rotation(env, turn_id, action=action)
            self.assertEqual(stale.exception.code, "approval_already_settled")
        recorder = _PromptRecorder()
        bridge = self._bridge(env.root, recorder)
        self.assertFalse(bridge.run_next_turn_once())
        self.assertEqual(recorder.calls, [])

    def test_completed_preparatory_cleanup_only_touches_eligible_turns(self):
        env = _RotationEnv(self.base, "prep-cleanup-guards")
        _write_rotation_test_config(env.root, readonly=False)
        self.assertEqual(env.plan(new_permission_set="workspace_write")["stage"],
                         "completed")
        turn_id = _new_turn_id()
        update_task_turn(env.root, turn_id, {"pause_reason": "rotation_preparatory"})
        residual = get_task_turn(env.root, turn_id)
        normal = create_task_turn(env.root, prompt="normal-untouched")
        update_task_turn(env.root, normal["turn_id"], {"pause_reason": "manual_hold"})

        self.assertEqual(reconcile_pending_rotations(
            env.root, env.ledger, current_head=WS_HEAD), [])
        cleared = get_task_turn(env.root, turn_id)
        self.assertIsNone(cleared.get("pause_reason"))
        for key in ("status", "approval_expires_at", "approval_digest", "command_digest",
                    "frozen_prompt_sha256", "revision", "prompt", "approved_by",
                    "approval_action", "session_grant_id"):
            self.assertEqual(cleared.get(key), residual.get(key), key)
        self.assertIsNone(cleared.get("approved_by"))
        self.assertIsNone(cleared.get("session_grant_id"))
        self.assertEqual(get_task_turn(env.root, normal["turn_id"])["pause_reason"],
                         "manual_hold")

        # 未完成交接（intent 非 completed）不放开预备标记；mock 隔离 pending 推进。
        incomplete = _RotationEnv(self.base, "prep-incomplete")
        _write_rotation_test_config(incomplete.root, readonly=False)
        self._crash_with_turn(incomplete, "workspace_write", "turn_enqueued")
        inc_turn_id = _new_turn_id()
        self.assertEqual(get_task_turn(incomplete.root, inc_turn_id)["pause_reason"],
                         "rotation_preparatory")
        with mock.patch.object(rotation, "list_pending_rotation_intents", return_value=[]):
            self.assertEqual(reconcile_pending_rotations(
                incomplete.root, incomplete.ledger, current_head=WS_HEAD), [])
        self.assertEqual(get_task_turn(incomplete.root, inc_turn_id)["pause_reason"],
                         "rotation_preparatory")
        self.assertEqual(get_task_turn(incomplete.root, inc_turn_id)["status"],
                         "awaiting_approval")

        # 已完成的执行终态不重建：终态回合带预备标记也不被清理。
        _approve_rotation(env, turn_id)
        recorder = _PromptRecorder()
        bridge = self._bridge(env.root, recorder)
        self.assertTrue(bridge.run_next_turn_once())
        self.assertEqual(get_task_turn(env.root, turn_id)["status"], "completed")
        update_task_turn(env.root, turn_id, {"pause_reason": "rotation_preparatory"})
        self.assertEqual(reconcile_pending_rotations(
            env.root, env.ledger, current_head=WS_HEAD), [])
        terminal = get_task_turn(env.root, turn_id)
        self.assertEqual(terminal["status"], "completed")
        self.assertEqual(terminal["pause_reason"], "rotation_preparatory")
        self.assertEqual(len(recorder.calls), 1)

    def test_synthetic_callback_without_real_turn_cannot_fake_success(self):
        env = _RotationEnv(self.base, "synthetic-no-turn")
        _write_rotation_test_config(env.root, readonly=False)
        with self.assertRaises(RuntimeError):
            env.plan(new_permission_set="workspace_write",
                     turn_enqueue_fn=lambda _intent: (_ for _ in ()).throw(
                         RuntimeError("crash")))
        self.assertEqual(read_rotation_intent(env.root, ROTATION_ID)["stage"],
                         "ledger_marked")

        calls = []

        def enqueue(_intent):
            calls.append(1)
            return {"action": "enqueued"}

        with self.assertRaises(SessionRotationError) as caught:
            reconcile_pending_rotations(
                env.root, env.ledger, current_head=WS_HEAD, turn_enqueue_fn=enqueue)
        self.assertEqual(caught.exception.code, "rotation_turn_missing")
        self.assertEqual(calls, [1])
        self.assertEqual(read_rotation_intent(env.root, ROTATION_ID)["stage"],
                         "turn_enqueued")
        self.assertEqual(list_task_turns(env.root), [])

    def test_completed_turn_execution_terminal_not_rebuilt(self):
        env = _RotationEnv(self.base, "terminal-no-rebuild")
        _write_rotation_test_config(env.root, readonly=True)
        self.assertEqual(env.plan()["stage"], "completed")
        turn_id = _new_turn_id()
        recorder = _PromptRecorder()
        bridge = self._bridge(env.root, recorder)
        self.assertTrue(bridge.run_next_turn_once())
        self.assertEqual(get_task_turn(env.root, turn_id)["status"], "completed")
        self.assertEqual(reconcile_pending_rotations(
            env.root, env.ledger, current_head=WS_HEAD), [])
        self.assertEqual(len(list_task_turns(env.root)), 1)
        self.assertEqual(get_task_turn(env.root, turn_id)["status"], "completed")
        self.assertFalse(bridge.run_next_turn_once())
        self.assertEqual(len(recorder.calls), 1)


class PriorityQueueWiringTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="priority-wiring-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        fake_home = self.base / "_home"
        fake_home.mkdir(exist_ok=True)
        env = {"HOME": str(fake_home), "USERPROFILE": str(fake_home),
               "SYNODX_REGISTRY_PATH": str(fake_home / "registry.json")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _bridge_turns(self, root: Path, specs):
        created = {}
        for index, (key, priority_class) in enumerate(specs):
            turn = create_task_turn(root, prompt=key, now_ts=10 + index,
                                    extra_fields={"priority_class": priority_class})
            created[key] = turn["turn_id"]
        return created

    def test_mobile_task_bridge_priority_rank_and_disabled_fallback(self):
        root = self.base / "bridge"
        root.mkdir()
        ids = self._bridge_turns(root, [
            ("p3", "background_gc"), ("p1", "checkpoint_resume"),
            ("p0", "human_unblock"), ("p2", "execution_wave"),
        ])
        policy = {"enabled": True, "aging_sec": 0, "max_aging_boost": 0}
        bridge = MobileTaskBridge(root)
        with mock.patch.object(mobile_task_bridge, "load_effective_config",
                               return_value={"effective": {"scheduler_priority_queue": policy}}):
            picked = []
            for _ in range(4):
                turn = bridge._next_turn()
                picked.append(turn["turn_id"])
                update_task_turn(root, turn["turn_id"], {"status": "completed"})
        self.assertEqual(picked, [ids["p0"], ids["p1"], ids["p2"], ids["p3"]])
        disabled_root = self.base / "bridge-disabled"
        disabled_root.mkdir()
        first = create_task_turn(disabled_root, prompt="low", now_ts=10,
                                 extra_fields={"priority_class": "background_gc"})
        second = create_task_turn(disabled_root, prompt="high", now_ts=20,
                                  extra_fields={"priority_class": "human_unblock"})
        disabled = {"enabled": False}
        with mock.patch.object(mobile_task_bridge, "load_effective_config",
                               return_value={"effective": {"scheduler_priority_queue": disabled}}):
            turn = MobileTaskBridge(disabled_root)._next_turn()
        self.assertEqual(turn["turn_id"], first["turn_id"])
        self.assertNotEqual(turn["turn_id"], second["turn_id"])

    def test_hub_tick_priority_enabled_and_disabled_round_robin(self):
        enabled_entries = [
            _hub_project(self.base, "hp3", "background_gc"),
            _hub_project(self.base, "hp1", "checkpoint_resume"),
            _hub_project(self.base, "hp0", "human_unblock"),
            _hub_project(self.base, "hp2", "execution_wave"),
        ]
        policy = {"enabled": True, "aging_sec": 0, "max_aging_boost": 0}
        effective = {"scheduler_routing": {"max_concurrent_projects": 4},
                     "scheduler_priority_queue": policy}
        fake = _Recorder()
        hub = UnifiedSchedulerHub(Path(enabled_entries[2]["target_root"]),
                                  project_entries=enabled_entries, executor_fn=fake,
                                  poll_interval_sec=0.02)
        self.addCleanup(hub.stop, 0.5)
        with mock.patch.object(unified_scheduler_hub, "load_effective_config",
                               return_value={"effective": effective}):
            result = hub.tick_once()
        self.assertEqual(result["started"], ["hp0", "hp1", "hp2", "hp3"])
        self.assertTrue(_wait(lambda: not any(hub._busy.values())))
        disabled_entries = [
            _hub_project(self.base, "hr-a", "background_gc", max_projects=3),
            _hub_project(self.base, "hr-b", "human_unblock", max_projects=3),
            _hub_project(self.base, "hr-c", "execution_wave", max_projects=3),
        ]
        disabled_effective = {"scheduler_routing": {"max_concurrent_projects": 3},
                              "scheduler_priority_queue": {"enabled": False}}
        disabled_hub = UnifiedSchedulerHub(Path(disabled_entries[0]["target_root"]),
                                           project_entries=disabled_entries,
                                           executor_fn=_Recorder(), poll_interval_sec=0.02)
        self.addCleanup(disabled_hub.stop, 0.5)
        disabled_hub._rr = 1
        with mock.patch.object(unified_scheduler_hub, "load_effective_config",
                               return_value={"effective": disabled_effective}):
            result = disabled_hub.tick_once()
        self.assertEqual(result["started"], ["hr-b", "hr-c", "hr-a"])
        self.assertEqual(disabled_hub._rr, 2)
        self.assertTrue(_wait(lambda: not any(disabled_hub._busy.values())))

    def test_hub_reconciles_pending_rotation_before_dequeue(self):
        env = _RotationEnv(
            self.base, "hub-rot",
            ledger_path=self.base / "hub-rot" / ".synodx" / "session-ledger.json")
        entry = _wire_hub_rotation_project(env)
        with mock.patch.object(rotation, "reconcile_rotation_intent", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                env.plan()
        self.assertEqual(read_rotation_intent(env.root, ROTATION_ID)["stage"], "committed")
        hub = UnifiedSchedulerHub(env.root, project_entries=[entry], executor_fn=_Recorder(),
                                  poll_interval_sec=0.02, priority_queue_policy={"enabled": False})
        self.addCleanup(hub.stop, 0.5)
        hub.tick_once()
        self.assertEqual(read_rotation_intent(env.root, ROTATION_ID)["stage"], "completed")
        self.assertEqual(get_task_turn(env.root, _new_turn_id())["session_id"], _new_session_id())
        self.assertTrue(_wait(lambda: get_task_turn(env.root, _new_turn_id())["status"] == "completed"))
        self.assertTrue(_wait(lambda: not any(hub._busy.values())))

    def test_hub_reconcile_aborts_stale_rotation_on_head_or_epoch_conflict(self):
        cases = [
            ("head_drift", lambda _root: "e" * 40, {}, "head_drift"),
            ("lease_epoch_changed", lambda _root: WS_HEAD,
             {"hub-rot": {"epoch": 8}}, "lease_epoch_changed"),
        ]
        for label, revision_fn, leases, reason in cases:
            with self.subTest(label=label):
                env = _RotationEnv(
                    self.base, "hub-drift-" + label,
                    ledger_path=self.base / ("hub-drift-" + label) / ".synodx" / "session-ledger.json")
                entry = _wire_hub_rotation_project(env)
                with self.assertRaises(RuntimeError):
                    env.plan(turn_enqueue_fn=lambda _intent: (_ for _ in ()).throw(RuntimeError("crash")))
                self.assertEqual(read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
                hub = UnifiedSchedulerHub(
                    env.root, project_entries=[entry], executor_fn=_Recorder(),
                    poll_interval_sec=0.02, revision_fn=revision_fn,
                    priority_queue_policy={"enabled": False})
                self.addCleanup(hub.stop, 0.5)
                hub._leases.update(leases)
                hub.tick_once()
                intent = read_rotation_intent(env.root, ROTATION_ID)
                self.assertEqual(intent["stage"], "aborted_conflict")
                self.assertEqual(intent.get("metadata", {}).get("conflict_reason"), reason)
                self.assertIsNone(get_task_turn(env.root, _new_turn_id()))
                old = load_session_ledger(env.ledger)["sessions"]["sess-old"]
                self.assertEqual(old["status"], "resumable")
                self.assertNotIn("superseded_by", old)
                self.assertEqual(old["compensation_reason"], reason)

    def test_hub_aborts_stale_rotation_against_live_persisted_lease_takeover(self):
        env = _RotationEnv(
            self.base, "hub-live-epoch",
            ledger_path=self.base / "hub-live-epoch" / ".synodx" / "session-ledger.json")
        entry = _wire_hub_rotation_project(env)
        with self.assertRaises(RuntimeError):
            env.plan(turn_enqueue_fn=lambda _intent: (_ for _ in ()).throw(RuntimeError("crash")))
        self.assertEqual(read_rotation_intent(env.root, ROTATION_ID)["stage"], "ledger_marked")
        _turns, takeover = _persist_epoch_eight_takeover(env.root, "hub-rot")
        self.assertEqual((takeover["previous_epoch"], takeover["epoch"]), (7, 8))
        hub = UnifiedSchedulerHub(
            env.root, project_entries=[entry], executor_fn=_Recorder(),
            poll_interval_sec=0.02, priority_queue_policy={"enabled": False})
        self.addCleanup(hub.stop, 0.5)
        hub._leases.update({"hub-rot": {"epoch": 7}})
        hub.tick_once()
        intent = read_rotation_intent(env.root, ROTATION_ID)
        self.assertEqual(intent["stage"], "aborted_conflict")
        self.assertEqual(
            intent.get("metadata", {}).get("conflict_reason"), "lease_epoch_changed")
        self.assertEqual(list_task_turns(env.root), [])
        old = load_session_ledger(env.ledger)["sessions"]["sess-old"]
        self.assertEqual(old["status"], "resumable")
        self.assertNotIn("superseded_by", old)
        self.assertNotIn("superseded", old)
        self.assertEqual(old["compensation_reason"], "lease_epoch_changed")
        self.assertNotIn(_new_session_id(), load_session_ledger(env.ledger)["sessions"])


class LaunchRecordForwardingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="launch-record-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        env = mock.patch.dict(os.environ, {
            "SYNODX_WATCHDOG_TELEMETRY_PATH": str(self.root / "telemetry.json")})
        env.start()
        self.addCleanup(env.stop)

    def test_run_declarative_executor_forwards_attempt_launch_record(self):
        captured = []

        def fake_launch(*args, **kwargs):
            captured.append(kwargs.get("attempt_launch_record"))
            return {"ok": True, "reply_text": "ok", "cancelled": False}

        record = {"attempt_id": "att-1", "session_id": "sess-1", "lease_epoch": 4,
                  "worktree_path": str(self.root), "project_root": str(self.root)}
        executor = {"pool": "local", "argv_template": ["x"], "timeout_sec": 5}
        with mock.patch.object(mobile_task_executor, "launch_executor_process", side_effect=fake_launch):
            run_declarative_executor(executor, "prompt", self.root, attempt_launch_record=record)
            run_declarative_executor(executor, "prompt", self.root)
        self.assertEqual(captured, [record, None])

    def test_bridge_passes_attempt_launch_record_to_executor(self):
        root = self.root / "project"
        from tests._owner_auth_helper import write_active_test_config
        write_active_test_config(root, {
            "schema": "project-coop-config/1", "enforce_pool_gates": False,
            "default_pool_enabled": True,
        }, config_path=root / "coordination" / "project-config.json")
        rows = [{"pool": "pool-a", "model_id": "m-a", "modes": ["ask", "work"],
                 "declared_readonly": True, "argv_template": [sys.executable, "-c", "pass"],
                 "skip_which_check": True}]
        (root / ".synodx").mkdir()
        (root / ".synodx" / "turn-executors.json").write_text(json.dumps(rows), encoding="utf-8")
        records = []

        def fake_executor(spec, prompt, root_dir, attempt_launch_record=None, **_kwargs):
            records.append(attempt_launch_record)
            return {"ok": True, "cancelled": False, "reply_text": "done", "exit_code": 0,
                    "error_code": None, "stderr_excerpt": "", "duration_ms": 1,
                    "process_spawned": True, "qualified_stop_proven": True}

        turn = create_task_turn(root, prompt="launch", extra_fields={"session_id": "sess-turn"})
        bridge = MobileTaskBridge(root, executor_fn=fake_executor)
        self.assertTrue(bridge.run_next_turn_once())
        saved = get_task_turn(root, turn["turn_id"])
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["attempt_id"], saved["attempt_id"])
        self.assertEqual(record["session_id"], "sess-turn")
        self.assertEqual(record["worktree_path"], str(root))
        self.assertEqual(record["project_root"], str(root))
        self.assertIn("lease_epoch", record)


if __name__ == "__main__":
    unittest.main()
