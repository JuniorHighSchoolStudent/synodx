"""Owner-only session write routes: auth, 413/404, idempotent replay and SSE."""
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
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from synodx.cross_session_messenger import (
    link_sessions,
    register_session_thread,
    send_session_message,
)
from synodx.dashboard_server import MAX_JSON_BODY_BYTES, make_dashboard_server
from synodx.dashboard_session_ui import (
    get_session_manager_client_js,
    render_session_manager_pane_html,
)
from synodx.mobile_task_executor_process import register_attempt_launch
from synodx.mobile_task_turn_store import create_task_turn, list_task_turns
from synodx.onboarded_project_registry import register_onboarded_project
from synodx.paths import resolve_project_runtime_dir
from synodx.session_rotation_coordinator import plan_and_commit_proactive_rotation
from synodx.store_semantic_checkpoints import (
    freeze_execution_anchor,
    list_pending_rotation_intents,
    read_rotation_intent,
    record_semantic_checkpoint,
)
from synodx.store_session_thread_ledger import load_session_ledger

SESSION_TOKEN = "write-route-session-token"
PLAN_SHA = "a" * 64
BASE_COMMIT = "b" * 40


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=30)
    return proc.pid


def _anchor_payload(anchor_id: str = "ea-1", project_id: str = "primary") -> dict:
    return {
        "anchor_id": anchor_id, "project_id": project_id, "plan_id": "plan-1",
        "plan_sha256": PLAN_SHA, "base_commit": BASE_COMMIT, "goal_digest": "goal-1",
        "plan_anchor_digest": "d" * 64, "plan_receipt_digest": "r" * 64,
        "write_set": ["synodx/x.py"],
        "execution_roster_intent": {
            "declared_by": "owner", "preferred_profiles": ["p1"],
            "cost_preference": None, "notes": None,
        },
        "superseded_by": None,
    }


def _checkpoint_payload(anchor: dict, *, checkpoint_id: str, session_id: str,
                        workspace_head: str, open_gaps=None) -> dict:
    return {
        "checkpoint_id": checkpoint_id, "anchor_id": anchor["anchor_id"],
        "execution_anchor_digest": anchor["execution_anchor_digest"],
        "session_id": session_id, "workspace_head": workspace_head,
        "verified_at": 1000, "satisfied_criteria": [],
        "open_gaps": list(open_gaps or []), "open_findings": [],
        "failed_fingerprints": [], "next_recommended_action": "continue",
        "roster_utilization": {}, "supersedes_checkpoint_id": None,
    }


class SessionWriteRouteBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="session-write-routes-")
        self.addCleanup(self.temp.cleanup)
        self.sandbox = Path(self.temp.name)
        self.root = self.sandbox / "primary"
        self.root.mkdir()
        self._git("init", "-q")
        (self.root / "README.md").write_text("# primary\n", encoding="utf-8")
        self._git("add", "README.md")
        self._git("commit", "-qm", "base")
        self.head = self._git("rev-parse", "HEAD").strip()
        self.ledger_path = resolve_project_runtime_dir(self.root) / "session-ledger.json"
        self.global_path = self.sandbox / "global.json"
        self.global_path.write_text(json.dumps({"schema": "user-global-config/1"}), encoding="utf-8")
        self.project_config = self.root / "coordination" / "project-config.json"
        self.project_config.parent.mkdir(parents=True, exist_ok=True)
        self.project_config.write_text(json.dumps({
            "schema": "project-coop-config/1", "project_id": "primary",
            "mode": "active", "enforce_pool_gates": False, "default_pool_enabled": True,
            "pool_usage_weights": {}, "session_rotation_policy": {"enabled": True},
            "scheduler_routing": {"max_concurrent_projects": 2},
        }), encoding="utf-8")
        runtime = resolve_project_runtime_dir(self.root)
        runtime.mkdir(parents=True, exist_ok=True)
        (runtime / "turn-executors.json").write_text(
            json.dumps([{
                "pool": "pool-a", "model_id": "model-a", "modes": ["ask", "work"],
                "declared_readonly": True, "argv_template": [sys.executable, "-c", "pass"],
                "skip_which_check": True,
            }]), encoding="utf-8")
        self.registry = self.sandbox / "registry.json"
        self.other_root = self.sandbox / "other"
        self.other_root.mkdir()
        (self.other_root / "coordination").mkdir()
        other_cfg = self.other_root / "coordination" / "project-config.json"
        other_cfg.write_text(json.dumps({
            "schema": "project-coop-config/1", "project_id": "other", "mode": "active",
        }), encoding="utf-8")
        register_onboarded_project(
            "other", self.other_root, other_cfg, "active", 0, registry_path=self.registry)
        register_onboarded_project(
            "primary", self.root, self.project_config, "active", 0, registry_path=self.registry)
        self.server, _ = make_dashboard_server(
            self.root, port=0, global_config_path=self.global_path,
            project_config_path=self.project_config, session_token=SESSION_TOKEN,
            registry_path=self.registry, device_ledger_path=self.sandbox / "devices.json",
            enable_device_pairing=True, secure_transport=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = "http://127.0.0.1:%s" % self.server.server_port
        self.tokens = {role: self._pair(role)["device_token"]
                       for role in ("viewer", "operator", "owner")}
        self.dead_pid = _dead_pid()

    def tearDown(self) -> None:
        if getattr(self, "server", None) is not None:
            self.server.coop_state["task_bridge"].stop(timeout_sec=2)
            self.server.shutdown()
            self.server.server_close()
        if getattr(self, "thread", None) is not None:
            self.thread.join(timeout=5)

    def _git(self, *args: str) -> str:
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e.invalid",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e.invalid"}
        proc = subprocess.run(
            ["git", "-C", str(self.root), *args], capture_output=True,
            text=True, check=True, env=env)
        return proc.stdout

    def _request(self, path: str, body=None, *, role: str | None = None,
                 bearer: bool = False, raw: bytes | None = None):
        headers, data = {}, None
        if raw is not None:
            data, headers["Content-Type"] = raw, "application/json"
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        token = self.tokens[role] if role else SESSION_TOKEN
        if bearer:
            headers["Authorization"] = "Bearer " + token
        else:
            headers["X-Synodx-Session-Token"] = token
        request = Request(
            self.base_url + path, data=data, headers=headers,
            method="POST" if data is not None else "GET")
        try:
            with urlopen(request, timeout=20) as response:
                return response.status, response.read().decode("utf-8")
        except HTTPError as error:
            return error.code, error.read().decode("utf-8")

    def _pair(self, role: str) -> dict:
        status, raw = self._request(
            "/api/v1/pair/challenge", {"role": role, "ttl_sec": 60})
        self.assertEqual(status, 200, raw)
        challenge = json.loads(raw)
        status, raw = self._request("/api/v1/pair/complete", {
            "challenge_id": challenge["challenge_id"],
            "one_time_code": challenge["one_time_code"],
            "device_label": role,
        })
        self.assertEqual(status, 200, raw)
        return json.loads(raw)

    def _events(self) -> list[dict]:
        buf = self.server.coop_state["cursor_buffer"]
        if buf.latest_seq == 0:
            return []
        report = buf.resume_from_cursor(f"{buf.epoch_id}:0")
        return list(report.get("events") or [])

    def _create_session(self, session_id: str = "sess-1", anchor_id: str = "ea-1",
                        *, linked_peer: bool = False) -> dict:
        record = register_session_thread(
            self.ledger_path, session_id=session_id, project_id="primary",
            context_fingerprint="a" * 64, skill_bindings_digest="b" * 64,
            pool="pool-a", model="model-a", permission_set="readonly",
            revision="rev-1", anchor_id=anchor_id, now_ts=100)
        anchor = freeze_execution_anchor(self.root, _anchor_payload(anchor_id))
        checkpoint_id = "cp-" + session_id
        checkpoint = record_semantic_checkpoint(self.root, _checkpoint_payload(
            anchor, checkpoint_id=checkpoint_id, session_id=session_id,
            workspace_head=self.head))
        attempt_id = "att-" + session_id
        create_task_turn(
            self.root, prompt="active work", mode="ask", turn_id="turn-" + session_id,
            extra_fields={"session_id": session_id, "attempt_id": attempt_id,
                          "worktree_path": str(self.root), "lease_epoch": 7})
        register_attempt_launch(
            self.root, attempt_id=attempt_id, owner_pid=self.dead_pid,
            create_time_ns=1234, worktree_path=str(self.root),
            session_id=session_id, lease_epoch=7)
        peer = None
        if linked_peer:
            peer = "peer-" + session_id
            register_session_thread(
                self.ledger_path, session_id=peer, project_id="primary",
                context_fingerprint="a" * 64, skill_bindings_digest="b" * 64,
                pool="pool-a", model="model-a", permission_set="readonly",
                revision="rev-1", now_ts=100)
            link_sessions(self.ledger_path, session_a=peer, session_b=session_id,
                          now_ts=101)
        return {
            "session": record, "anchor": anchor, "checkpoint": checkpoint,
            "anchor_id": anchor_id, "checkpoint_id": checkpoint_id,
            "expected_head": self.head, "attempt_id": attempt_id, "peer": peer,
        }

    def _rotate_body(self, info: dict, rotation_id: str = "rot-route-1", **extra) -> dict:
        body = {
            "project_id": "primary", "session_id": info["session"]["session_id"],
            "anchor_id": info["anchor_id"], "checkpoint_id": info["checkpoint_id"],
            "expected_head": info["expected_head"], "rotation_id": rotation_id,
        }
        body.update(extra)
        return body

    def _abort_rotation(self, info: dict, rotation_id: str = "rot-aborted") -> dict:
        session_id = info["session"]["session_id"]
        if info["peer"] is None:
            peer = "peer-late"
            register_session_thread(
                self.ledger_path, session_id=peer, project_id="primary",
                context_fingerprint="a" * 64, skill_bindings_digest="b" * 64,
                pool="pool-a", model="model-a", permission_set="readonly",
                revision="rev-1", now_ts=100)
            link_sessions(self.ledger_path, session_a=peer, session_b=session_id,
                          now_ts=101)
        else:
            peer = info["peer"]
        send_session_message(
            self.ledger_path, from_session_id=peer, to_session_id=session_id,
            body="pending message", now_ts=int(time.time()))
        proof = {
            "qualified_stop_proven": True, "checked_count": 1,
            "attempt_id": info["attempt_id"], "owner_pid": self.dead_pid,
            "lease_epoch": 7, "worktree_path": str(self.root),
            "reason": "verified_stopped", "unproven_pids": [],
        }
        return plan_and_commit_proactive_rotation(
            self.root, self.ledger_path, session_id, info["anchor_id"],
            self._checkpoint_raw(info), proof, "readonly", self.head,
            str(self.root), lease_epoch=7, rotation_id=rotation_id,
            recent_failed_fingerprints=None, require_drained_messages=True,
            retry_nonce=0, expected_attempt_id=info["attempt_id"])

    def _checkpoint_raw(self, info: dict) -> dict:
        anchor = info["anchor"]
        return _checkpoint_payload(
            anchor, checkpoint_id=info["checkpoint_id"],
            session_id=info["session"]["session_id"], workspace_head=self.head)


