"""WP-C3B1: real Store checkpoint projection and unified viewer redaction tests."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from synodx.interfaces.dashboard import dashboard_snapshot_service as snapshot_service
from synodx.interfaces.dashboard import dashboard_mobile_routes
from synodx.interfaces.dashboard.dashboard_turn_routes import handle_turn_get
from synodx.interfaces.governance.arch_layer_catalog import OUTER_INTERFACE_MODULES, audit_architecture_catalog_and_imports
from synodx.interfaces.dashboard.dashboard_server import _DashboardHandler, make_dashboard_server
from synodx.interfaces.dashboard.dashboard_viewer_redaction import redact_cost_summary_for_viewer, redact_gc_health_for_viewer, redact_pool_quotas_for_viewer, redact_public_prior_for_viewer, redact_roster_drift_alerts_for_viewer, redact_runtime_lifecycle_for_viewer, redact_snapshot_for_viewer, redact_sse_envelope_for_viewer, redact_summary_for_viewer, redact_token_summary_for_viewer, redact_turns_payload_for_viewer
from synodx.interfaces.dashboard.dashboard_simple_mode import build_simple_mode_projection
from synodx.telemetry.watchdog.watchdog_runtime_telemetry import _in_scope, read_dev_execution_telemetry, record_watched_finish, record_watched_start
from synodx.orchestration.mobile.mobile_task_turn_approval import deterministic_turn_id
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn
from synodx.telemetry.trace.session_lifecycle_projector import get_project_session_detail
from synodx.storage.store.store import Store
from synodx.storage.ledgers.store_semantic_checkpoints import freeze_execution_anchor, record_semantic_checkpoint
from synodx.storage.ledgers.store_session_thread_ledger import SESSION_LEDGER_SCHEMA, save_session_ledger

ROOT = Path(__file__).resolve().parent.parent
SESSION_TOKEN = "slice-c-session-token"
PROJECT_ID = "primary"
VIEWER_FORBIDDEN = (
    "1.234567", "7.654321", "12.345678", "2345.67", "12345.67",
    "account-sentinel", "pool-sentinel-policy", "pool-quota-sentinel",
    "pool-sentinel-http", "pool-sentinel-drift", "pool-sentinel-skip",
    "pool-sentinel-session", "pool-sentinel-config", "pool-sentinel-routing",
    "pool-sentinel-rot", "pool-sentinel-checkpoint", "pool-sentinel-scan",
    "pool-approved-sentinel", "pool-preferred-sentinel", "pool-frozen-sentinel",
    "pool-sse-sentinel", "pool-sse-nested",
    "model-sentinel-http", "model-sentinel-config", "model-sentinel-session",
    "model-sentinel-skip", "model-sentinel-drift", "model-sentinel-session-pricing",
    "model-approved-sentinel", "model-preferred-sentinel", "model-frozen-sentinel",
    "model-sentinel-scan", "model-sse-sentinel", "model-sse-nested",
    "TURN-PROMPT-SENTINEL", "PROMPT-SSE-SENTINEL", "REPLY-SENTINEL",
    "STDOUT-SENTINEL", "STDERR-SENTINEL", "SECRET_SESSION_BODY_SENTINEL",
    "SECRET_PLUGIN_CONFIG_SENTINEL", "CHECKPOINT-HEAD-SENTINEL",
    "OPEN-GAP-PROSE-SENTINEL", "OPEN-FINDING-PROSE-SENTINEL",
    "NEXT-ACTION-PROSE-SENTINEL", "criterion-prose-sentinel",
    "context-limit-sentinel", "compensation-sentinel", "rotation-meta-sentinel",
    "rot-sentinel-1", "s-prev-sentinel", "account-delta-sentinel",
    "pool-low-delta-sentinel", "exact-model-delta-sentinel",
    "fam-delta-sentinel", "PROJECT-SNAPSHOT-SENTINEL",
    "ROADMAP-ERROR-SENTINEL",
    "token-exact-99887766",
    "prior-version-sentinel-wp-a2", "prior-url-sentinel-wp-a2",
    "prior-sha-sentinel-wp-a2", "comparison-sentinel-wp-a2",
    "resumable-path-sentinel-wp-a2", "policy-path-sentinel-wp-a2",
    "lifecycle-root-sentinel-wp-a2",
    # AN-INT-R1-001: mobile turn SSE identity must not reach viewers.
    "selected-pool-sse-sentinel", "selected-model-sse-sentinel",
    "worktree-sse-sentinel", "attempt-telemetry-sse-sentinel",
    "selected-profile-sse-sentinel",
)


class _StopWriter:
    def __init__(self):
        self.chunks = []

    def write(self, data):
        self.chunks.append(bytes(data))
        return len(data)

    def flush(self):
        raise OSError("stop")


class _FakePumpHandler:
    def __init__(self, server):
        self.server = server
        self.wfile = _StopWriter()


class DashboardSliceCRedactionTests(unittest.TestCase):
    def setUp(self):
        self._env_saved = {}
        for key in ("SYNODX_WATCHDOG_TELEMETRY_PATH", "SYNODX_NO_BROWSER"):
            self._env_saved[key] = os.environ.get(key)
        self.temp = tempfile.TemporaryDirectory(prefix="slice-c-redaction-")
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self._restore_env)
        self.base = Path(self.temp.name)
        self.root = self.base / "primary"
        self.root.mkdir()
        (self.root / "coordination").mkdir()
        os.environ["SYNODX_WATCHDOG_TELEMETRY_PATH"] = str(self.base / "watchdog.json")
        os.environ["SYNODX_NO_BROWSER"] = "1"
        self.global_path = self.base / "global-config.json"
        self.project_config = self.root / "coordination" / "project-config.json"
        self.registry = self.base / "registry.json"
        self.device_ledger = self.base / "paired-devices.json"
        self._prepare_configs()
        self._prepare_cost_and_telemetry()
        self._prepare_session_ledger()
        self._prepare_semantic_store()
        self.server = None
        self.thread = None
        self._start_server_and_pair()
        self._seed_turns()
        self._seed_cursor_events()

    def _restore_env(self):
        for key, value in self._env_saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def tearDown(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)

    def _prepare_configs(self):
        global_doc = {
            "schema": "user-global-config/1",
            "pool_gates": {"pool-sentinel-policy": True},
            "allowed_import_roots": [],
            "allowed_remote_hosts": [],
            "runtime_gc_policy": {"enabled": False},
        }
        self.global_path.write_text(json.dumps(global_doc), encoding="utf-8")
        project_doc = {
            "schema": "project-coop-config/1",
            "project_id": PROJECT_ID,
            "mode": "active",
            "quorum_min_reviewers": 2,
            "quorum_min_supervisors": 1,
            "pool_gates": {"pool-sentinel-policy": True},
            "pool_usage_weights": {"pool-sentinel-policy": 1.5},
            "pool_preferred_models": {
                "pool-sentinel-config": ["model-sentinel-config"],
            },
            "model_credit_multipliers": {"model-sentinel-config": 2.75},
            "scheduler_routing": {
                "default_route": "direct_turn",
                "default_preferred_pool": "pool-sentinel-routing",
                "allow_auto_failover": True,
                "max_concurrent_projects": 2,
            },
            "enabled_plugins": ["project_spec.trellis"],
            "plugin_configs": {
                "project_spec.trellis": {"note": "SECRET_PLUGIN_CONFIG_SENTINEL"},
            },
        }
        self.project_config.write_text(json.dumps(project_doc), encoding="utf-8")
        trellis = self.root / ".trellis" / "spec"
        trellis.mkdir(parents=True)
        (trellis / "guide.md").write_text("# spec\n", encoding="utf-8")

    def _prepare_cost_and_telemetry(self):
        runtime = self.root / ".synodx"
        runtime.mkdir(parents=True, exist_ok=True)
        policy = {
            "schema": "cost-quota-policy/1",
            "model_pricing_table": {
                "model-sentinel-session-pricing": {
                    "input_per_1m_usd": 1.234567,
                    "output_per_1m_usd": 7.654321,
                },
            },
            "pool_quota_policies": {
                "pool-quota-sentinel": {
                    "period_limit": 12345.67,
                    "period_unit": "usd",
                    "reserve_flagship_threshold": 0.25,
                    "account_id": "account-sentinel",
                },
            },
        }
        (runtime / "cost-quota-policy.json").write_text(
            json.dumps(policy), encoding="utf-8")
        ledger = {
            "schema": "cost-quota-ledger/1",
            "records": {},
            "buckets": {
                "pool-quota-sentinel": {
                    "account-sentinel": {
                        "2026-12": {"consumed": 2345.67, "count": 3, "reset_at": None},
                    },
                },
            },
        }
        (runtime / "cost-quota-ledger.json").write_text(
            json.dumps(ledger), encoding="utf-8")
        alert = {
            "code": "preferred_roster_underutilized",
            "pool": "pool-sentinel-drift",
            "model": "model-sentinel-drift",
            "declared_by": "owner",
            "window_dispatches": 2,
            "reasons": ["quota_low"],
            "recommended_action": "inspect-rotation-meta-sentinel",
        }
        now = int(time.time())
        records = []
        for index, cost in enumerate((12.345678, 7.654322)):
            records.append({
                "schema": "dispatch-telemetry-record/1",
                "ts": now - 20 + index,
                "dispatch_id": "dispatch-sentinel-" + str(index),
                "pool": "pool-sentinel-http",
                "model": "model-sentinel-http",
                "model_id": "model-sentinel-http",
                "role": "EXEC-E2",
                "ok": True,
                "duration_ms": 12 + index,
                "credit_multiplier": 2.75,
                "usage_source": "runtime_reported",
                "cost_estimate": {
                    "schema": "cost-estimate/1",
                    "usage_source": "runtime_reported",
                    "cost_source": "pricing_table",
                    "cost_usd": cost,
                },
                "token_usage": {
                    "usage_source": "runtime_reported",
                    "input_tokens": 1111 + index,
                    "output_tokens": 2222 + index,
                },
                "scheduling_decision": {
                    "selected": True,
                    "pool": "pool-sentinel-http",
                    "model": "model-sentinel-http",
                    "skipped_preferred_models": [{
                        "pool": "pool-sentinel-skip",
                        "model": "model-sentinel-skip",
                    }],
                    "roster_drift_alerts": [alert],
                },
            })
        text = "\n".join(json.dumps(item) for item in records) + "\n"
        (runtime / "dispatch-telemetry.jsonl").write_text(text, encoding="utf-8")

    def _prepare_session_ledger(self):
        ledger_path = self.root / ".synodx" / "session-ledger.json"
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        body = "SECRET_SESSION_BODY_SENTINEL"
        ledger = {
            "schema": SESSION_LEDGER_SCHEMA,
            "sessions": {
                "s-active": {
                    "session_id": "s-active",
                    "project_id": PROJECT_ID,
                    "pool": "pool-sentinel-session",
                    "model": "model-sentinel-session",
                    "permission_set": "readonly",
                    "revision": "rev-1",
                    "registered_at": 100,
                    "status": "running",
                    "owner_actor_id": "owner-1",
                    "authorized_actors": ["operator-1"],
                    "supersedes_session_id": "s-prev-sentinel",
                    "rotation_id": "rot-sentinel-1",
                    "rotation_meta": {
                        "reason": "context-limit-sentinel",
                        "pool": "pool-sentinel-rot",
                        "model": "model-sentinel-session",
                    },
                    "compensation_reason": "compensation-sentinel",
                },
            },
            "links": [],
            "messages": [{
                "message_id": "msg-1",
                "from_session_id": "s-active",
                "to_session_id": "s-active",
                "project_id": PROJECT_ID,
                "body": body,
                "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                "created_at": 100,
                "ttl_seconds": 3600,
                "hops": 1,
                "expires_at": 9999999999,
                "status": "queued",
            }],
            "intents": [],
            "policy": None,
        }
        save_session_ledger(ledger_path, ledger)

    def _prepare_semantic_store(self):
        anchor = freeze_execution_anchor(self.root, {
            "schema": "execution-anchor/1",
            "anchor_id": "anchor-sentinel-1",
            "project_id": PROJECT_ID,
            "plan_id": "plan-sentinel-1",
            "plan_sha256": "a" * 64,
            "base_commit": "b" * 40,
            "goal_digest": "goal-sentinel",
            "plan_anchor_digest": "d" * 64,
            "plan_receipt_digest": "e" * 64,
            "write_set": ["synodx/telemetry/trace/session_lifecycle_projector.py"],
            "execution_roster_intent": {
                "declared_by": "owner",
                "preferred_profiles": ["pool-sentinel-checkpoint/model-sentinel-http"],
                "cost_preference": "low",
                "notes": "checkpoint-roster-prose-sentinel",
            },
            "superseded_by": None,
        })
        record_semantic_checkpoint(self.root, {
            "checkpoint_id": "cp-sentinel-1",
            "anchor_id": anchor["anchor_id"],
            "execution_anchor_digest": anchor["execution_anchor_digest"],
            "session_id": "s-active",
            "workspace_head": "CHECKPOINT-HEAD-SENTINEL",
            "verified_at": 1000,
            "satisfied_criteria": [{
                "criterion": "criterion-prose-sentinel",
                "evidence_ref": "run-sentinel",
            }],
            "open_gaps": ["OPEN-GAP-PROSE-SENTINEL"],
            "open_findings": ["OPEN-FINDING-PROSE-SENTINEL"],
            "failed_fingerprints": [],
            "next_recommended_action": "NEXT-ACTION-PROSE-SENTINEL",
            "roster_utilization": {"pool-sentinel-checkpoint": 1},
            "supersedes_checkpoint_id": None,
        })

    def _start_server_and_pair(self):
        self.server, _token = make_dashboard_server(
            self.root, port=0, global_config_path=self.global_path,
            project_config_path=self.project_config, session_token=SESSION_TOKEN,
            registry_path=self.registry, device_ledger_path=self.device_ledger,
            enable_device_pairing=True, secure_transport=True)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = "http://127.0.0.1:%s" % self.server.server_port
        self.devices = {}
        for role in ("owner", "viewer"):
            status, raw, _headers = self._request(
                "/api/v1/pair/challenge", {"role": role, "ttl_sec": 60}, token=SESSION_TOKEN)
            self.assertEqual(status, 200, raw)
            challenge = json.loads(raw)
            status, raw, _headers = self._request("/api/v1/pair/complete", {
                "challenge_id": challenge["challenge_id"],
                "one_time_code": challenge["one_time_code"],
                "device_label": role,
            })
            self.assertEqual(status, 200, raw)
            self.devices[role] = json.loads(raw)

    def _seed_turns(self):
        owner_id = self.devices["owner"]["device_id"]
        viewer_id = self.devices["viewer"]["device_id"]
        create_task_turn(
            self.root, prompt="TURN-PROMPT-SENTINEL", mode="ask",
            actor_id=owner_id, preferred_pool="pool-preferred-sentinel",
            frozen_pool="pool-frozen-sentinel",
            frozen_model_id="model-sentinel-frozen",
            turn_id="turn-await-sentinel", initial_status="awaiting_approval",
            now_ts=100, extra_fields={
                "project_id": PROJECT_ID,
                "session_id": "s-active",
                "approved_pool": "pool-approved-sentinel",
                "approved_model": "model-approved-sentinel",
                "reply_text": "REPLY-SENTINEL",
                "stdout": "STDOUT-SENTINEL",
                "stderr": "STDERR-SENTINEL",
                "token_usage": {"input_tokens": 1111, "output_tokens": 2222},
                "cost_estimate": {"cost_usd": 12.345678},
                "skipped_preferred_models": [{
                    "pool": "pool-sentinel-skip",
                    "model": "model-sentinel-skip",
                }],
                "roster_drift_alerts": [{
                    "pool": "pool-sentinel-drift",
                    "model": "model-sentinel-drift",
                }],
                "scheduling_decision": {
                    "pool": "pool-sentinel-http",
                    "model": "model-sentinel-http",
                },
            })
        owner_tid = deterministic_turn_id(PROJECT_ID, owner_id, "owner-key-1")
        create_task_turn(
            self.root, prompt="TURN-PROMPT-SENTINEL", mode="ask",
            actor_id=owner_id, turn_id=owner_tid, now_ts=101,
            extra_fields={
                "project_id": PROJECT_ID,
                "created_actor_id": owner_id,
                "idempotency_key": "owner-key-1",
                "approved_pool": "pool-approved-sentinel",
                "approved_model": "model-approved-sentinel",
            })
        viewer_tid = deterministic_turn_id(PROJECT_ID, viewer_id, "viewer-key-1")
        create_task_turn(
            self.root, prompt="TURN-PROMPT-SENTINEL", mode="ask",
            actor_id=viewer_id, turn_id=viewer_tid, now_ts=102,
            extra_fields={
                "project_id": PROJECT_ID,
                "created_actor_id": viewer_id,
                "idempotency_key": "viewer-key-1",
                "approved_pool": "pool-approved-sentinel",
                "approved_model": "model-approved-sentinel",
                "reply_text": "REPLY-SENTINEL",
            })
        create_task_turn(
            self.root, prompt="TURN-PROMPT-SENTINEL", mode="ask",
            actor_id="", turn_id="turn-blank-actor", now_ts=103,
            extra_fields={
                "project_id": PROJECT_ID,
                "created_actor_id": "",
                "idempotency_key": "blank-key",
            })

    def _seed_cursor_events(self):
        buf = self.server.coop_state["cursor_buffer"]
        self.env1 = buf.append_event("turn_queued", {
            "turn_id": "turn-sse-1",
            "pool": "pool-sse-sentinel",
            "model": "model-sse-sentinel",
            "prompt": "PROMPT-SSE-SENTINEL",
            "safe_field": "keep-me",
            "account_id": "account-delta-sentinel",
            "quota_exhausted": True,
            "quota_low_pools": ["pool-low-delta-sentinel"],
            "exact_model_id": "exact-model-delta-sentinel",
            "origin_family": "fam-delta-sentinel",
            "selected_pool": "selected-pool-sse-sentinel",
            "selected_model": "selected-model-sse-sentinel",
            "worktree_path": "worktree-sse-sentinel",
            "selected_profile_id": "selected-profile-sse-sentinel",
            "attempt_telemetry": [{"pool": "attempt-telemetry-sse-sentinel"}],
            "scheduling_decision": {
                "pool": "pool-sse-nested",
                "model": "model-sse-nested",
                "skipped_preferred_models": [{
                    "pool": "pool-sentinel-skip",
                    "model": "model-sentinel-skip",
                }],
            },
        }, state_revision="1")
        self.env2 = buf.append_event("turn_finished", {
            "turn_id": "turn-sse-2",
            "stdout": "STDOUT-SENTINEL",
            "stderr": "STDERR-SENTINEL",
            "approved_pool": "pool-approved-sentinel",
            "approved_model": "model-approved-sentinel",
            "cost_usd": 12.345678,
            "token_usage": {"input_tokens": 1111},
            "safe_count": 2,
            "account_id": "account-delta-sentinel",
            "quota_exhausted": True,
            "quota_low_pools": ["pool-low-delta-sentinel"],
            "exact_model_id": "exact-model-delta-sentinel",
            "origin_family": "fam-delta-sentinel",
        }, state_revision="2")

    def _request(self, path, body=None, *, token=None, bearer=None, method=None):
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["X-Synodx-Session-Token"] = token
        if bearer is not None:
            headers["Authorization"] = "Bearer " + bearer
        if method is None:
            method = "POST" if data is not None else "GET"
        request = Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=20) as response:
                return response.status, response.read().decode("utf-8"), dict(response.headers)
        except HTTPError as error:
            return error.code, error.read().decode("utf-8"), dict(error.headers)

    def _get(self, path, role=None, *, token=None):
        bearer = self.devices[role]["device_token"] if role is not None else None
        return self._request(path, token=token, bearer=bearer)

    def _assert_viewer_clean(self, raw, context):
        for secret in VIEWER_FORBIDDEN:
            self.assertNotIn(secret, raw, (context, secret))

    def _parse_sse(self, raw):
        blocks = [part for part in raw.strip().split("\n\n") if part.strip()]
        parsed = []
        for block in blocks:
            lines = block.splitlines()
            event = next((line[7:] for line in lines if line.startswith("event: ")), "")
            data = "\n".join(
                line[6:] for line in lines if line.startswith("data: "))
            parsed.append((event, json.loads(data) if data else None))
        return parsed

    def _assert_owner_snapshot_and_analytics(self):
        owner = self.devices["owner"]["device_token"]
        status, raw, headers = self._get("/api/v1/snapshot", "owner")
        self.assertEqual(status, 200, raw)
        snapshot = json.loads(raw)
        self.assertEqual(len(snapshot["snapshot_revision_digest"]), 64)
        self.assertEqual(snapshot["cost_summary"]["known_cost_usd"], 20.0)
        self.assertEqual(
            snapshot["pool_quotas"]["pools"]["pool-quota-sentinel"]["consumed"],
            2345.67)
        self.assertIn("pool-sentinel-policy", raw)
        self.assertIn("model-sentinel-config", raw)
        self.assertIn("pool-sentinel-drift", raw)
        self.assertFalse(snapshot.get("redacted"))
        status, summary_raw, _ = self._get("/api/v1/control-center/summary", "owner")
        self.assertEqual(status, 200, summary_raw)
        summary = json.loads(summary_raw)
        self.assertEqual(summary["cost_summary"]["known_cost_usd"], 20.0)
        self.assertEqual(summary["effective_config"]["quorum_min_reviewers"], 2)
        self.assertIn("pool_preferred_models", summary["effective_config"])
        self.assertIn("pool-sentinel-config", summary_raw)
        self.assertIn("model-sentinel-config", summary_raw)
        self.assertIn("provenance", summary)
        status, analytics_raw, _ = self._get(
            "/api/v1/control-center/analytics", "owner")
        self.assertEqual(status, 200, analytics_raw)
        analytics = json.loads(analytics_raw)
        self.assertEqual(analytics["cost_summary"]["known_cost_usd"], 20.0)
        self.assertIn("pool-sentinel-http", analytics_raw)
        self.assertIn("model-sentinel-http", analytics_raw)
        self.assertTrue(analytics["by_pool"])
        self.assertTrue(analytics["by_model"])
        return owner, headers["ETag"]

    def _assert_viewer_snapshot_and_sse(self, owner_etag):
        status, raw, headers = self._get("/api/v1/snapshot", "viewer")
        self.assertEqual(status, 200, raw)
        snapshot = json.loads(raw)
        self.assertIs(snapshot["viewer"], True)
        self.assertIs(snapshot["redacted"], True)
        self.assertNotEqual(headers.get("ETag"), owner_etag)
        self.assertNotIn("candidates", snapshot)
        self.assertNotIn("project_snapshot", snapshot)
        self.assertNotIn("roadmap_error", snapshot)
        self.assertEqual(
            set(snapshot["config_view"]),
            {"project_sha256", "global_sha256", "effective"})
        self.assertEqual(
            set(snapshot["config_view"]["effective"]), {"project_id", "mode"})
        self.assertIsInstance(snapshot["pools"], dict)
        self.assertEqual(snapshot["active_cooldowns"], [])
        self.assertIs(snapshot["cost_summary"]["redacted"], True)
        self.assertNotIn("known_cost_usd", snapshot["cost_summary"])
        self.assertIs(snapshot["pool_quotas"]["redacted"], True)
        self.assertIs(snapshot["roster_drift_alerts"]["redacted"], True)
        self.assertIs(snapshot["token_summary"]["redacted"], True)
        self.assertNotIn("tokens", snapshot["token_summary"])
        self.assertIs(snapshot["public_prior"]["redacted"], True)
        self.assertEqual(set(snapshot["public_prior"]),
                         {"status", "loaded", "entry_count", "redacted"})
        self.assertIs(snapshot["gc_health"]["redacted"], True)
        self.assertEqual(snapshot["gc_health"]["resumable_items"], [])
        self.assertIs(snapshot["runtime_lifecycle"]["redacted"], True)
        self.assertEqual(snapshot["runtime_lifecycle"]["resumable_items"], [])
        self.assertEqual(snapshot["runtime_lifecycle"]["resumable_preview"], [])
        self._assert_viewer_clean(raw, "snapshot")
        status, raw, _ = self._get("/api/v1/events?once=1", "viewer")
        self.assertEqual(status, 200, raw)
        self._assert_viewer_clean(raw, "legacy-sse")
        events = self._parse_sse(raw)
        self.assertEqual(events[0][0], "snapshot")
        self.assertIs(events[0][1]["redacted"], True)
        status, raw, _ = self._get("/api/v1/events?cursor=1&once=1", "viewer")
        self.assertEqual(status, 200, raw)
        self._assert_viewer_clean(raw, "initial-sse")
        self.assertEqual(self._parse_sse(raw)[0][0], "snapshot")
        cursor = self.env1["cursor_id"]
        status, raw, _ = self._get(
            "/api/v1/events?since_cursor=" + cursor + "&once=1", "viewer")
        self.assertEqual(status, 200, raw)
        self._assert_viewer_clean(raw, "delta-replay")
        replay = self._parse_sse(raw)
        self.assertTrue(replay)
        self.assertTrue(all(event == "delta" for event, _ in replay))
        self.assertTrue(all(data["payload"]["redacted"] is True
                            for _, data in replay))
        forbidden_delta_keys = {
            "account_id", "quota_exhausted", "quota_low_pools",
            "exact_model_id", "origin_family",
        }
        for _, data in replay:
            self.assertFalse(
                forbidden_delta_keys & set(data["payload"]))
        status, owner_raw, _ = self._get(
            "/api/v1/events?since_cursor=" + cursor + "&once=1", "owner")
        self.assertEqual(status, 200, owner_raw)
        self.assertIn("pool-approved-sentinel", owner_raw)
        self.assertIn("account-delta-sentinel", owner_raw)
        status, raw, _ = self._get(
            "/api/v1/events?since_cursor=malformed&once=1", "viewer")
        self.assertEqual(status, 200, raw)
        self._assert_viewer_clean(raw, "resync-required")
        resync = self._parse_sse(raw)
        self.assertEqual(resync[0][0], "resync_required")
        self.assertIs(resync[0][1]["snapshot"]["redacted"], True)
        fake = _FakePumpHandler(self.server)
        snapshot_service._pump_cursor(fake, 0, viewer=True)
        pumped = b"".join(fake.wfile.chunks).decode("utf-8")
        self.assertIn("event: delta", pumped)
        self._assert_viewer_clean(pumped, "pump-cursor")

    def _assert_viewer_control_center_and_plugins(self):
        status, raw, _ = self._get("/api/v1/control-center/summary", "viewer")
        self.assertEqual(status, 200, raw)
        summary = json.loads(raw)
        self.assertIs(summary["viewer"], True)
        self.assertIs(summary["redacted"], True)
        self.assertEqual(
            set(summary["effective_config"]),
            {"project_id", "mode", "quorum_min_reviewers", "quorum_min_supervisors",
             "advisory_seats_enabled", "advisory_seat_count",
             "audit_quorum_shortage_strategy", "plan_cross_review_mode"})
        self.assertEqual(
            set(summary["discovery"]), {"pool_count", "model_count", "scanned_at"})
        self.assertGreaterEqual(summary["discovery"]["pool_count"], 1)
        self.assertGreaterEqual(summary["discovery"]["model_count"], 1)
        self.assertTrue(summary["discovery"]["scanned_at"])
        self.assertEqual(summary["active_cooldowns"], [])
        self.assertIn("active_cooldown_count", summary)
        self.assertNotIn("provenance", summary)
        self.assertNotIn("quick_connect_urls", summary)
        self.assertEqual(
            summary["cost_summary"],
            {"cost_source": "pricing_table", "usage_source": "runtime_reported",
             "cost_coverage_bucket": "full", "has_known_cost": True,
             "total_count": 2, "redacted": True})
        self.assertEqual(
            summary["pool_quotas"],
            {"status": "ok", "pool_count": 1, "low_count": 0,
             "exhausted_count": 0, "redacted": True})
        self.assertEqual(
            summary["roster_drift_alerts"],
            {"alert_count": 1, "has_drift_alert": True, "redacted": True})
        self._assert_viewer_clean(raw, "control-center-summary")
        status, raw, _ = self._get("/api/v1/control-center/analytics", "viewer")
        self.assertEqual(status, 200, raw)
        analytics = json.loads(raw)
        self.assertEqual(analytics["by_pool"], [])
        self.assertEqual(analytics["by_model"], [])
        self.assertEqual(analytics["active_cooldowns"], [])
        self.assertNotIn("total_credit_units", json.dumps(analytics))
        self.assertNotIn("avg_credit_multiplier", json.dumps(analytics))
        self.assertEqual(
            analytics["recommendations"]["weight_hint_count"], 1)
        self.assertEqual(analytics["recommendations"]["cooldown_candidate_count"], 0)
        self._assert_viewer_clean(raw, "control-center-analytics")
        status, raw, _ = self._get("/api/v1/plugins", "viewer")
        self.assertEqual(status, 200, raw)
        plugins = json.loads(raw)
        self.assertIs(plugins["viewer"], True)
        self.assertIs(plugins["redacted"], True)
        self.assertEqual(plugins["cost_summary"], summary["cost_summary"])
        self.assertEqual(plugins["pool_quotas"], summary["pool_quotas"])
        self.assertEqual(plugins["token_summary"], summary["token_summary"])
        self.assertEqual(plugins["public_prior"], summary["public_prior"])
        self.assertIs(plugins["gc_health"]["redacted"], True)
        self.assertEqual(plugins["gc_health"]["resumable_items"], [])
        self.assertNotIn("runtime_lifecycle", plugins)
        self._assert_viewer_clean(raw, "plugins-viewer")
        status, raw, _ = self._get("/api/v1/plugins", "owner")
        self.assertEqual(status, 200, raw)
        owner_plugins = json.loads(raw)
        self.assertEqual(owner_plugins["cost_summary"]["known_cost_usd"], 20.0)
        self.assertEqual(
            owner_plugins["pool_quotas"]["pools"]["pool-quota-sentinel"]["period_limit"],
            12345.67)
        self.assertEqual(len(owner_plugins["roster_drift_alerts"]), 1)
        self.assertEqual(
            owner_plugins["cost_quota_policy_source"], "project_runtime")
        self.assertTrue(owner_plugins["cost_quota_policy_digest"])

    def _assert_sessions_and_turns(self):
        status, raw, _ = self._get("/api/v1/sessions/s-active", "owner")
        self.assertEqual(status, 200, raw)
        owner = json.loads(raw)
        checkpoint = owner["semantic_checkpoint"]
        self.assertEqual(checkpoint["status"], "ready")
        self.assertEqual(checkpoint["checkpoint_id"], "cp-sentinel-1")
        self.assertEqual(checkpoint["anchor_id"], "anchor-sentinel-1")
        self.assertEqual(checkpoint["workspace_head"], "CHECKPOINT-HEAD-SENTINEL")
        expected_criteria = [{
            "criterion": "criterion-prose-sentinel",
            "evidence_ref": "run-sentinel",
        }]
        self.assertEqual(checkpoint["satisfied_criteria"], expected_criteria)
        self.assertEqual(checkpoint["completed_items"], expected_criteria)
        self.assertEqual(checkpoint["open_gaps"], ["OPEN-GAP-PROSE-SENTINEL"])
        self.assertEqual(checkpoint["open_items"], ["OPEN-GAP-PROSE-SENTINEL"])
        self.assertEqual(
            checkpoint["open_findings"], ["OPEN-FINDING-PROSE-SENTINEL"])
        self.assertEqual(
            checkpoint["active_blockers"], ["OPEN-FINDING-PROSE-SENTINEL"])
        self.assertEqual(
            checkpoint["next_recommended_action"], "NEXT-ACTION-PROSE-SENTINEL")
        self.assertEqual(checkpoint["verified_at"], 1000)
        self.assertEqual(checkpoint["created_at"], 1000)
        lineage = owner["rotation_lineage"]
        self.assertEqual(lineage["rotation_id"], "rot-sentinel-1")
        self.assertEqual(lineage["supersedes_session_id"], "s-prev-sentinel")
        self.assertEqual(lineage["compensation_reason"], "compensation-sentinel")
        self.assertEqual(
            lineage["rotation_meta"]["reason"], "context-limit-sentinel")
        status, raw, _ = self._get("/api/v1/sessions/s-active", "viewer")
        self.assertEqual(status, 200, raw)
        viewer = json.loads(raw)
        self.assertEqual(
            viewer["semantic_checkpoint"],
            {"status": "ready", "checkpoint_id": "cp-sentinel-1",
             "satisfied_count": 1, "open_gap_count": 1,
             "open_finding_count": 1, "redacted": True})
        self.assertEqual(
            viewer["rotation_lineage"], {"has_rotation": True, "redacted": True})
        self._assert_viewer_clean(raw, "session-detail-viewer")
        for leaked in ("OPEN-GAP-PROSE-SENTINEL", "OPEN-FINDING-PROSE-SENTINEL",
                       "criterion-prose-sentinel",
                       "synodx/telemetry/trace/session_lifecycle_projector.py"):
            self.assertNotIn(leaked, raw)
        query = "?check_keys=owner-key-1,viewer-key-1,blank-key,missing-key"
        status, owner_raw, _ = self._get("/api/v1/turns" + query, "owner")
        self.assertEqual(status, 200, owner_raw)
        owner_turns = json.loads(owner_raw)
        await_row = next(row for row in owner_turns["turns"]
                         if row["turn_id"] == "turn-await-sentinel")
        self.assertEqual(await_row["prompt"], "TURN-PROMPT-SENTINEL")
        self.assertEqual(await_row["approved_pool"], "pool-approved-sentinel")
        self.assertEqual(await_row["approved_model"], "model-approved-sentinel")
        self.assertEqual(
            owner_turns["key_lookup"]["owner-key-1"]["approved_pool"],
            "pool-approved-sentinel")
        status, raw, _ = self._get("/api/v1/turns" + query, "viewer")
        self.assertEqual(status, 200, raw)
        viewer_turns = json.loads(raw)
        self.assertIs(viewer_turns["viewer"], True)
        self.assertIs(viewer_turns["redacted"], True)
        self.assertNotIn("prompt", viewer_turns["turns"][0])
        self.assertTrue(all(row.get("redacted") is True
                            for row in viewer_turns["turns"]))
        self.assertTrue(all(row.get("redacted") is True
                            for row in viewer_turns["pending_approvals"]))
        lookup = viewer_turns["key_lookup"]
        self.assertIs(lookup["viewer-key-1"]["redacted"], True)
        self.assertNotIn("prompt", lookup["viewer-key-1"])
        self.assertNotIn("approved_pool", lookup["viewer-key-1"])
        self.assertEqual(lookup["blank-key"], "unverifiable")
        self.assertIsNone(lookup["owner-key-1"])
        self.assertIsNone(lookup["missing-key"])
        self._assert_viewer_clean(raw, "turns-viewer")

    def _assert_unchanged_viewer_exits(self):
        for path, context in (
            ("/api/v1/scheduler/routing", "scheduler-routing"),
            ("/api/v1/inbox", "mobile-inbox"),
            ("/api/v1/scheduler/fanout/staged", "scheduler-fanout"),
            ("/api/v1/trace/export", "trace-export"),
        ):
            with self.subTest(path=path):
                status, raw, _ = self._get(path, "viewer")
                self.assertEqual(status, 200, raw)
                self._assert_viewer_clean(raw, context)
        for alias in ("/api/v1/mobile/inbox", "/api/v1/scheduler/fanout"):
            status, raw, _ = self._get(alias, "viewer")
            self._assert_viewer_clean(raw, alias)

    def test_viewer_redaction_across_all_http_sse_turns_and_nested_fields(self):
        owner, owner_etag = self._assert_owner_snapshot_and_analytics()
        self.assertTrue(owner)
        self._assert_viewer_snapshot_and_sse(owner_etag)
        self._assert_viewer_control_center_and_plugins()
        self._assert_sessions_and_turns()
        self._assert_unchanged_viewer_exits()
        status, raw, _ = self._get("/api/v1/scheduler/routing", "owner")
        self.assertEqual(status, 200, raw)
        self.assertIn("pool-sentinel-routing", raw)

    def test_redaction_helpers_are_pure_deep_copying_and_idempotent(self):
        payload = {
            "schema": "dispatch-analytics-summary/1", "window_days": 30,
            "generated_at": 1, "corrupt_lines": 0, "project_id": "p",
            "overall": {"attempts": 2, "total_credit_units": 9.5,
                        "known_cost_usd": 12.3},
            "by_pool": [{"pool": "pool-secret"}],
            "by_model": [{"model": "model-secret"}],
            "active_cooldowns": [{"pool": "pool-secret"}],
            "recommendations": {
                "cooldown_candidates": [{"profile_id": "pool-secret/model-secret"}],
                "weight_hints": [{"pool": "pool-secret"}],
                "e3_routing_summary": {"e3_attempts": 1},
            },
            "cost_summary": {"known_cost_usd": 12.3, "known_count": 1,
                             "total_count": 2, "cost_source": "partial",
                             "usage_source": "runtime_reported"},
            "pool_quotas": {"pools": {"pool-secret": {
                "status": "low", "quota_low": True, "consumed": 9.5,
                "period_limit": 10}}},
            "roster_drift_alerts": [{"pool": "pool-secret", "model": "model-secret"}],
        }
        original = json.dumps(payload, sort_keys=True)
        envelope = {"event_type": "delta", "cursor_id": "e:1", "seq": 1,
                    "state_revision": "1", "ts": 1.0,
                    "payload": {"pool": "pool-secret", "prompt": "secret",
                                "safe": "ok",
                                "account_id": "account-delta-sentinel",
                                "quota_exhausted": True,
                                "quota_low_pools": ["pool-low-delta-sentinel"],
                                "exact_model_id": "exact-model-delta-sentinel",
                                "origin_family": "fam-delta-sentinel",
                                "runtime_id": "runtime-secret",
                                "cost": 1.5, "credit": 2.5}}
        snapshot_payload = {
            "schema": "dashboard-snapshot/1",
            "project_snapshot": {"goal": "PROJECT-SNAPSHOT-SENTINEL"},
            "roadmap_error": "ROADMAP-ERROR-SENTINEL",
            "bound_project": {
                "project_id": "p", "keep": "ok",
                "account_id": "account-delta-sentinel",
                "quota_exhausted": True,
                "quota_low_pools": ["pool-low-delta-sentinel"],
                "exact_model_id": "exact-model-delta-sentinel",
                "runtime_id": "runtime-secret",
                "origin_family": "fam-delta-sentinel",
                "cost": 1.5, "credit": 2.5,
            },
        }
        snapshot_before = json.dumps(snapshot_payload, sort_keys=True)
        envelope_before = json.dumps(envelope, sort_keys=True)
        turns_payload = {
            "turns": [{"turn_id": "t1", "prompt": "secret",
                       "approved_pool": "pool-secret"}],
            "pending_approvals": [{"turn_id": "t2", "reply_text": "reply"}],
            "key_lookup": {"k1": {"turn_id": "t3", "stdout": "out"},
                           "k2": "unverifiable", "k3": None},
            "bridge": {"running": True, "pool": "pool-secret"},
        }
        turns_before = json.dumps(turns_payload, sort_keys=True)
        summary = redact_cost_summary_for_viewer(payload["cost_summary"])
        self.assertEqual(summary["cost_coverage_bucket"], "partial")
        self.assertNotIn("known_cost_usd", summary)
        quotas = redact_pool_quotas_for_viewer(payload["pool_quotas"])
        self.assertEqual(quotas["status"], "low")
        self.assertNotIn("pools", quotas)
        alerts = redact_roster_drift_alerts_for_viewer(
            payload["roster_drift_alerts"])
        self.assertEqual(alerts["alert_count"], 1)
        env = redact_sse_envelope_for_viewer(envelope)
        self.assertEqual(env["payload"]["safe"], "ok")
        self.assertNotIn("pool", env["payload"])
        self.assertNotIn("prompt", env["payload"])
        for key in ("account_id", "quota_exhausted", "quota_low_pools",
                    "exact_model_id", "origin_family", "runtime_id",
                    "cost", "credit"):
            self.assertNotIn(key, env["payload"])
        self.assertIs(env["payload"]["redacted"], True)
        self.assertEqual(redact_sse_envelope_for_viewer(env), env)
        safe_snapshot = redact_snapshot_for_viewer(snapshot_payload)
        self.assertNotIn("project_snapshot", safe_snapshot)
        self.assertNotIn("roadmap_error", safe_snapshot)
        self.assertEqual(safe_snapshot["bound_project"],
                         {"project_id": "p", "keep": "ok"})
        self.assertEqual(
            json.dumps(snapshot_payload, sort_keys=True), snapshot_before)
        redacted_turns = redact_turns_payload_for_viewer(turns_payload)
        self.assertEqual(redacted_turns["key_lookup"]["k2"], "unverifiable")
        self.assertIsNone(redacted_turns["key_lookup"]["k3"])
        self.assertNotIn("prompt", redacted_turns["turns"][0])
        self.assertNotIn("pool", redacted_turns["bridge"])
        self.assertEqual(json.dumps(payload, sort_keys=True), original)
        self.assertEqual(json.dumps(envelope, sort_keys=True), envelope_before)
        self.assertEqual(json.dumps(turns_payload, sort_keys=True), turns_before)

    def _turn_sse_whitelist_keys(self):
        return {
            "turn_id", "project_id", "session_id", "status", "mode",
            "created_at", "started_at", "finished_at", "updated_at",
            "approval_required", "cancel_requested", "paused_deferred",
            "duration_ms", "exit_code", "event_type", "attempt_count",
            "attempt_index", "attempt_started_at", "error_code",
            "isolation_triggered", "qualified_stop_proven",
            "auto_approved_by_grant", "redacted",
        }

    def _turn_sse_sentinels(self):
        return (
            "acct-secret", "secret-pool", "secret-model",
            "selected-pool-sse-sentinel", "selected-model-sse-sentinel",
            "worktree-sse-sentinel", "attempt-telemetry-sse-sentinel",
            "selected-profile-sse-sentinel", "PROMPT-TURN-SSE-SENTINEL",
            "REPLY-TURN-SSE-SENTINEL",
            "FAILURE-REASON-TURN-SSE-SENTINEL",
        )

    def _turn_sse_sample_payload(self):
        return {
            "turn_id": "turn-sse-mobile",
            "project_id": PROJECT_ID,
            "status": "running",
            "event_type": "turn_started",
            "attempt_count": 2,
            "attempt_index": 1,
            "attempt_started_at": "2026-12-20T00:00:00Z",
            "error_code": "quota_low",
            "isolation_triggered": True,
            "qualified_stop_proven": False,
            "auto_approved_by_grant": False,
            "selected_pool": "selected-pool-sse-sentinel",
            "selected_model": "selected-model-sse-sentinel",
            "worktree_path": "worktree-sse-sentinel",
            "selected_profile_id": "selected-profile-sse-sentinel",
            "attempt_telemetry": [{
                "pool": "attempt-telemetry-sse-sentinel",
                "selected_model": "selected-model-sse-sentinel",
            }],
            "attempted_pools": ["secret-pool", "secret-model"],
            "pool_switches": [{"from": "secret-pool", "to": "secret-pool"}],
            "attempt_policy_snapshot": {
                "account_id": "acct-secret",
                "pool_quota_policy": {"pool": "secret-pool"},
                "pricing_snapshot": {"model": "secret-model"},
                "public_prior": {"comparisons": [{"model": "secret-model"}]},
                "cost_quota_policy": {"period_limit": 10},
            },
            "cost_estimate": {"cost_usd": 1.5},
            "token_usage": {"total_tokens": 999},
            "prompt": "PROMPT-TURN-SSE-SENTINEL",
            "reply_text": "REPLY-TURN-SSE-SENTINEL",
            "failure_reason": "FAILURE-REASON-TURN-SSE-SENTINEL",
            "safe_field": "must-not-pass",
        }

    def _assert_turn_sse_whitelisted(self, safe, source, context,
                                     keys=None, sentinels=None):
        keys = keys or self._turn_sse_whitelist_keys()
        sentinels = sentinels or self._turn_sse_sentinels()
        raw = json.dumps(safe)
        self._assert_viewer_clean(raw, context)
        for sentinel in sentinels:
            self.assertNotIn(sentinel, raw)
        self.assertLessEqual(set(safe["payload"]), keys)
        self.assertIs(safe["payload"]["redacted"], True)
        for key in ("id", "event", "cursor_id", "seq",
                    "state_revision", "ts"):
            if key in source:
                self.assertEqual(safe[key], source[key])
        return raw

    def test_mobile_turn_sse_whitelist_never_leaks_execution_identity(self):
        """AN-INT-R1-001 + WP-A1 R2: strict whitelist hides every turn field."""
        turn_payload = self._turn_sse_sample_payload()
        envelopes = [{
            "id": "e:turn:1", "event": "turn_started",
            "cursor_id": "e:turn:1", "seq": 7,
            "state_revision": "7", "ts": 1.0, "payload": turn_payload,
        }]
        for event_name, status in (
                ("turn_completed", "completed"), ("turn_failed", "failed"),
                ("turn_failover", "running")):
            envelopes.append({
                "id": "e:" + event_name, "event": event_name,
                "cursor_id": "e:" + event_name, "seq": 8,
                "state_revision": "8", "ts": 2.0,
                "payload": dict(turn_payload, status=status,
                                event_type=event_name),
            })
        envelopes.append({
            "id": "e:turn:snapshot", "event": "delta",
            "cursor_id": "e:turn:snapshot", "seq": 9,
            "state_revision": "9", "ts": 3.0,
            "payload": {
                "attempt_policy_snapshot": turn_payload["attempt_policy_snapshot"],
                "selected_pool": "selected-pool-sse-sentinel",
                "safe_field": "must-not-pass",
            },
        })
        for source in envelopes:
            with self.subTest(event=source["event"]):
                safe = redact_sse_envelope_for_viewer(source)
                self._assert_turn_sse_whitelisted(safe, source, "turn-sse")
        safe_started = redact_sse_envelope_for_viewer(envelopes[0])
        self.assertEqual(safe_started["payload"]["turn_id"], "turn-sse-mobile")
        self.assertEqual(safe_started["payload"]["attempt_count"], 2)
        self.assertEqual(safe_started["payload"]["error_code"], "quota_low")
        self.assertIs(safe_started["payload"]["isolation_triggered"], True)
        self.assertIs(safe_started["payload"]["qualified_stop_proven"], False)
        # Redaction deep-copies: the caller's original input is untouched.
        self.assertIn("selected-pool-sse-sentinel",
                      json.dumps(turn_payload))

    def test_mobile_turn_delta_replay_never_leaks_execution_identity(self):
        """AN-INT-R1-001: delta_replay outer and nested events use whitelist."""
        turn_payload = self._turn_sse_sample_payload()
        replay_envelope = {
            "id": "e:turn:2", "event": "delta",
            "cursor_id": "e:turn:2", "seq": 10,
            "state_revision": "10", "ts": 4.0,
            "payload": {
                "turn_id": "turn-sse-mobile",
                "delta_replay": {
                    "selected_pool": "selected-pool-sse-sentinel",
                    "selected_model": "selected-model-sse-sentinel",
                    "worktree_path": "worktree-sse-sentinel",
                    "attempt_policy_snapshot": {
                        "account_id": "acct-secret",
                        "pool_quota_policy": {"pool": "secret-pool"},
                    },
                    "events": [{
                        "id": "e:turn:3", "event": "turn_failover",
                        "cursor_id": "e:turn:3", "seq": 11,
                        "payload": dict(turn_payload, status="running",
                                        event_type="turn_failover"),
                    }],
                },
                "safe_field": "must-not-pass",
            },
        }
        safe_outer = redact_sse_envelope_for_viewer(replay_envelope)
        raw_outer = self._assert_turn_sse_whitelisted(
            safe_outer, replay_envelope, "turn-sse-delta-replay")
        self.assertNotIn("delta_replay", raw_outer)
        for nested in replay_envelope["payload"]["delta_replay"]["events"]:
            safe_nested = redact_sse_envelope_for_viewer(nested)
            raw_nested = self._assert_turn_sse_whitelisted(
                safe_nested, nested, "turn-sse-nested")
            self.assertNotIn("delta_replay", raw_nested)
        self.assertIn("acct-secret", json.dumps(replay_envelope))

    def test_get_turns_redacts_as_viewer_under_pairing_with_actor_missing_role(self):
        root = self.base / "paired-role-compat"
        root.mkdir()
        (root / "coordination").mkdir()
        create_task_turn(
            root, prompt="TURN-PROMPT-SENTINEL", mode="ask", actor_id="actor-x",
            turn_id="turn-paired", now_ts=100,
            extra_fields={
                "project_id": "paired",
                "created_actor_id": "actor-x",
                "idempotency_key": "paired-key",
            })
        sent = {}
        handler = SimpleNamespace(
            server=SimpleNamespace(coop_state={"enable_device_pairing": True}),
            _resolve_target=lambda _selector: (root, {"project_id": "paired"}, {}, {}),
            _send=lambda status, payload: sent.update(status=status, payload=payload))
        with mock.patch(
                "synodx.interfaces.dashboard.dashboard_mobile_routes.authorize_read", return_value=True), \
                mock.patch(
                    "synodx.interfaces.dashboard.dashboard_mobile_routes.resolve_actor",
                    return_value={"actor_id": "x"}), \
                mock.patch(
                    "synodx.interfaces.dashboard.dashboard_mobile_routes.is_tunnel_active",
                    return_value=False):
            handle_turn_get(
                handler, "/api/v1/turns", {"check_keys": ["paired-key"]}, None)
        self.assertEqual(sent["status"], 200)
        payload = sent["payload"]
        self.assertIs(payload["redacted"], True)
        self.assertIs(payload["turns"][0]["redacted"], True)
        self.assertIsNone(payload["key_lookup"]["paired-key"])
        self.assertNotIn("idempotency_key", payload["turns"][0])
        self.assertNotIn("created_actor_id", payload["turns"][0])

    def test_zero_create_semantic_checkpoint_projection_and_rotation_lineage(self):
        empty_root = self.base / "missing-store-project"
        empty_root.mkdir()
        (empty_root / "coordination").mkdir()
        ledger_path = empty_root / ".synodx" / "session-ledger.json"
        ledger_path.parent.mkdir(parents=True)
        save_session_ledger(ledger_path, {
            "schema": SESSION_LEDGER_SCHEMA,
            "sessions": {
                "s-empty": {
                    "session_id": "s-empty", "project_id": "empty",
                    "pool": "pool-secret", "model": "model-secret",
                    "permission_set": "readonly", "revision": "rev-1",
                    "registered_at": 1, "status": "running",
                    "supersedes_session_id": "s-old",
                },
            },
            "messages": [], "links": [], "intents": [], "policy": None,
        })
        detail = get_project_session_detail(
            empty_root, project_id="empty", session_id="s-empty",
            session_ledger_path=ledger_path, actor_role="owner")
        self.assertEqual(detail["semantic_checkpoint"],
                         {"status": "not_produced_yet"})
        self.assertEqual(list(empty_root.rglob("*.sqlite")), [])
        viewer_detail = get_project_session_detail(
            empty_root, project_id="empty", session_id="s-empty",
            session_ledger_path=ledger_path, actor_role="viewer")
        self.assertEqual(viewer_detail["semantic_checkpoint"],
                         {"status": "not_produced_yet"})
        self.assertEqual(viewer_detail["rotation_lineage"],
                         {"has_rotation": True, "redacted": True})
        self.assertEqual(list(empty_root.rglob("*.sqlite")), [])

    def test_cost_quota_observability_degrades_on_missing_or_corrupt_policy(self):
        for name, payload in (("missing", None), ("corrupt", "{broken")):
            with self.subTest(name=name):
                root = self.base / ("policy-" + name)
                root.mkdir()
                runtime = root / ".synodx"
                runtime.mkdir()
                if payload is not None:
                    (runtime / "cost-quota-policy.json").write_text(
                        payload, encoding="utf-8")
                before = sorted(path.name for path in runtime.iterdir())
                obs = snapshot_service.build_cost_quota_observability(root)
                self.assertEqual(obs["cost_summary"]["cost_source"], "unknown")
                self.assertEqual(obs["pool_quotas"]["pools"], {})
                self.assertEqual(obs["roster_drift_alerts"], [])
                self.assertEqual(
                    sorted(path.name for path in runtime.iterdir()), before)
                self.assertFalse((runtime / "cost-quota-ledger.json").exists())
                self.assertFalse((runtime / "dispatch-telemetry.jsonl").exists())

    def test_web_status_read_with_publish_false_store_leaks_zero_state_files(self):
        from synodx.runtime.paths import create_root
        from synodx.interfaces.dashboard.web import make_server

        root = create_root(self.base / "web-publish-false")
        Store(root).initialize({"mode": "test"}, ["one"], publish=False)
        self.assertEqual(list(root.rglob("state*.json")), [])
        server = make_server(root, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            url = "http://127.0.0.1:%s/api/status" % server.server_port
            with urlopen(url, timeout=5) as response:
                raw = response.read().decode("utf-8")
            payload = json.loads(raw)
            self.assertEqual(payload["schema"], "synodx-current-view/1")
            self.assertEqual(payload["publication"], "publication_pending")
            self.assertEqual(payload["config"], {"mode": "test"})
            self.assertEqual(list(root.glob("state*.json")), [])
            self.assertEqual(list(root.rglob("state*.json")), [])
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=5)

    def test_architecture_catalog_audit_aligns_viewer_redaction_module(self):
        result = audit_architecture_catalog_and_imports(ROOT)
        self.assertIs(result["aligned"], True, result)
        self.assertEqual(result["unmapped_modules"], [])
        self.assertEqual(result["dependency_violations"], [])
        layer = next(item for item in result["layers"]
                     if item["layer_id"] == "6_doc_governance_and_interfaces")
        self.assertIn("synodx/interfaces/dashboard/dashboard_viewer_redaction.py",
                      layer["modules"])
        self.assertNotIn("dashboard_viewer_redaction", OUTER_INTERFACE_MODULES)

    def test_token_prior_gc_and_lifecycle_sentinel_redaction(self):
        token = redact_token_summary_for_viewer({
            "usage_source": "runtime_reported",
            "tokens": {"input_tokens": 99887766, "output_tokens": 99887766},
            "token_coverage_ratio": 1.0, "total_count": 2,
            "token_covered_count": 2})
        prior = redact_public_prior_for_viewer({
            "status": "loaded", "loaded": True, "entry_count": 1,
            "prior_version": "prior-version-sentinel-wp-a2",
            "source_url": "prior-url-sentinel-wp-a2",
            "prior_sha256": "prior-sha-sentinel-wp-a2",
            "comparisons": [{"pool": "comparison-sentinel-wp-a2"}]})
        gc = redact_gc_health_for_viewer({
            "metrics_status": "complete", "resumable_count": 1,
            "gc_candidate_count": 0, "reclaimable_bytes": 4096,
            "resumable_items": [{"path": "resumable-path-sentinel-wp-a2"}]})
        lifecycle = redact_runtime_lifecycle_for_viewer({
            "schema": "runtime-lifecycle/1",
            "project_root": "lifecycle-root-sentinel-wp-a2",
            "policy": {"path": "policy-path-sentinel-wp-a2"},
            "runtime_health": {"metrics_status": "complete",
                               "reclaimable_count": 0},
            "resumable_items": [{"path": "resumable-path-sentinel-wp-a2"}]})
        for name, payload in (("token", token), ("prior", prior),
                              ("gc", gc), ("lifecycle", lifecycle)):
            with self.subTest(name=name):
                self._assert_viewer_clean(json.dumps(payload), name)
        self.assertEqual(token["token_coverage_bucket"], "full")
        self.assertNotIn("tokens", token)
        self.assertEqual(prior["status"], "loaded")
        self.assertNotIn("comparisons", prior)
        self.assertEqual(gc["resumable_items"], [])
        self.assertEqual(lifecycle["resumable_items"], [])
        self.assertEqual(lifecycle["gc_health"]["gc_candidate_count"], 0)
        snapshot = {"schema": "dashboard-snapshot/1",
                    "runtime_lifecycle": {
                        "project_root": "lifecycle-root-sentinel-wp-a2",
                        "policy": {"path": "policy-path-sentinel-wp-a2"},
                        "resumable_items": [
                            {"path": "resumable-path-sentinel-wp-a2"}]},
                    "gc_health": {"resumable_items": [
                        {"path": "resumable-path-sentinel-wp-a2"}]}}
        safe = redact_snapshot_for_viewer(snapshot)
        self._assert_viewer_clean(json.dumps(safe), "snapshot-lifecycle")
        self.assertEqual(safe["gc_health"]["resumable_items"], [])
        self.assertEqual(safe["runtime_lifecycle"]["resumable_items"], [])


class CrossSurfaceViewerRedactionInvariantTests(unittest.TestCase):
    _restore_env = DashboardSliceCRedactionTests._restore_env
    _prepare_configs = DashboardSliceCRedactionTests._prepare_configs
    _prepare_cost_and_telemetry = DashboardSliceCRedactionTests._prepare_cost_and_telemetry
    _prepare_session_ledger = DashboardSliceCRedactionTests._prepare_session_ledger
    _prepare_semantic_store = DashboardSliceCRedactionTests._prepare_semantic_store
    _start_server_and_pair = DashboardSliceCRedactionTests._start_server_and_pair
    _seed_turns = DashboardSliceCRedactionTests._seed_turns
    _seed_cursor_events = DashboardSliceCRedactionTests._seed_cursor_events
    _request = DashboardSliceCRedactionTests._request
    _assert_viewer_clean = DashboardSliceCRedactionTests._assert_viewer_clean
    _parse_sse = DashboardSliceCRedactionTests._parse_sse
    _get = DashboardSliceCRedactionTests._get
    _assert_owner_snapshot_and_analytics = DashboardSliceCRedactionTests._assert_owner_snapshot_and_analytics
    _assert_viewer_snapshot_and_sse = DashboardSliceCRedactionTests._assert_viewer_snapshot_and_sse
    _assert_viewer_control_center_and_plugins = DashboardSliceCRedactionTests._assert_viewer_control_center_and_plugins
    _assert_sessions_and_turns = DashboardSliceCRedactionTests._assert_sessions_and_turns
    _assert_unchanged_viewer_exits = DashboardSliceCRedactionTests._assert_unchanged_viewer_exits

    def setUp(self):
        DashboardSliceCRedactionTests.setUp(self)
        self.addCleanup(DashboardSliceCRedactionTests._restore_env, self)

    def tearDown(self):
        DashboardSliceCRedactionTests.tearDown(self)

    def test_ax1_01_simple_projection_redacts_all_execution_identifiers(self):
        path = Path(os.environ["SYNODX_WATCHDOG_TELEMETRY_PATH"])
        record_watched_start(run_id="run-private-ax1", pid=os.getpid(), argv=["cmd"],
                             cwd=str(self.root), idle_timeout_sec=1,
                             wall_timeout_sec=2, telemetry_path=path)
        self.addCleanup(record_watched_finish, run_id="run-private-ax1", status="completed",
                        returncode=0, elapsed_sec=0.1, telemetry_path=path)
        telemetry = read_dev_execution_telemetry(telemetry_path=path, project_root=self.root)
        self.assertIn("run-private-ax1", [p["run_id"] for p in telemetry["active_processes"]])
        raw = {
            "dev_execution_telemetry": telemetry,
            "pools": [{"backend_pool_id": "pool-private-ax1", "allowed": False,
                       "gate_status": "blocked", "reason": "blocked"}],
            "roadmap_projection": [{"id": "run-result-ax1", "status": "completed"}],
        }
        owner = build_simple_mode_projection(raw, ui_mode="simple")
        self.assertIn("run-private-ax1", json.dumps(owner))
        self.assertIn("pool-private-ax1", json.dumps(owner))
        self.assertEqual(owner["in_progress"][0]["id"], "run-private-ax1")
        self.assertEqual(owner["recent_results"][0]["id"], "run-result-ax1")
        self.assertIn("pool-private-ax1", owner["safety_alerts"][0]["alert_id"])
        self.assertEqual(owner["needs_me"][0]["id"], owner["safety_alerts"][0]["alert_id"])
        viewer = redact_snapshot_for_viewer({"simple_mode_view": owner})["simple_mode_view"]
        encoded = json.dumps(viewer)
        for secret in ("run-private-ax1", "run-result-ax1", "pool-private-ax1"):
            self.assertNotIn(secret, encoded)
        self.assertEqual(viewer, redact_snapshot_for_viewer(
            {"simple_mode_view": viewer})["simple_mode_view"])

    def test_ax1_02_project_scope_excludes_foreign_and_unscoped_records(self):
        path = Path(os.environ["SYNODX_WATCHDOG_TELEMETRY_PATH"])
        proj_a, proj_b = self.base / "proj-a", self.base / "proj-b"
        sibling, scratch = self.base / "proj-a-sibling", self.base / "scratch"
        for root in (proj_a, proj_b, sibling, scratch):
            root.mkdir()
        cases = (("a", proj_a), ("b", proj_b), ("sibling", sibling), ("scratch", scratch))
        for name, root in cases:
            record_watched_start(run_id="run-" + name, pid=os.getpid(), argv=["cmd"],
                                 cwd=str(root), idle_timeout_sec=1,
                                 wall_timeout_sec=2, telemetry_path=path)
        record_watched_start(run_id="run-no-cwd", pid=os.getpid(), argv=["cmd"], cwd=None,
                             idle_timeout_sec=1, wall_timeout_sec=2, telemetry_path=path)
        scoped = read_dev_execution_telemetry(telemetry_path=path, project_root=proj_a)
        self.assertEqual([r["run_id"] for r in scoped["active_processes"]], ["run-a"])
        self.assertEqual(dashboard_mobile_routes._task_count(proj_a), 1)
        self.assertEqual(dashboard_mobile_routes._task_count(proj_b), 1)
        self.assertEqual(read_dev_execution_telemetry(telemetry_path=path)["active_count"], 5)
        for name, _root in cases:
            record_watched_finish(run_id="run-" + name, status="completed", returncode=0,
                                  elapsed_sec=0.1, telemetry_path=path)
        record_watched_finish(run_id="run-no-cwd", status="wall_timeout", returncode=1,
                              elapsed_sec=0.1, telemetry_path=path)
        for root, expected in ((proj_a, "run-a"), (proj_b, "run-b")):
            scoped = read_dev_execution_telemetry(telemetry_path=path, project_root=root)
            self.assertEqual([event["run_id"] for event in scoped["recent_events"]], [expected])
            self.assertEqual(scoped["recent_timeout_kills"], 0)
            self.assertEqual(scoped["execution_state"], "idle")
        global_view = read_dev_execution_telemetry(telemetry_path=path, project_root=None)
        self.assertEqual(len(global_view["recent_events"]), 5)
        self.assertEqual(global_view["recent_timeout_kills"], 1)
        self.assertEqual(global_view["execution_state"], "watchdog_intervened")

    def test_relative_cwd_is_bound_at_start_and_legacy_relative_fails_closed(self):
        path = Path(os.environ["SYNODX_WATCHDOG_TELEMETRY_PATH"])
        proj_a, proj_b = self.base / "relative-a", self.base / "relative-b"
        proj_a.mkdir()
        proj_b.mkdir()
        original = Path.cwd()
        try:
            os.chdir(proj_a)
            record_watched_start(run_id="relative-live", pid=os.getpid(), argv=["cmd"],
                                 cwd=".", idle_timeout_sec=1, wall_timeout_sec=2,
                                 telemetry_path=path)
            state = json.loads(path.read_text(encoding="utf-8"))
            root_relative = str(proj_a)[2:] if os.name == "nt" else "legacy-relative-path"
            self.assertFalse(Path(root_relative).is_absolute())
            self.assertFalse(_in_scope({"cwd": root_relative}, proj_a))
            state["recent_events"].append({"run_id": "legacy-root-relative",
                                           "cwd": root_relative, "status": "completed"})
            state["recent_events"].append({"run_id": "legacy-relative", "cwd": ".",
                                           "status": "wall_timeout"})
            path.write_text(json.dumps(state), encoding="utf-8")
            os.chdir(proj_b)
            for root, count in ((proj_a, 1), (proj_b, 0), (None, 1)):
                view = read_dev_execution_telemetry(telemetry_path=path, project_root=root)
                self.assertEqual(view["active_count"], count)
                self.assertEqual(view["recent_timeout_kills"], 1 if root is None else 0)
                self.assertEqual(view["execution_state"], "running" if count else "idle")
                self.assertEqual([e["run_id"] for e in view["recent_events"]],
                                 ["legacy-root-relative", "legacy-relative"] if root is None else [])
            record_watched_finish(run_id="relative-live", status="wall_timeout", returncode=1,
                                  elapsed_sec=0.1, telemetry_path=path)
            for root, ids, count, execution_state in (
                (proj_a, ["relative-live"], 1, "watchdog_intervened"),
                (proj_b, [], 0, "idle"),
                (None, ["legacy-root-relative", "legacy-relative", "relative-live"], 2, "watchdog_intervened"),
            ):
                view = read_dev_execution_telemetry(telemetry_path=path, project_root=root)
                self.assertEqual([e["run_id"] for e in view["recent_events"]], ids)
                self.assertEqual(view["recent_timeout_kills"], count)
                self.assertEqual(view["execution_state"], execution_state)
        finally:
            os.chdir(original)

    def test_empty_snapshot_does_not_create_telemetry(self):
        self.assertNotIn("dev_execution_telemetry", redact_snapshot_for_viewer({}))

    def test_existing_viewer_surface_redaction_helpers(self):
        owner, etag = self._assert_owner_snapshot_and_analytics()
        self.assertTrue(owner)
        self._assert_viewer_snapshot_and_sse(etag)
        self._assert_viewer_control_center_and_plugins()
        self._assert_sessions_and_turns()
        self._assert_unchanged_viewer_exits()

    def test_ax1_04_viewer_etag_tracks_only_visible_projection(self):
        raw = {"dev_execution_telemetry": {
            "execution_state": "running", "active_count": 1,
            "active_processes": [{"run_id": "same", "cwd": "secret-a", "pid": 1,
                                  "command_head": "secret-command-a"}]},
            "config_view": {"effective": {"project_id": "p", "mode": "dev",
                                           "private_key": "secret-a"}}}
        first = redact_snapshot_for_viewer(raw)
        raw["dev_execution_telemetry"]["active_processes"][0].update(
            cwd="secret-b", pid=2, command_head="secret-command-b")
        raw["config_view"]["effective"]["private_key"] = "secret-b"
        second = redact_snapshot_for_viewer(raw)
        self.assertEqual(first, second)
        self.assertEqual(first["snapshot_revision_digest"], second["snapshot_revision_digest"])
        raw["dev_execution_telemetry"]["execution_state"] = "idle"
        changed = redact_snapshot_for_viewer(raw)
        self.assertNotEqual(first["snapshot_revision_digest"], changed["snapshot_revision_digest"])

    def test_ax1_04_http_etag_changes_for_visible_state_and_task(self):
        raw = {"snapshot_revision_digest": "owner-digest",
               "dev_execution_telemetry": {"execution_state": "running", "active_count": 1,
                   "active_processes": [{"run_id": "one", "pid": 1, "cwd": "private-a"}]}}
        raw["simple_mode_view"] = build_simple_mode_projection(raw, ui_mode="simple")
        with mock.patch.object(_DashboardHandler, "_snapshot", return_value=raw):
            status, first, headers = self._get("/api/v1/snapshot", "viewer")
            self.assertEqual(status, 200)
            etag = headers["ETag"]
            raw["dev_execution_telemetry"]["active_processes"][0].update(pid=2, cwd="private-b")
            _, second, headers = self._get("/api/v1/snapshot", "viewer")
            self.assertEqual(json.loads(first), json.loads(second))
            self.assertEqual(etag, headers["ETag"])
            raw["dev_execution_telemetry"]["execution_state"] = "idle"
            _, _, headers = self._get("/api/v1/snapshot", "viewer")
            self.assertNotEqual(etag, headers["ETag"])
            state_etag = headers["ETag"]
            raw["dev_execution_telemetry"]["active_processes"][0]["run_id"] = "two"
            raw["simple_mode_view"] = build_simple_mode_projection(raw, ui_mode="simple")
            _, _, headers = self._get("/api/v1/snapshot", "viewer")
            self.assertNotEqual(state_etag, headers["ETag"])

    def test_ax1_03_cost_report_and_gc_health_raw_role_boundaries(self):
        path = "/api/v1/control-center/cost-report"
        status, raw, _ = self._get(path, "viewer")
        self.assertEqual(status, 200, raw)
        viewer = json.loads(raw)
        self.assertTrue(viewer["viewer"] and viewer["redacted"])
        self.assertTrue(viewer["cost_summary"]["redacted"])
        self.assertNotIn("total_cost_usd", viewer["cost_summary"])
        self.assertEqual(viewer["by_seat"], [])
        self._assert_viewer_clean(json.dumps(viewer), path)
        status, raw, _ = self._get(path, "owner")
        self.assertEqual(status, 200, raw)
        owner = json.loads(raw)
        self.assertEqual(owner["cost_summary"]["total_cost_usd"], 20.0)
        self.assertEqual(owner["by_seat"][0]["pool"], "pool-sentinel-http")
        gc = {"resumable_items": [{"path": "resumable-path-sentinel-wp-a2"}],
              "gc_candidate_count": 1, "metrics_status": "complete"}
        with mock.patch.object(_DashboardHandler, "_snapshot", return_value={"gc_health": gc, "snapshot_revision_digest": "a" * 64}):
            _, owner_raw, _ = self._get("/api/v1/snapshot", "owner")
            _, viewer_raw, _ = self._get("/api/v1/snapshot", "viewer")
        self.assertEqual(json.loads(owner_raw)["gc_health"]["resumable_items"], gc["resumable_items"])
        self.assertEqual(json.loads(viewer_raw)["gc_health"]["resumable_items"], [])
        self._assert_viewer_clean(viewer_raw, "gc-health")

    def test_ax1_03_watchdog_delta_replay_and_live_pump(self):
        buf = self.server.coop_state["cursor_buffer"]
        cursor = buf.latest_cursor()
        secrets = {"run_id": "watchdog-run-secret", "cwd": "watchdog-cwd-secret",
                   "command_head": "watchdog-command-secret", "pid": 987654321,
                   "process_create_time_ns": 987654322}
        telemetry = {"schema": "watchdog-runtime-telemetry/1", "execution_state": "running",
                     "active_count": 1, "active_processes": [secrets],
                     "recent_events": [secrets], "recent_timeout_kills": 1}
        buf.append_event("snapshot_changed", {"dev_execution_telemetry": telemetry},
                         state_revision="watchdog-revision")
        path = "/api/v1/events?since_cursor=" + cursor + "&once=1"
        _, owner_raw, _ = self._get(path, "owner")
        self.assertIn("watchdog-run-secret", owner_raw)
        _, viewer_raw, _ = self._get(path, "viewer")
        fake = _FakePumpHandler(self.server)
        seq = int(cursor.rsplit(":", 1)[1])
        snapshot_service._pump_cursor(fake, seq, viewer=True)
        pumped = b"".join(fake.wfile.chunks).decode("utf-8")
        for raw in (viewer_raw, pumped):
            with self.subTest(surface=raw[:50]):
                payload = self._parse_sse(raw)[0][1]["payload"]
                tel = payload["dev_execution_telemetry"]
                self.assertEqual(set(tel), {"schema", "execution_state", "active_count",
                    "recent_timeout_kills", "active_processes", "recent_events", "redacted"})
                self.assertEqual(tel["active_processes"], [])
                self.assertEqual(tel["recent_events"], [])
                self.assertEqual(redact_sse_envelope_for_viewer(
                    self._parse_sse(raw)[0][1]), self._parse_sse(raw)[0][1])
                for value in secrets.values():
                    self.assertNotIn(str(value), raw)

    def test_ax1_03_telemetry_updated_is_only_a_light_notification(self):
        fake = _FakePumpHandler(self.server)
        seq = int(self.server.coop_state["cursor_buffer"].latest_cursor().rsplit(":", 1)[1])
        with mock.patch.object(snapshot_service, "_telemetry_and_plan_fingerprint",
                               side_effect=["old", "1234567890abcdef-extra"]):
            snapshot_service._pump_cursor(fake, seq, viewer=True, root=self.root,
                                          project_id="project-light")
        event, payload = self._parse_sse(b"".join(fake.wfile.chunks).decode("utf-8"))[0]
        self.assertEqual(event, "delta")
        self.assertEqual(payload, {"event_type": "telemetry_updated", "project_id": "project-light",
                                   "revision": "1234567890abcdef"})

    def test_ax1_03_snapshot_and_sse_telemetry_shape_and_idempotence(self):
        keys = {"schema", "execution_state", "active_count", "recent_timeout_kills",
                "active_processes", "recent_events", "redacted"}
        for path in ("/api/v1/snapshot", "/api/v1/events?once=1",
                     "/api/v1/events?cursor=1&once=1",
                     "/api/v1/events?since_cursor=malformed&once=1"):
            with self.subTest(path=path):
                status, raw, _ = self._get(path, "viewer")
                self.assertEqual(status, 200)
                if "/events?" in path:
                    event, payload = self._parse_sse(raw)[0]
                    snap = payload["snapshot"] if event == "resync_required" else payload
                else:
                    snap = json.loads(raw)
                tel = snap["dev_execution_telemetry"]
                self.assertEqual(set(tel), keys)
                self.assertEqual(tel["active_processes"], [])
                self.assertEqual(tel["recent_events"], [])
                self.assertIn(tel["execution_state"], {"idle", "running", "unknown", "watchdog_intervened"})
                self.assertEqual(redact_snapshot_for_viewer(snap), snap)
                self._assert_viewer_clean(raw, path)


class ViewerSummaryAdvisoryStrictGuardTests(unittest.TestCase):
    def _effective(self, **overrides):
        effective = {
            "project_id": "p",
            "mode": "active",
            "advisory_seats_enabled": True,
            "advisory_seat_count": 2,
            "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
            "plan_cross_review_mode": "always",
        }
        effective.update(overrides)
        return {"effective_config": effective}

    def test_valid_values_are_whitelisted_and_strictly_typed(self):
        redacted = redact_summary_for_viewer(self._effective())
        cfg = redacted["effective_config"]
        self.assertIs(cfg["advisory_seats_enabled"], True)
        self.assertEqual(cfg["advisory_seat_count"], 2)
        self.assertEqual(cfg["audit_quorum_shortage_strategy"], "advisory_plus_1r1s")
        self.assertEqual(cfg["plan_cross_review_mode"], "always")
        self.assertEqual(redact_summary_for_viewer(redacted), redacted)

    def test_invalid_values_are_redacted_to_none(self):
        cases = (
            {"advisory_seats_enabled": "yes"},
            {"advisory_seat_count": False},
            {"advisory_seat_count": True},
            {"advisory_seat_count": -1},
            {"advisory_seat_count": 5},
            {"advisory_seat_count": 1.0},
            {"audit_quorum_shortage_strategy": "auto"},
            {"plan_cross_review_mode": "off"},
        )
        for override in cases:
            with self.subTest(override=override):
                cfg = redact_summary_for_viewer(
                    self._effective(**override))["effective_config"]
                for key in override:
                    self.assertIsNone(cfg[key])

    def test_sensitive_host_attestation_and_raw_detail_stripped_from_sse(self):
        envelope = {"payload": {
            "safe": "ok",
            "pool": "pool-secret",
            "model": "model-secret",
            "origin_family": "fam-secret",
            "actor_id": "actor-secret",
            "raw_detail": {"secret": True},
            "host_attestation_ref": "attest-secret",
            "host_attestation_proof_path": "C:/secret/proof.json",
            "host_attestation_proof_sha256": "f" * 64,
        }}
        safe = redact_sse_envelope_for_viewer(envelope)["payload"]
        self.assertEqual(safe.get("safe"), "ok")
        for key in ("pool", "model", "origin_family", "actor_id", "raw_detail",
                    "host_attestation_ref", "host_attestation_proof_path",
                    "host_attestation_proof_sha256"):
            self.assertNotIn(key, safe)


if __name__ == "__main__":
    unittest.main()
