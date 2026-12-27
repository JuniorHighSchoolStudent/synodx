"""Real-disk long-running rotation E2E: SQLite store, ledger, hub, bridge and git."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from synodx.orchestration.sessions import session_rotation_coordinator as rotation
from synodx.orchestration.sessions.cross_session_messenger import CrossSessionError, link_sessions, register_session_thread, send_session_message, submit_start_session_intent
from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.orchestration.mobile.mobile_task_bridge import MobileTaskBridge
from synodx.orchestration.mobile.mobile_task_bridge_attempts import finish_turn_attempt
from synodx.telemetry.watchdog.mobile_task_executor_process import register_attempt_launch
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn, get_task_turn, list_task_turns
from synodx.orchestration.projects.onboarded_project_registry import register_onboarded_project
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.telemetry.watchdog.process_tree_stop_proof import issue_bound_stop_proof
from synodx.policy.lifecycle.semantic_checkpoint_policy import evaluate_convergence, normalize_execution_anchor
from synodx.orchestration.sessions.semantic_checkpoint_producer import maybe_record_turn_checkpoint
from synodx.orchestration.sessions.session_rotation_coordinator import plan_and_commit_proactive_rotation, reconcile_pending_rotations
from synodx.policy.lifecycle.session_rotation_policy import evaluate_rotation_trigger
from synodx.storage.store.store import resolve_project_store
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.storage.ledgers.store_semantic_checkpoints import freeze_execution_anchor, list_semantic_checkpoints, read_execution_anchor, read_rotation_intent, record_semantic_checkpoint
from synodx.storage.ledgers.store_session_thread_ledger import load_session_ledger
from synodx.orchestration.scheduler.unified_scheduler_hub import UnifiedSchedulerHub

PLAN_SHA = "a" * 64
BASE_COMMIT = "b" * 40
GOAL_DIGEST = "goal-1"


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=30)
    return proc.pid


class LongRunningRotationE2EBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="rotation-e2e-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.dead_pid = _dead_pid()

    def _git(self, root: Path, *args: str) -> str:
        env = {**os.environ, "GIT_AUTHOR_NAME": "e2e", "GIT_AUTHOR_EMAIL": "e2e@e.invalid",
               "GIT_COMMITTER_NAME": "e2e", "GIT_COMMITTER_EMAIL": "e2e@e.invalid"}
        proc = subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True,
            text=True, check=True, env=env)
        return proc.stdout

    def _head(self, root: Path) -> str:
        return self._git(root, "rev-parse", "HEAD").strip()

    def _make_repo(self, name: str) -> Path:
        root = self.base / name
        root.mkdir()
        self._git(root, "init")
        self._git(root, "config", "core.autocrlf", "false")
        (root / "README.md").write_text("# " + name + "\n", encoding="utf-8")
        self._git(root, "add", "README.md")
        self._git(root, "commit", "-m", "base")
        return root

    def _write_project_config(self, root: Path) -> Path:
        config_dir = root / "coordination"
        config_dir.mkdir(parents=True, exist_ok=True)
        config_path = config_dir / "project-config.json"
        config_path.write_text(json.dumps({
            "schema": "project-coop-config/1", "project_id": root.name,
            "mode": "active", "enforce_pool_gates": False, "default_pool_enabled": True,
            "pool_usage_weights": {}, "session_rotation_policy": {"enabled": True},
            "scheduler_routing": {
                "default_route": "direct_turn", "default_preferred_pool": None,
                "allow_auto_failover": False, "max_concurrent_projects": 2,
            },
        }), encoding="utf-8")
        runtime = resolve_project_runtime_dir(root)
        runtime.mkdir(parents=True, exist_ok=True)
        (runtime / "turn-executors.json").write_text(json.dumps([{
            "pool": "pool-a", "model_id": "model-a", "modes": ["ask", "work"],
            "declared_readonly": True, "argv_template": [sys.executable, "-c", "pass"],
            "skip_which_check": True,
        }]), encoding="utf-8")
        return config_path

    def _write_plan_ledger(self, root: Path, criteria: list[str]) -> str:
        plan_anchor = {
            "schema": "semantic-anchor/1", "plan_id": "plan-1",
            "plan_sha256": PLAN_SHA, "base_commit": BASE_COMMIT,
            "goal_digest": GOAL_DIGEST, "acceptance_criteria": list(criteria),
            "non_goals": [],
        }
        digest = canonical_digest(plan_anchor)
        ledger = {
            "schema": "plan-cross-review-ledger/1",
            "plans": {"plan-1": {"plan_id": "plan-1", "anchor": plan_anchor,
                                 "state": "frozen"}},
            "receipts": {},
        }
        path = resolve_project_runtime_dir(root) / "plan-cross-review-ledger.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(ledger, ensure_ascii=False), encoding="utf-8")
        return digest

    def _anchor_payload(self, anchor_id: str, project_id: str,
                        plan_anchor_digest: str = "d" * 64,
                        plan_id: str = "plan-1") -> dict:
        return {
            "anchor_id": anchor_id, "project_id": project_id, "plan_id": plan_id,
            "plan_sha256": PLAN_SHA, "base_commit": BASE_COMMIT,
            "goal_digest": GOAL_DIGEST, "plan_anchor_digest": plan_anchor_digest,
            "plan_receipt_digest": "r" * 64, "write_set": ["synodx/x.py"],
            "execution_roster_intent": {
                "declared_by": "owner", "preferred_profiles": ["p1"],
                "cost_preference": None, "notes": None,
            },
            "superseded_by": None,
        }

    def _register_session(self, root: Path, ledger: Path, session_id: str,
                          anchor_id: str | None = None, *,
                          permission_set: str = "readonly") -> dict:
        return register_session_thread(
            ledger, session_id=session_id, project_id=root.name, pool="pool-a",
            context_fingerprint="a" * 64, skill_bindings_digest="b" * 64,
            model="model-a", permission_set=permission_set, revision="rev-1",
            anchor_id=anchor_id, now_ts=100)

    def _link_peer(self, root: Path, ledger: Path, session_id: str) -> str:
        peer = "peer-" + session_id
        self._register_session(root, ledger, peer)
        link_sessions(ledger, session_a=peer, session_b=session_id, now_ts=101)
        return peer

    def _make_env(self, name: str, *, criteria: list[str] | None = None,
                  session_id: str = "sess-s1", anchor_id: str = "ea-1",
                  permission_set: str = "readonly", link_peer: bool = False) -> dict:
        root = self._make_repo(name)
        config_path = self._write_project_config(root)
        digest = self._write_plan_ledger(root, criteria) if criteria else "d" * 64
        anchor = freeze_execution_anchor(
            root, self._anchor_payload(anchor_id, root.name, digest))
        runtime = resolve_project_runtime_dir(root)
        runtime.mkdir(parents=True, exist_ok=True)
        ledger = runtime / "session-ledger.json"
        self._register_session(root, ledger, session_id, anchor_id,
                               permission_set=permission_set)
        peer = self._link_peer(root, ledger, session_id) if link_peer else None
        events: list[tuple[str, dict]] = []
        bridge = MobileTaskBridge(
            root, poll_interval_sec=0.05,
            global_config_path=str(runtime / "global-missing.json"),
            project_config_path=str(config_path),
            event_sink=lambda event, payload: events.append((event, dict(payload))))
        return {
            "root": root, "config_path": config_path, "anchor": anchor,
            "ledger": ledger, "bridge": bridge, "peer": peer, "events": events,
            "session_id": session_id, "anchor_id": anchor_id,
        }

    def _finish_turn(self, env: dict, turn_id: str, *, session_id=None,
                     ok: bool = True, error_code: str | None = None) -> dict:
        root, bridge = env["root"], env["bridge"]
        sid = session_id or env["session_id"]
        attempt_id = "att-" + turn_id
        create_task_turn(
            root, prompt="turn " + turn_id, mode="ask", turn_id=turn_id,
            extra_fields={"session_id": sid, "project_id": root.name,
                          "attempt_id": attempt_id},
            now_ts=int(time.time()))
        outcome = {
            "ok": ok, "cancelled": False, "reply_text": "done" if ok else "",
            "exit_code": 0 if ok else 1,
            "error_code": None if ok else (error_code or "executor_timeout"),
            "stderr_excerpt": "", "duration_ms": 1,
            "process_spawned": True, "qualified_stop_proven": True,
        }
        finish_turn_attempt(bridge, turn_id, outcome=outcome)
        saved = get_task_turn(root, turn_id)
        self.assertIsNotNone(saved)
        return saved

    def _stop_proof(self, root: Path, attempt_id: str, session_id: str,
                    lease_epoch: int = 7) -> dict:
        register_attempt_launch(
            root, attempt_id=attempt_id, owner_pid=self.dead_pid,
            create_time_ns=123456, worktree_path=str(root),
            session_id=session_id, lease_epoch=lease_epoch)
        proof = issue_bound_stop_proof(
            root, attempt_id, expected_lease_epoch=lease_epoch,
            expected_worktree=str(root))
        self.assertIs(proof.get("qualified_stop_proven"), True, proof)
        return proof

    def _rotation_checkpoint(self, root: Path, anchor: dict, session_id: str,
                             checkpoint_id: str, *, open_gaps=None,
                             workspace_head: str | None = None,
                             attempt_id: str | None = None) -> dict:
        raw = {
            "checkpoint_id": checkpoint_id, "anchor_id": anchor["anchor_id"],
            "execution_anchor_digest": anchor["execution_anchor_digest"],
            "session_id": session_id,
            "workspace_head": workspace_head or self._head(root),
            "verified_at": int(time.time()), "satisfied_criteria": [],
            "open_gaps": list(open_gaps or []), "open_findings": [],
            "failed_fingerprints": [], "next_recommended_action": "continue",
            "roster_utilization": {}, "supersedes_checkpoint_id": None,
        }
        if attempt_id is not None:
            raw["attempt_id"] = attempt_id
        return raw

    def _create_active_turn(self, root: Path, ledger: Path, session_id: str,
                            anchor_id: str, checkpoint_id: str, *,
                            with_launch: bool = True, link_peer: bool = False) -> dict:
        anchor = freeze_execution_anchor(
            root, self._anchor_payload(anchor_id, root.name,
                                       plan_id="plan-" + anchor_id))
        self._register_session(root, ledger, session_id, anchor_id)
        checkpoint = record_semantic_checkpoint(
            root, self._rotation_checkpoint(root, anchor, session_id, checkpoint_id))
        attempt_id = "att-" + session_id
        create_task_turn(
            root, prompt="active", mode="ask", turn_id="turn-active-" + session_id,
            extra_fields={"session_id": session_id, "project_id": root.name,
                          "attempt_id": attempt_id, "worktree_path": str(root),
                          "lease_epoch": 7})
        if with_launch:
            register_attempt_launch(
                root, attempt_id=attempt_id, owner_pid=self.dead_pid,
                create_time_ns=123456, worktree_path=str(root),
                session_id=session_id, lease_epoch=7)
        peer = self._link_peer(root, ledger, session_id) if link_peer else None
        return {
            "anchor": anchor, "checkpoint": checkpoint, "attempt_id": attempt_id,
            "peer": peer, "head": self._head(root),
        }

    def _abort_rotation(self, root: Path, ledger: Path, session_id: str,
                        anchor_id: str, rotation_id: str) -> dict:
        anchor = read_execution_anchor(root, anchor_id)
        self.assertIsNotNone(anchor)
        attempt_id = "att-" + session_id
        self._stop_proof(root, attempt_id, session_id)
        peer = "peer-" + session_id
        send_session_message(
            ledger, from_session_id=peer, to_session_id=session_id,
            body="pending before rotation", now_ts=int(time.time()))
        checkpoint = self._rotation_checkpoint(
            root, anchor, session_id, "cp-" + rotation_id, attempt_id=attempt_id)
        return plan_and_commit_proactive_rotation(
            root, ledger, session_id, anchor_id, checkpoint,
            self._stop_proof(root, attempt_id, session_id), "readonly",
            self._head(root), str(root), lease_epoch=7, rotation_id=rotation_id,
            recent_failed_fingerprints=None, require_drained_messages=True,
            retry_nonce=0, expected_attempt_id=attempt_id)

    def _http_post(self, base_url: str, path: str, body: dict, token: str):
        headers = {"Content-Type": "application/json", "X-Synodx-Session-Token": token}
        request = Request(
            base_url + path, data=json.dumps(body).encode("utf-8"),
            headers=headers, method="POST")
        try:
            with urlopen(request, timeout=20) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            raw = error.read().decode("utf-8")
            return error.code, json.loads(raw) if raw else {}

    def _start_dashboard(self, root: Path, config_path: Path):
        registry = root.parent / (root.name + "-registry.json")
        register_onboarded_project(
            root.name, root, config_path, "active", 0, registry_path=registry)
        global_config = root.parent / (root.name + "-global.json")
        global_config.write_text(
            json.dumps({"schema": "user-global-config/1"}), encoding="utf-8")
        token = "e2e-session-token"
        server, _ = make_dashboard_server(
            root, port=0, global_config_path=global_config,
            project_config_path=config_path, session_token=token,
            registry_path=registry)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread, "http://127.0.0.1:%s" % server.server_port, token

    def _stop_dashboard(self, server, thread) -> None:
        if server is not None:
            server.coop_state["task_bridge"].stop(timeout_sec=2)
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)


class LongRunningAnchorAndCheckpointE2ETests(LongRunningRotationE2EBase):
    def test_explicit_evidence_ref_clears_gaps_without_false_stall(self):
        env = self._make_env(
            "evidence-progress", criteria=["c1", "c2", "c3"],
            session_id="sess-evidence", anchor_id="ea-evidence")
        root, anchor, bridge = env["root"], env["anchor"], env["bridge"]
        self._finish_turn(env, "turn-ordinary")
        anchor_obj = normalize_execution_anchor(anchor)
        head = self._head(root)
        progression = (
            ("cp-ev-1", [{"criterion": "c1", "evidence_ref": "evidence://c1"}],
             ["c2", "c3"], 1100),
            ("cp-ev-2", [{"criterion": "c1", "evidence_ref": "evidence://c1"},
                         {"criterion": "c2", "evidence_ref": "evidence://c2"}],
             ["c3"], 1200),
            ("cp-ev-3", [{"criterion": "c1", "evidence_ref": "evidence://c1"},
                         {"criterion": "c2", "evidence_ref": "evidence://c2"},
                         {"criterion": "c3", "evidence_ref": "evidence://c3"}],
             [], 1300),
        )
        for checkpoint_id, satisfied, gaps, verified_at in progression:
            record_semantic_checkpoint(root, {
                "checkpoint_id": checkpoint_id, "anchor_id": anchor["anchor_id"],
                "execution_anchor_digest": anchor["execution_anchor_digest"],
                "session_id": "sess-evidence", "workspace_head": head,
                "verified_at": verified_at, "satisfied_criteria": satisfied,
                "open_gaps": gaps, "open_findings": [], "failed_fingerprints": [],
                "next_recommended_action": "next", "roster_utilization": {},
                "supersedes_checkpoint_id": None,
            })
        checkpoints = list_semantic_checkpoints(root)
        self.assertEqual(len(checkpoints), 4)
        self.assertEqual(checkpoints[1]["satisfied_criteria"][0]["evidence_ref"],
                         "evidence://c1")
        self.assertEqual(checkpoints[-1]["open_gaps"], [])
        convergence = evaluate_convergence(
            checkpoints,
            expected_anchor_digest=anchor_obj["execution_anchor_digest"],
            stall_threshold=3)
        self.assertEqual(convergence["status"], "progressing")
        self.assertIs(convergence["stalled"], False)
        ledger = load_session_ledger(env["ledger"])
        self.assertEqual(ledger["sessions"]["sess-evidence"]["anchor_id"], "ea-evidence")
        self.assertEqual(anchor["project_id"], root.name)

    def test_three_ordinary_successes_trigger_convergence_stalled(self):
        env = self._make_env(
            "ordinary-stall", criteria=["g1", "g2"],
            session_id="sess-stall", anchor_id="ea-stall")
        root, bridge = env["root"], env["bridge"]
        for index in range(3):
            saved = self._finish_turn(env, f"turn-ok-{index}")
            self.assertEqual(saved["status"], "completed")
        checkpoints = list_semantic_checkpoints(root)
        self.assertEqual(len(checkpoints), 3)
        for checkpoint in checkpoints:
            self.assertEqual(checkpoint["open_gaps"], ["g1", "g2"])
            self.assertEqual(checkpoint["satisfied_criteria"], [])
            self.assertEqual(checkpoint["failed_fingerprints"], [])
        convergence = evaluate_convergence(
            checkpoints,
            expected_anchor_digest=env["anchor"]["execution_anchor_digest"],
            stall_threshold=3)
        self.assertEqual(convergence["status"], "stalled")
        self.assertIs(convergence["stalled"], True)
        trigger = evaluate_rotation_trigger(
            {"status": "active"},
            {"status": convergence["status"], "consecutive_zero_delta": 3},
            {"enabled": True})
        self.assertIn("convergence_stalled", trigger["reasons"])
        self.assertIs(trigger["should_rotate"], True)

    def test_head_advance_and_manual_checkpoint_reentry_no_conflict(self):
        env = self._make_env(
            "reentry", criteria=["c1"], session_id="sess-reentry",
            anchor_id="ea-reentry")
        root, bridge = env["root"], env["bridge"]
        saved = self._finish_turn(env, "turn-old")
        self.assertEqual(saved["status"], "completed")
        first = list_semantic_checkpoints(root)[0]
        (root / "NEXT.txt").write_text("after old turn\n", encoding="utf-8")
        self._git(root, "add", "NEXT.txt")
        self._git(root, "commit", "-m", "advance head")
        new_head = self._head(root)
        self.assertNotEqual(new_head, first["workspace_head"])
        record_semantic_checkpoint(root, {
            "checkpoint_id": "cp-manual", "anchor_id": "ea-reentry",
            "execution_anchor_digest": first["execution_anchor_digest"],
            "session_id": "sess-reentry", "workspace_head": new_head,
            "verified_at": 2000, "satisfied_criteria": [], "open_gaps": ["c1"],
            "open_findings": [], "failed_fingerprints": [],
            "next_recommended_action": "continue", "roster_utilization": {},
            "supersedes_checkpoint_id": None,
        })
        store = resolve_project_store(root)
        revision_before = store.read()["revision"]
        replayed = maybe_record_turn_checkpoint(
            bridge, get_task_turn(root, "turn-old"))
        self.assertEqual(replayed, first)
        finish_turn_attempt(bridge, "turn-old", outcome={"ok": True})
        self.assertEqual(store.read()["revision"], revision_before)
        self.assertEqual(len(list_semantic_checkpoints(root)), 2)
        self.assertFalse(any(
            event == "checkpoint_record_failed" for event, _ in env["events"]))


class LongRunningDrainAndRecoveryE2ETests(LongRunningRotationE2EBase):
    def test_live_message_and_continue_intent_block_rotation(self):
        env = self._make_env(
            "drain-message", criteria=["c1"], session_id="sess-drain",
            anchor_id="ea-drain", link_peer=True)
        root, ledger = env["root"], env["ledger"]
        send_session_message(
            ledger, from_session_id=env["peer"], to_session_id="sess-drain",
            body="live queued", now_ts=int(time.time()))
        proof = self._stop_proof(root, "att-drain", "sess-drain")
        checkpoint = self._rotation_checkpoint(
            root, env["anchor"], "sess-drain", "cp-drain", attempt_id="att-drain")
        result = plan_and_commit_proactive_rotation(
            root, ledger, "sess-drain", "ea-drain", checkpoint, proof,
            "readonly", self._head(root), str(root), lease_epoch=7,
            rotation_id="rot-drain-msg", recent_failed_fingerprints=None,
            require_drained_messages=True, retry_nonce=0,
            expected_attempt_id="att-drain")
        self.assertEqual(result["stage"], "aborted_conflict")
        self.assertEqual(result["metadata"]["conflict_reason"],
                         "undelivered_messages_pending")
        self.assertEqual(read_rotation_intent(root, "rot-drain-msg")["stage"],
                         "aborted_conflict")
        env2 = self._make_env(
            "drain-intent", criteria=["c1"], session_id="sess-intent",
            anchor_id="ea-intent")
        root2, ledger2 = env2["root"], env2["ledger"]
        intent = submit_start_session_intent(
            ledger2, requester_session_id="sess-intent", project_id=root2.name,
            target_role="worker", permission_set="readonly",
            prompt_summary="continue pending", revision=self._head(root2),
            now_ts=int(time.time()), idempotency_key="continue-block")
        self.assertEqual(intent["status"], "pending_scheduler")
        proof2 = self._stop_proof(root2, "att-intent", "sess-intent")
        checkpoint2 = self._rotation_checkpoint(
            root2, env2["anchor"], "sess-intent", "cp-intent",
            attempt_id="att-intent")
        result2 = plan_and_commit_proactive_rotation(
            root2, ledger2, "sess-intent", "ea-intent", checkpoint2, proof2,
            "readonly", self._head(root2), str(root2), lease_epoch=7,
            rotation_id="rot-drain-intent", recent_failed_fingerprints=None,
            require_drained_messages=True, retry_nonce=0,
            expected_attempt_id="att-intent")
        self.assertEqual(result2["stage"], "aborted_conflict")
        self.assertEqual(result2["metadata"]["conflict_reason"],
                         "pending_start_intents")

    def test_expired_message_does_not_block_rotation(self):
        env = self._make_env(
            "drain-expired", criteria=["c1"], session_id="sess-expired",
            anchor_id="ea-expired", link_peer=True)
        root, ledger = env["root"], env["ledger"]
        message = send_session_message(
            ledger, from_session_id=env["peer"], to_session_id="sess-expired",
            body="expired message", now_ts=int(time.time()) - 10000)
        self.assertLess(message["expires_at"], int(time.time()))
        proof = self._stop_proof(root, "att-expired", "sess-expired")
        checkpoint = self._rotation_checkpoint(
            root, env["anchor"], "sess-expired", "cp-expired",
            attempt_id="att-expired")
        result = plan_and_commit_proactive_rotation(
            root, ledger, "sess-expired", "ea-expired", checkpoint, proof,
            "readonly", self._head(root), str(root), lease_epoch=7,
            rotation_id="rot-expired", recent_failed_fingerprints=None,
            require_drained_messages=True, retry_nonce=0,
            expected_attempt_id="att-expired")
        self.assertEqual(result["stage"], "completed")
        self.assertEqual(
            load_session_ledger(ledger)["sessions"]["sess-expired"]["status"],
            "superseded")

    def test_crash_after_commit_new_message_aborts_on_reconcile(self):
        env = self._make_env(
            "crash-compensation", criteria=["c1"], session_id="sess-crash",
            anchor_id="ea-crash", link_peer=True)
        root, ledger = env["root"], env["ledger"]
        proof = self._stop_proof(root, "att-crash", "sess-crash")
        checkpoint = self._rotation_checkpoint(
            root, env["anchor"], "sess-crash", "cp-crash", attempt_id="att-crash")
        with mock.patch.object(
                rotation, "_mark_ledger_rotation",
                side_effect=RuntimeError("simulated crash")):
            with self.assertRaises(RuntimeError):
                plan_and_commit_proactive_rotation(
                    root, ledger, "sess-crash", "ea-crash", checkpoint, proof,
                    "readonly", self._head(root), str(root), lease_epoch=7,
                    rotation_id="rot-crash", recent_failed_fingerprints=None,
                    require_drained_messages=True, retry_nonce=0,
                    expected_attempt_id="att-crash")
        committed = read_rotation_intent(root, "rot-crash")
        self.assertEqual(committed["stage"], "committed")
        self.assertIs(committed["require_drained_messages"], True)
        send_session_message(
            ledger, from_session_id=env["peer"], to_session_id="sess-crash",
            body="arrived after crash", now_ts=int(time.time()))
        results = reconcile_pending_rotations(root, ledger)
        self.assertTrue(any(
            row.get("rotation_id") == "rot-crash"
            and row.get("stage") == "aborted_conflict" for row in results))
        aborted = read_rotation_intent(root, "rot-crash")
        self.assertEqual(aborted["metadata"]["conflict_reason"],
                         "undelivered_messages_pending")
        sessions = load_session_ledger(ledger)["sessions"]
        self.assertNotEqual(sessions["sess-crash"].get("status"), "superseded")
        self.assertEqual(len(sessions), 2)

    def test_superseded_session_rejects_messages_and_intents(self):
        env = self._make_env(
            "superseded", criteria=["c1"], session_id="sess-super",
            anchor_id="ea-super", link_peer=True)
        root, ledger = env["root"], env["ledger"]
        proof = self._stop_proof(root, "att-super", "sess-super")
        checkpoint = self._rotation_checkpoint(
            root, env["anchor"], "sess-super", "cp-super", attempt_id="att-super")
        result = plan_and_commit_proactive_rotation(
            root, ledger, "sess-super", "ea-super", checkpoint, proof,
            "readonly", self._head(root), str(root), lease_epoch=7,
            rotation_id="rot-super", recent_failed_fingerprints=None,
            require_drained_messages=True, retry_nonce=0,
            expected_attempt_id="att-super")
        self.assertEqual(result["stage"], "completed")
        self.assertEqual(
            load_session_ledger(ledger)["sessions"]["sess-super"]["status"],
            "superseded")
        with self.assertRaises(CrossSessionError) as message_error:
            send_session_message(
                ledger, from_session_id=env["peer"], to_session_id="sess-super",
                body="should be rejected", now_ts=int(time.time()))
        self.assertEqual(message_error.exception.code, "session_superseded")
        before_count = len(load_session_ledger(ledger)["messages"])
        with self.assertRaises(CrossSessionError) as sender_error:
            send_session_message(
                ledger, from_session_id="sess-super", to_session_id=env["peer"],
                body="superseded sender rejected", now_ts=int(time.time()))
        self.assertEqual(sender_error.exception.code, "session_superseded")
        self.assertEqual(len(load_session_ledger(ledger)["messages"]), before_count)
        with self.assertRaises(CrossSessionError) as intent_error:
            submit_start_session_intent(
                ledger, requester_session_id="sess-super", project_id=root.name,
                target_role="worker", permission_set="readonly",
                prompt_summary="should be rejected", revision=self._head(root),
                now_ts=int(time.time()))
        self.assertEqual(intent_error.exception.code, "session_superseded")


class LongRunningHubAndHandoffE2ETests(LongRunningRotationE2EBase):
    def test_hub_lock_concurrency_register_stop_and_missing_context_ratio(self):
        env = self._make_env(
            "hub-concurrency", criteria=["c1"], session_id="sess-hub",
            anchor_id="ea-hub", link_peer=True)
        root, ledger = env["root"], env["ledger"]
        proof = self._stop_proof(root, "att-hub", "sess-hub")
        checkpoint = self._rotation_checkpoint(
            root, env["anchor"], "sess-hub", "cp-hub", attempt_id="att-hub")
        with mock.patch.object(
                rotation, "_mark_ledger_rotation",
                side_effect=RuntimeError("simulated crash")):
            with self.assertRaises(RuntimeError):
                plan_and_commit_proactive_rotation(
                    root, ledger, "sess-hub", "ea-hub", checkpoint, proof,
                    "readonly", self._head(root), str(root), lease_epoch=7,
                    rotation_id="rot-hub-concurrent",
                    recent_failed_fingerprints=None,
                    require_drained_messages=True, retry_nonce=0,
                    expected_attempt_id="att-hub")
        send_session_message(
            ledger, from_session_id=env["peer"], to_session_id="sess-hub",
            body="drain before hub abort", now_ts=int(time.time()))
        entry = {"project_id": root.name, "target_root": str(root), "mode": "active",
                 "config_path": str(env["config_path"])}
        second_root = self._make_repo("hub-second")
        second_config = self._write_project_config(second_root)
        second_entry = {"project_id": second_root.name,
                        "target_root": str(second_root), "mode": "active",
                        "config_path": str(second_config)}

        def executor(_spec, _prompt, _root, **_kwargs):
            return {"ok": True, "cancelled": False, "reply_text": "done",
                    "exit_code": 0, "error_code": None, "stderr_excerpt": "",
                    "duration_ms": 1, "process_spawned": True,
                    "qualified_stop_proven": True}

        hub = UnifiedSchedulerHub(
            root, project_entries=[entry], executor_fn=executor,
            stop_proof_fn=issue_bound_stop_proof, poll_interval_sec=0.02,
            priority_queue_policy={"enabled": False})
        self.assertIs(hub._stop_proof_fn, issue_bound_stop_proof)
        errors, acquired, registered = [], [], []
        hub.start()
        self.addCleanup(hub.stop, 1.0)

        def lock_worker():
            try:
                for _ in range(60):
                    with hub._lock:
                        acquired.append(True)
                    time.sleep(0.002)
            except Exception as error:  # pragma: no cover - surfaced by assertion
                errors.append(error)

        def register_worker():
            try:
                time.sleep(0.01)
                registered.append(hub.register_project(second_entry))
            except Exception as error:  # pragma: no cover
                errors.append(error)

        def stop_worker():
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    intent = read_rotation_intent(root, "rot-hub-concurrent")
                    if intent and intent.get("stage") == "aborted_conflict":
                        break
                    time.sleep(0.01)
                hub.stop(timeout_sec=2.0)
            except Exception as error:  # pragma: no cover
                errors.append(error)

        threads = [threading.Thread(target=worker) for worker in
                   (lock_worker, register_worker, stop_worker)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(acquired)
        self.assertEqual(registered, [True])
        aborted = read_rotation_intent(root, "rot-hub-concurrent")
        self.assertEqual(aborted["stage"], "aborted_conflict")
        self.assertEqual(aborted["metadata"]["conflict_reason"],
                         "undelivered_messages_pending")
        missing = evaluate_rotation_trigger(
            {"status": "active", "context_ratio": None},
            {"status": "progressing", "consecutive_zero_delta": 0},
            {"enabled": True})
        self.assertIs(missing["should_rotate"], False)
        self.assertNotIn("context_ratio_limit", missing["reasons"])

    def test_rotation_handoff_preserves_failed_fingerprints_inline_and_manifest(self):
        for label, large in (("inline", False), ("manifest", True)):
            with self.subTest(branch=label):
                self._assert_handoff_branch(label, large)

    def _assert_handoff_branch(self, label: str, large: bool) -> None:
        env = self._make_env(
            "handoff-" + label, criteria=["c1"], session_id="sess-" + label,
            anchor_id="ea-" + label)
        root, ledger, bridge = env["root"], env["ledger"], env["bridge"]
        failed = self._finish_turn(
            env, "turn-failed-" + label, ok=False, error_code="executor_timeout")
        self.assertEqual(failed["status"], "failed")
        failed_checkpoint = list_semantic_checkpoints(root)[-1]
        history = list(failed_checkpoint["failed_fingerprints"])
        self.assertEqual(history, ["failed:executor_timeout"])
        self._finish_turn(env, "turn-success-" + label, ok=True)
        latest = list_semantic_checkpoints(root)[-1]
        self.assertEqual(latest["failed_fingerprints"], [])
        gaps = ["g1"] if not large else ["G" * 5000]
        attempt_id = "att-rot-" + label
        proof = self._stop_proof(root, attempt_id, "sess-" + label)
        checkpoint = self._rotation_checkpoint(
            root, env["anchor"], "sess-" + label, "cp-rot-" + label,
            open_gaps=gaps, attempt_id=attempt_id)
        rotation_id = "rot-handoff-" + label
        result = plan_and_commit_proactive_rotation(
            root, ledger, "sess-" + label, "ea-" + label, checkpoint, proof,
            "readonly", self._head(root), str(root), lease_epoch=7,
            rotation_id=rotation_id, recent_failed_fingerprints=history,
            require_drained_messages=True, retry_nonce=0,
            expected_attempt_id=attempt_id)
        self.assertEqual(result["stage"], "completed")
        intent = read_rotation_intent(root, rotation_id)
        new_session = load_session_ledger(ledger)["sessions"][intent["new_session_id"]]
        for field in ("context_fingerprint", "skill_bindings_digest"):
            self.assertEqual(new_session[field], intent[field])
        envelope = intent["handoff_envelope"]
        self.assertEqual(envelope["failed_fingerprints"], history)
        manifest_path = resolve_project_runtime_dir(root) / "rotation-manifests" / (
            rotation_id + ".json")
        if not large:
            self.assertNotIn("external_manifest_ref", envelope)
            self.assertFalse(manifest_path.exists())
        else:
            reference = envelope["external_manifest_ref"]
            self.assertEqual(reference["ref"],
                             f"rotation-manifests/{rotation_id}.json")
            manifest_path = resolve_project_runtime_dir(root) / reference["ref"]
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            digest = manifest.pop("sha256")
            self.assertEqual(digest, canonical_digest(manifest))
            self.assertEqual(digest, reference["sha256"])
            self.assertEqual(manifest["failed_fingerprints"], history)
            self.assertEqual(manifest["open_gaps"], gaps)
        captured = []

        def executor(_spec, prompt, _root, **_kwargs):
            captured.append(prompt)
            return {"ok": True, "cancelled": False, "reply_text": "done",
                    "exit_code": 0, "error_code": None, "stderr_excerpt": "",
                    "duration_ms": 1, "process_spawned": True,
                    "qualified_stop_proven": True}

        s2_bridge = MobileTaskBridge(
            root, executor_fn=executor, poll_interval_sec=0.05,
            global_config_path=str(resolve_project_runtime_dir(root) /
                                   "global-missing.json"),
            project_config_path=str(env["config_path"]))
        self.assertTrue(s2_bridge.run_next_turn_once())
        self.assertEqual(len(captured), 1)
        expected_text = json.dumps(
            envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        self.assertIn(expected_text, captured[0])
        parsed = json.loads(expected_text)
        self.assertEqual(parsed["failed_fingerprints"], history)
        if large:
            self.assertEqual(parsed["external_manifest_ref"],
                             envelope["external_manifest_ref"])


class LongRunningDashboardRouteE2ETests(LongRunningRotationE2EBase):
    def test_routes_e2e_replay_conflict_unproven_and_recover(self):
        env = self._make_env("routes-e2e", criteria=["c1"])
        root, ledger = env["root"], env["ledger"]
        self._write_project_config(root)
        attempt_info = self._create_active_turn(
            root, ledger, "sess-route", "ea-route", "cp-route")
        self._create_active_turn(
            root, ledger, "sess-unproven", "ea-unproven", "cp-unproven",
            with_launch=False)
        self._create_active_turn(
            root, ledger, "sess-abort", "ea-abort", "cp-abort", link_peer=True)
        self.assertEqual(
            self._abort_rotation(root, ledger, "sess-abort", "ea-abort",
                                 "rot-abort-e2e")["stage"], "aborted_conflict")
        server, thread, base, token = self._start_dashboard(root, env["config_path"])
        try:
            head = self._head(root)
            cont_body = {
                "project_id": root.name, "session_id": "sess-route",
                "idempotency_key": "cont-e2e", "expected_head": head,
            }
            status, first = self._http_post(
                base, "/api/v1/sessions/continue", cont_body, token)
            self.assertEqual(status, 200, first)
            self.assertIs(first["deduplicated"], False)
            seq = server.coop_state["cursor_buffer"].latest_seq
            status, replay = self._http_post(
                base, "/api/v1/sessions/continue", cont_body, token)
            self.assertEqual((status, replay["deduplicated"]), (200, True))
            self.assertEqual(server.coop_state["cursor_buffer"].latest_seq, seq)
            status, conflict = self._http_post(
                base, "/api/v1/sessions/continue",
                {**cont_body, "prompt_summary": "changed"}, token)
            self.assertEqual((status, conflict["error"]),
                             (409, "idempotency_payload_conflict"))
            rot_body = {
                "project_id": root.name, "session_id": "sess-route",
                "anchor_id": "ea-route", "checkpoint_id": "cp-route",
                "expected_head": head, "rotation_id": "rot-e2e",
                "new_permission_set": "readonly",
            }
            status, rotated = self._http_post(
                base, "/api/v1/sessions/rotate", rot_body, token)
            self.assertEqual(status, 200, rotated)
            self.assertEqual((rotated["deduplicated"], rotated["stage"]),
                             (False, "completed"))
            seq = server.coop_state["cursor_buffer"].latest_seq
            status, replay = self._http_post(
                base, "/api/v1/sessions/rotate", rot_body, token)
            self.assertEqual((status, replay["deduplicated"]), (200, True))
            self.assertEqual(server.coop_state["cursor_buffer"].latest_seq, seq)
            status, conflict = self._http_post(
                base, "/api/v1/sessions/rotate",
                {**rot_body, "checkpoint_id": "cp-other"}, token)
            self.assertEqual((status, conflict["error"]),
                             (409, "rotation_intent_conflict"))
            status, unproven = self._http_post(base, "/api/v1/sessions/rotate", {
                "project_id": root.name, "session_id": "sess-unproven",
                "anchor_id": "ea-unproven", "checkpoint_id": "cp-unproven",
                "expected_head": head, "rotation_id": "rot-unproven",
            }, token)
            self.assertEqual((status, unproven["error"]),
                             (409, "stop_proof_unproven"))
            self.assertIsNone(read_rotation_intent(root, "rot-unproven"))
            status, mismatch = self._http_post(
                base, "/api/v1/sessions/recover-rotation", {
                    "project_id": root.name, "rotation_id": "rot-abort-e2e",
                    "expected_old_session_id": "wrong-session",
                }, token)
            self.assertEqual((status, mismatch["error"]),
                             (409, "old_session_mismatch"))
            recover_body = {
                "project_id": root.name, "rotation_id": "rot-abort-e2e",
                "expected_old_session_id": "sess-abort",
            }
            status, recovered = self._http_post(
                base, "/api/v1/sessions/recover-rotation", recover_body, token)
            self.assertEqual(status, 200, recovered)
            self.assertEqual((recovered["deduplicated"], recovered["recovered"],
                              recovered["old_session_status"]),
                             (False, True, "resumable"))
            seq = server.coop_state["cursor_buffer"].latest_seq
            status, replay = self._http_post(
                base, "/api/v1/sessions/recover-rotation", recover_body, token)
            self.assertEqual((status, replay["deduplicated"]), (200, True))
            self.assertEqual(server.coop_state["cursor_buffer"].latest_seq, seq)
            self.assertEqual(attempt_info["attempt_id"], "att-sess-route")
        finally:
            self._stop_dashboard(server, thread)

    def test_routes_restart_keeps_single_intent_and_rotation_turn(self):
        env = self._make_env("routes-restart", criteria=["c1"])
        root, ledger = env["root"], env["ledger"]
        self._create_active_turn(root, ledger, "sess-route", "ea-route", "cp-route")
        server, thread, base, token = self._start_dashboard(root, env["config_path"])
        head = self._head(root)
        cont_body = {
            "project_id": root.name, "session_id": "sess-route",
            "idempotency_key": "cont-restart", "expected_head": head,
        }
        rot_body = {
            "project_id": root.name, "session_id": "sess-route",
            "anchor_id": "ea-route", "checkpoint_id": "cp-route",
            "expected_head": head, "rotation_id": "rot-restart",
            "new_permission_set": "readonly",
        }
        try:
            status, first_cont = self._http_post(
                base, "/api/v1/sessions/continue", cont_body, token)
            self.assertEqual(status, 200, first_cont)
            status, first_rot = self._http_post(
                base, "/api/v1/sessions/rotate", rot_body, token)
            self.assertEqual(status, 200, first_rot)
            self.assertEqual(first_rot["stage"], "completed")
            turn_id = first_rot["new_turn_id"]
        finally:
            self._stop_dashboard(server, thread)
        server2, thread2, base2, token2 = self._start_dashboard(
            root, env["config_path"])
        try:
            status, replay_cont = self._http_post(
                base2, "/api/v1/sessions/continue", cont_body, token2)
            self.assertEqual((status, replay_cont.get("deduplicated")),
                             (200, True), replay_cont)
            status, replay_rot = self._http_post(
                base2, "/api/v1/sessions/rotate", rot_body, token2)
            self.assertEqual((status, replay_rot["deduplicated"]), (200, True))
            self.assertEqual(server2.coop_state["cursor_buffer"].latest_seq, 0)
            intents = [item for item in load_session_ledger(ledger)["intents"]
                       if item.get("idempotency_key") == "cont-restart"]
            self.assertEqual(len(intents), 1)
            store = resolve_project_store(root).read()
            records = [item for item in store["data"]["rotation_intents"]
                       if item.get("rotation_id") == "rot-restart"]
            self.assertEqual(len(records), 1)
            self.assertEqual(read_rotation_intent(root, "rot-restart")["stage"],
                             "completed")
            turns = [turn for turn in list_task_turns(root, limit=100)
                     if turn.get("rotation_id") == "rot-restart"]
            self.assertEqual(len(turns), 1)
            self.assertEqual(turns[0]["turn_id"], turn_id)
        finally:
            self._stop_dashboard(server2, thread2)


if __name__ == "__main__":
    unittest.main()