class SessionWriteRouteAuthTests(SessionWriteRouteBase):
    def test_non_owner_is_forbidden_and_oversized_body_is_413(self):
        paths = (
            "/api/v1/sessions/continue", "/api/v1/sessions/rotate",
            "/api/v1/sessions/recover-rotation",
        )
        body = {"session_id": "sess-1", "idempotency_key": "k", "expected_head": self.head,
                "anchor_id": "ea-1", "checkpoint_id": "cp-1", "rotation_id": "rot-1"}
        for path in paths:
            for role in ("viewer", "operator"):
                with self.subTest(path=path, role=role):
                    status, raw = self._request(path, body, role=role, bearer=True)
                    self.assertEqual(status, 403, raw)
        oversized = b'{"pad":"' + b"x" * (MAX_JSON_BODY_BYTES + 64) + b'"}'
        for path in paths:
            with self.subTest(oversized=path):
                status, raw = self._request(path, role="owner", bearer=True, raw=oversized)
                self.assertEqual((status, json.loads(raw)["error"]),
                                 (413, "payload_too_large"))

    def test_cross_project_and_unknown_project_are_404(self):
        info = self._create_session()
        continue_body = {
            "session_id": info["session"]["session_id"], "idempotency_key": "k-cross",
            "expected_head": self.head,
        }
        rotate_body = self._rotate_body(info, rotation_id="rot-cross")
        cases = [
            ("/api/v1/sessions/continue", continue_body, "other"),
            ("/api/v1/sessions/continue", continue_body, "missing-project"),
            ("/api/v1/sessions/rotate", rotate_body, "other"),
            ("/api/v1/sessions/rotate", rotate_body, "missing-project"),
            ("/api/v1/sessions/recover-rotation",
             {"rotation_id": "rot-cross", "expected_old_session_id": "sess-1"}, "other"),
            ("/api/v1/sessions/recover-rotation",
             {"rotation_id": "rot-cross", "expected_old_session_id": "sess-1"}, "missing-project"),
        ]
        for path, body, project_id in cases:
            with self.subTest(path=path, project=project_id):
                status, raw = self._request(
                    path, {**body, "project_id": project_id},
                    role="owner", bearer=True)
                self.assertEqual(status, 404, raw)


