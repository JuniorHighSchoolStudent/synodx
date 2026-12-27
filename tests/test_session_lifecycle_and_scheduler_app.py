"""Tests for the read-only session lifecycle projector and scheduler app DTO."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from synodx.storage.analytics.dispatch_analytics import read_dispatch_telemetry_records, record_dispatch_telemetry
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn
from synodx.telemetry.watchdog.scheduler_executor_inspector import LEASE_STATES, SCHEDULER_APP_SCHEMA, build_scheduler_app_status
from synodx.telemetry.trace.session_lifecycle_projector import SESSION_LIFECYCLE_BUCKETS, SESSION_PROJECTION_SCHEMA, get_project_session_detail, list_project_sessions
from synodx.storage.ledgers.store_session_thread_ledger import SESSION_LEDGER_SCHEMA, save_session_ledger


def _session(session_id: str, project_id: str, **extra) -> dict:
    record = {
        "session_id": session_id,
        "project_id": project_id,
        "pool": "pool-a",
        "model": "model-a",
        "permission_set": "readonly",
        "revision": "rev-1",
        "registered_at": 100 + len(session_id),
    }
    record.update(extra)
    return record


def _message(message_id: str, from_id: str, to_id: str, project_id: str, body: str) -> dict:
    return {
        "message_id": message_id,
        "from_session_id": from_id,
        "to_session_id": to_id,
        "project_id": project_id,
        "body": body,
        "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        "created_at": 100,
        "ttl_seconds": 3600,
        "hops": 1,
        "expires_at": 999999999999,
        "status": "queued",
    }


def _write_ledger(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ledger = {
        "schema": SESSION_LEDGER_SCHEMA,
        "sessions": {
            "s-active": _session(
                "s-active", "p1", status="running", owner_actor_id="alice",
                authorized_actors=["bob"]),
            "s-paused": _session(
                "s-paused", "p1", status="handoff-ready", owner_actor_id="alice"),
            "s-closed": _session("s-closed", "p1", status="closed"),
            "s-weird": _session("s-weird", "p1", status="mystery"),
            "s-other": _session("s-other", "p2", status="running",
                                owner_actor_id="alice"),
        },
        "links": [],
        "messages": [
            _message("msg-1", "s-paused", "s-active", "p1", "SECRET_BODY_P1"),
            _message("msg-2", "s-other", "s-other", "p2", "SECRET_BODY_P2"),
        ],
        "intents": [],
        "policy": None,
    }
    save_session_ledger(path, ledger)


class SessionLifecycleProjectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "project-p1"
        self.root.mkdir()
        self.ledger = self.root / ".synodx" / "session-ledger.json"
        _write_ledger(self.ledger)
        create_task_turn(
            self.root, prompt="SECRET_PROMPT_P1", mode="ask", turn_id="turn-1",
            extra_fields={"session_id": "s-active", "project_id": "p1"}, now_ts=10)
        record_dispatch_telemetry(
            self.root, pool="pool-a", model="model-a", role="executor", ok=True,
            dispatch_id="turn-1", now_ts=100, project_id="p1")
        record_dispatch_telemetry(
            self.root, pool="pool-other", model="model-other", role="executor", ok=True,
            dispatch_id="other-1", now_ts=100, project_id="p2")

    def _list(self, **kwargs) -> dict:
        return list_project_sessions(
            self.root, project_id="p1", session_ledger_path=self.ledger, **kwargs)

    def _detail(self, session_id: str, **kwargs):
        return get_project_session_detail(
            self.root, project_id="p1", session_id=session_id,
            session_ledger_path=self.ledger, **kwargs)

    def test_list_filters_project_buckets_and_redacts_unauthorized(self):
        before = self.ledger.read_bytes()
        before_mtime = self.ledger.stat().st_mtime_ns
        result = self._list(actor_role="operator", actor_id="alice")
        self.assertEqual(result["schema"], SESSION_PROJECTION_SCHEMA)
        self.assertEqual(result["project_id"], "p1")
        ids = {row["session_id"] for row in result["sessions"]}
        self.assertEqual(ids, {"s-active", "s-paused", "s-closed", "s-weird"})
        self.assertNotIn("s-other", ids)
        buckets = {row["session_id"]: row["lifecycle_bucket"]
                   for row in result["sessions"]}
        self.assertEqual(buckets, {
            "s-active": "active", "s-paused": "resumable",
            "s-closed": "gc_candidate", "s-weird": "unknown",
        })
        self.assertEqual(set(result["bucket_counts"]), set(SESSION_LIFECYCLE_BUCKETS))
        for key in ("active", "resumable", "gc_candidate", "unknown"):
            self.assertEqual(result["bucket_counts"][key], 1)
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertEqual(self.ledger.stat().st_mtime_ns, before_mtime)
        unauthorized = self._list(actor_role="operator", actor_id="charlie")
        rows = {row["session_id"]: row for row in unauthorized["sessions"]}
        self.assertFalse(rows["s-active"]["authorized_for_content"])
        self.assertTrue(rows["s-active"]["content_redacted"])
        self.assertNotIn("pool", rows["s-active"])
        self.assertNotIn("model", rows["s-active"])
        self.assertTrue(rows["s-active"]["authorized_for_content"] is False)
        viewer = self._list(actor_role="viewer")
        self.assertTrue(all(not row["authorized_for_content"]
                            for row in viewer["sessions"]))
        self.assertNotIn("pool-a", json.dumps(viewer))

    def test_detail_is_opaque_cross_project_and_read_only(self):
        before = self.ledger.read_bytes()
        before_mtime = self.ledger.stat().st_mtime_ns
        self.assertIsNone(self._detail("s-other", actor_id="alice"))
        self.assertIsNone(self._detail("missing", actor_id="alice"))
        detail = self._detail("s-active", actor_role="operator", actor_id="alice")
        self.assertEqual(detail["schema"], SESSION_PROJECTION_SCHEMA)
        self.assertFalse(detail["content_redacted"])
        self.assertTrue(detail["authorized_for_content"])
        self.assertEqual(detail["lifecycle_bucket"], "active")
        self.assertEqual(detail["semantic_checkpoint"], {"status": "not_produced_yet"})
        self.assertEqual(detail["messages"][0]["body"], "SECRET_BODY_P1")
        self.assertEqual(detail["messages"][0]["status"], "queued")
        self.assertEqual(detail["linked_turns"][0]["prompt"], "SECRET_PROMPT_P1")
        self.assertEqual(detail["model_invocation_summary"]["attempts"], 1)
        self.assertEqual(detail["message_snapshot"], detail["messages"])
        authorized_bob = self._detail("s-active", actor_role="operator", actor_id="bob")
        self.assertFalse(authorized_bob["content_redacted"])
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertEqual(self.ledger.stat().st_mtime_ns, before_mtime)
        still = json.loads(self.ledger.read_text(encoding="utf-8"))
        message = next(item for item in still["messages"] if item["message_id"] == "msg-1")
        self.assertEqual(message["status"], "queued")

    def test_detail_redacts_viewer_and_unauthorized_content(self):
        for actor_role, actor_id in (("viewer", "alice"), ("operator", "charlie")):
            with self.subTest(actor_role=actor_role, actor_id=actor_id):
                detail = self._detail("s-active", actor_role=actor_role, actor_id=actor_id)
                self.assertTrue(detail["content_redacted"])
                self.assertFalse(detail["authorized_for_content"])
                rendered = json.dumps(detail)
                for secret in ("SECRET_BODY_P1", "SECRET_PROMPT_P1", "pool-a", "model-a"):
                    self.assertNotIn(secret, rendered)
                self.assertNotIn("by_pool", detail["model_invocation_summary"])
                self.assertNotIn("body", detail["messages"][0])
                self.assertEqual(detail["semantic_checkpoint"], {"status": "not_produced_yet"})

    def test_read_dispatch_telemetry_records_filters_and_diagnostics(self):
        path = self.root / ".synodx" / "dispatch-telemetry.jsonl"
        self.assertTrue(path.is_file())
        with path.open("a", encoding="utf-8") as handle:
            handle.write("{bad-json\n")
            handle.write(json.dumps({"pool": "p", "model": "m", "role": "r",
                                     "ok": True, "ts": 1}) + "\n")
        before = path.read_bytes()
        snapshot = read_dispatch_telemetry_records(self.root, project_id="p1")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(len(snapshot["records"]), 2)
        self.assertEqual(snapshot["diagnostics"]["corrupt"], 1)
        self.assertEqual(snapshot["diagnostics"]["unlinked"], 1)
        self.assertEqual(snapshot["records"][0]["project_id"], "p1")
        self.assertTrue(snapshot["records"][1]["unlinked"])
        self.assertTrue(all(record.get("project_id") != "p2"
                            for record in snapshot["records"]))


class SchedulerAppStatusTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.config = {
            "project_id": "sched-proj",
            "scheduler_routing": {
                "default_route": "direct_turn",
                "default_preferred_pool": "pool-secret",
                "allow_auto_failover": False,
                "max_concurrent_projects": 3,
            },
            "pool_preferred_models": {"pool-secret": ["model-secret"]},
            "role_model_bindings": {"SCHEDULER": "profile:pool-secret:model-secret"},
        }

    def test_four_facts_lease_states_and_role_binding(self):
        status = build_scheduler_app_status(
            self.root, self.config,
            hub_status={"running": True, "project_mode": "active",
                        "active_turn_id": "turn-1", "queued_turns": 2},
            lease_info={"enabled": True, "state": "active_verified",
                        "owner_pid": 123, "claim_id": "claim-1",
                        "child_processes": [{"pid": 9}]})
        self.assertEqual(status["schema"], SCHEDULER_APP_SCHEMA)
        self.assertEqual(status["scheduler_hub"], {
            "running": True, "project_mode": "active",
            "active_turn_id": "turn-1", "queued_turns": 2,
            "in_flight_attempts": 0})
        self.assertEqual(status["effective_routing"]["default_preferred_pool"], "pool-secret")
        self.assertEqual(status["effective_routing"]["pool_preferred_models"],
                         {"pool-secret": ["model-secret"]})
        self.assertIs(status["effective_routing"]["allow_auto_failover"], False)
        self.assertEqual(status["effective_routing"]["max_concurrent_projects"], 3)
        self.assertEqual(status["lease"]["state"], "active_verified")
        self.assertTrue(status["lease"]["enabled"])
        binding = status["scheduler_role_binding"]
        self.assertEqual(binding, {
            "configured": True, "runtime_consumed": False,
            "status_label": "仅配置保存 · 运行时未接入",
            "bound_value": "profile:pool-secret:model-secret"})
        for state in LEASE_STATES:
            if state == "disabled":
                continue
            with self.subTest(state=state):
                info = {"enabled": True, "state": state}
                out = build_scheduler_app_status(
                    self.root, {}, hub_status=None, lease_info=info)
                self.assertEqual(out["lease"]["state"], state)
                self.assertIn(out["lease"]["state"], LEASE_STATES)
        disabled = build_scheduler_app_status(self.root, {}, lease_info=None)
        self.assertEqual(disabled["lease"], {"state": "disabled", "enabled": False})
        self.assertEqual(disabled["scheduler_hub"]["project_mode"], "unknown")
        self.assertFalse(disabled["scheduler_hub"]["running"])
        disabled2 = build_scheduler_app_status(
            self.root, {}, lease_info={"enabled": False, "state": "active_verified"})
        self.assertEqual(disabled2["lease"], {"state": "disabled", "enabled": False})
        absent = build_scheduler_app_status(self.root, {})
        self.assertEqual(absent["scheduler_role_binding"], {
            "configured": False, "runtime_consumed": False,
            "status_label": "未配置", "bound_value": None})

    def test_nonzero_queued_and_in_flight_attempts_pass_through(self):
        status = build_scheduler_app_status(
            self.root, self.config,
            hub_status={"running": True, "project_mode": "observe",
                        "active_turn_id": "turn-9", "queued_turns": 4,
                        "in_flight_attempts": 7})
        self.assertEqual(status["scheduler_hub"], {
            "running": True, "project_mode": "observe",
            "active_turn_id": "turn-9", "queued_turns": 4,
            "in_flight_attempts": 7})
        filtered = build_scheduler_app_status(
            self.root, self.config,
            hub_status={"running": True, "project_mode": "observe",
                        "queued_turns": -3, "in_flight_attempts": "5"})
        self.assertEqual(filtered["scheduler_hub"]["queued_turns"], 0)
        self.assertEqual(filtered["scheduler_hub"]["in_flight_attempts"], 0)

    def test_viewer_redaction_strips_private_fields_and_executor_details(self):
        status = build_scheduler_app_status(
            self.root, self.config,
            hub_status={"running": True, "project_mode": "paused"},
            lease_info={"enabled": True, "state": "active_verified",
                        "owner_pid": 123, "claim_id": "claim-1",
                        "child_processes": [{"pid": 9}], "lease_expires_at": 999},
            actor_role="viewer")
        self.assertTrue(status["viewer_redacted"])
        lease = status["lease"]
        for secret_key in ("owner_pid", "claim_id", "child_processes"):
            self.assertNotIn(secret_key, lease)
        self.assertEqual(lease["state"], "active_verified")
        routing = status["effective_routing"]
        self.assertNotIn("default_preferred_pool", routing)
        self.assertNotIn("pool_preferred_models", routing)
        self.assertIsNone(status["scheduler_role_binding"]["bound_value"])
        inspection = status["executor_inspection"]
        for detail_key in ("executors", "available_pools", "unready_pools", "blocked_pools"):
            self.assertNotIn(detail_key, inspection)
        rendered = json.dumps(status)
        for secret in ("pool-secret", "model-secret", "claim-1", "owner_pid"):
            self.assertNotIn(secret, rendered)


if __name__ == "__main__":
    unittest.main()