class SessionContinueRouteTests(SessionWriteRouteBase):
    def test_continue_replay_dedup_zero_duplicate_sse_and_payload_conflict(self):
        info = self._create_session()
        body = {
            "project_id": "primary", "session_id": info["session"]["session_id"],
            "idempotency_key": "continue-key-1", "expected_head": self.head,
        }
        status, raw = self._request("/api/v1/sessions/continue", body, role="owner", bearer=True)
        self.assertEqual(status, 200, raw)
        first = json.loads(raw)
        self.assertIs(first["deduplicated"], False)
        events = [item["event_type"] for item in self._events()]
        self.assertEqual(events.count("session_continue_intent_submitted"), 1)
        seq_before = self.server.coop_state["cursor_buffer"].latest_seq
        status, raw = self._request("/api/v1/sessions/continue", body, role="owner", bearer=True)
        self.assertEqual(status, 200, raw)
        replay = json.loads(raw)
        self.assertEqual((replay["deduplicated"], replay["intent_id"]),
                         (True, first["intent_id"]))
        self.assertEqual(self.server.coop_state["cursor_buffer"].latest_seq, seq_before)
        self.assertEqual(len(load_session_ledger(self.ledger_path)["intents"]), 1)
        status, raw = self._request(
            "/api/v1/sessions/continue", {**body, "prompt_summary": "changed payload"},
            role="owner", bearer=True)
        self.assertEqual((status, json.loads(raw)["error"]),
                         (409, "idempotency_payload_conflict"))
        self.assertEqual(len(load_session_ledger(self.ledger_path)["intents"]), 1)
        status, raw = self._request(
            "/api/v1/sessions/continue", {**body, "expected_head": "0" * 40},
            role="owner", bearer=True)
        self.assertEqual((status, json.loads(raw)["error"]), (409, "head_drift"))


class SessionRotateRouteTests(SessionWriteRouteBase):
    def test_rotate_replay_dedup_conflict_and_single_sse(self):
        info = self._create_session()
        body = self._rotate_body(info, rotation_id="rot-route-1")
        status, raw = self._request("/api/v1/sessions/rotate", body, role="owner", bearer=True)
        self.assertEqual(status, 200, raw)
        first = json.loads(raw)
        self.assertEqual((first["deduplicated"], first["stage"]), (False, "completed"))
        self.assertEqual(first["rotation_id"], "rot-route-1")
        old = load_session_ledger(self.ledger_path)["sessions"][info["session"]["session_id"]]
        self.assertEqual(old["status"], "superseded")
        self.assertEqual(len(list_task_turns(self.root)), 2)
        events = [item["event_type"] for item in self._events()]
        self.assertEqual(events.count("session_rotated"), 1)
        seq_before = self.server.coop_state["cursor_buffer"].latest_seq
        status, raw = self._request("/api/v1/sessions/rotate", body, role="owner", bearer=True)
        self.assertEqual(status, 200, raw)
        replay = json.loads(raw)
        self.assertEqual((replay["deduplicated"], replay["rotation_id"]),
                         (True, "rot-route-1"))
        self.assertEqual(self.server.coop_state["cursor_buffer"].latest_seq, seq_before)
        self.assertEqual(len(list_pending_rotation_intents(self.root)), 0)
        self.assertEqual(len(list_task_turns(self.root)), 2)
        conflict = {**body, "checkpoint_id": "cp-different"}
        status, raw = self._request("/api/v1/sessions/rotate", conflict, role="owner", bearer=True)
        self.assertEqual((status, json.loads(raw)["error"]),
                         (409, "rotation_intent_conflict"))

    def test_rotate_unproven_stop_proof_writes_zero_intent(self):
        info = self._create_session()
        create_task_turn(
            self.root, prompt="no launch record", mode="ask", turn_id="turn-no-proof",
            extra_fields={"session_id": info["session"]["session_id"],
                          "attempt_id": "att-unregistered",
                          "worktree_path": str(self.root), "lease_epoch": 7})
        body = self._rotate_body(info, rotation_id="rot-unproven")
        status, raw = self._request("/api/v1/sessions/rotate", body, role="owner", bearer=True)
        self.assertEqual((status, json.loads(raw)["error"]),
                         (409, "stop_proof_unproven"))
        self.assertIsNone(read_rotation_intent(self.root, "rot-unproven"))
        self.assertEqual(list_pending_rotation_intents(self.root), [])


class SessionRecoverRouteTests(SessionWriteRouteBase):
    def test_recover_replay_dedup_and_single_sse(self):
        info = self._create_session(linked_peer=True)
        aborted = self._abort_rotation(info, "rot-aborted")
        self.assertEqual(aborted["stage"], "aborted_conflict")
        body = {
            "project_id": "primary", "rotation_id": "rot-aborted",
            "expected_old_session_id": info["session"]["session_id"],
        }
        seq_before = self.server.coop_state["cursor_buffer"].latest_seq
        status, raw = self._request(
            "/api/v1/sessions/recover-rotation", body, role="owner", bearer=True)
        self.assertEqual(status, 200, raw)
        first = json.loads(raw)
        self.assertEqual((first["deduplicated"], first["recovered"],
                          first["old_session_status"]), (False, True, "resumable"))
        old = load_session_ledger(self.ledger_path)["sessions"][info["session"]["session_id"]]
        self.assertEqual(old["status"], "resumable")
        self.assertEqual(self.server.coop_state["cursor_buffer"].latest_seq, seq_before + 1)
        events = [item["event_type"] for item in self._events()]
        self.assertEqual(events.count("session_rotation_recovered"), 1)
        status, raw = self._request(
            "/api/v1/sessions/recover-rotation", body, role="owner", bearer=True)
        self.assertEqual(status, 200, raw)
        replay = json.loads(raw)
        self.assertEqual((replay["deduplicated"], replay["recovered"]), (True, True))
        self.assertEqual(self.server.coop_state["cursor_buffer"].latest_seq, seq_before + 1)
        self.assertEqual([item["event_type"] for item in self._events()].count(
            "session_rotation_recovered"), 1)

    def test_recover_mismatch_and_not_aborted_conflicts(self):
        info = self._create_session(linked_peer=True)
        self.assertEqual(self._abort_rotation(info, "rot-aborted")["stage"], "aborted_conflict")
        status, raw = self._request("/api/v1/sessions/recover-rotation", {
            "project_id": "primary", "rotation_id": "rot-aborted",
            "expected_old_session_id": "different-session",
        }, role="owner", bearer=True)
        self.assertEqual((status, json.loads(raw)["error"]),
                         (409, "old_session_mismatch"))
        second = self._create_session(session_id="sess-done", anchor_id="ea-done")
        status, raw = self._request(
            "/api/v1/sessions/rotate", self._rotate_body(second, "rot-completed"),
            role="owner", bearer=True)
        self.assertEqual(status, 200, raw)
        status, raw = self._request("/api/v1/sessions/recover-rotation", {
            "project_id": "primary", "rotation_id": "rot-completed",
        }, role="owner", bearer=True)
        self.assertEqual((status, json.loads(raw)["error"]),
                         (409, "rotation_not_aborted"))


class SessionOwnerUiContractTests(unittest.TestCase):
    def test_owner_rotation_ui_binds_real_write_routes(self):
        html = render_session_manager_pane_html()
        js = get_session_manager_client_js()
        for token in (
            "session-owner-rotation-actions", "session-continue-btn",
            "session-rotate-btn", "session-recover-btn",
            "session-rotation-decision-status", "rotation-decision",
        ):
            self.assertIn(token, html)
        for token in (
            "/api/v1/sessions/continue", "/api/v1/sessions/rotate",
            "/api/v1/sessions/recover-rotation", "isOwnerDetail",
            "deduplicated", "rotation_decision",
        ):
            self.assertIn(token, js)


if __name__ == "__main__":
    unittest.main()
