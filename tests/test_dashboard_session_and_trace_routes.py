"""HTTP contract tests for session, trace, plan-review, plugin, scheduler-app, GC and import routes."""
from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from synodx.interfaces.dashboard import dashboard_control_center_routes as control_routes
from synodx.interfaces.dashboard import dashboard_server
from synodx.interfaces.dashboard import dashboard_snapshot_service as snapshot_service
from synodx.telemetry.trace import trace_lane_registry as trace_registry
from synodx.interfaces.dashboard.dashboard_server import MAX_JSON_BODY_BYTES, make_dashboard_server
from synodx.interfaces.dashboard.dashboard_viewer_redaction import redact_analytics_for_viewer, redact_snapshot_for_viewer, redact_sse_envelope_for_viewer
from synodx.storage.analytics.dispatch_analytics import record_dispatch_telemetry, resolve_telemetry_project_id
from synodx.storage.ledgers.event_stream_cursor import EventCursorBuffer
from synodx.policy.config.layered_config_manager import load_effective_config
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn
from synodx.orchestration.projects.onboarded_project_registry import register_onboarded_project
from synodx.storage.ledgers.store_plan_cross_review import PLAN_LEDGER_SCHEMA, save_plan_review_ledger
from synodx.storage.ledgers.store_session_thread_ledger import SESSION_LEDGER_SCHEMA, save_session_ledger
from synodx.policy.trace.trace_timeline_contract import redact_trace_timeline_for_viewer

PLAN_SHA = "a" * 64
BASE_COMMIT = "b" * 40
GOAL_DIGEST = "d" * 64
BUNDLE_SHA = "c" * 64
SESSION_TOKEN = "route-session-token"


def _anchor(plan_id: str) -> dict:
    return {
        "schema": "semantic-anchor/1",
        "plan_id": plan_id,
        "plan_sha256": PLAN_SHA,
        "base_commit": BASE_COMMIT,
        "goal_digest": GOAL_DIGEST,
        "acceptance_criteria": ["all required gates pass"],
        "non_goals": ["unrelated refactor"],
    }


def _r1(seat: str, family: str, finding_id: str, claim: str, verdict: str) -> dict:
    return {
        "seat": seat,
        "origin_family": family,
        "actor_id": "actor-" + seat,
        "capability_tier": "tier_s1",
        "plan_sha256": PLAN_SHA,
        "verdict": verdict,
        "findings": [{
            "finding_id": finding_id,
            "severity": "Blocker",
            "category": "contract",
            "claim": claim,
            "evidence": "line 1",
            "suggested_fix": "add guard",
        }],
    }


def _plan_record(plan_id: str, state: str, r1: dict) -> dict:
    return {
        "plan_id": plan_id,
        "plan_sha256": PLAN_SHA,
        "state": state,
        "cross_review_mode": "on_disagreement",
        "required_seats": ["REVIEW-1", "REVIEW-2"],
        "tainted_families": ["author-family"],
        "anchor": _anchor(plan_id),
        "r1_bundle_sha256": BUNDLE_SHA,
        "r1_submissions": [r1],
        "r2_submissions": [],
    }


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _sha_record(plan_id: str, sha: str, state: str = "approved",
                finalized_at: int = 1000, claim: str | None = None) -> dict:
    r1 = _r1("REVIEW-1", "family-a", "FINDING-" + plan_id,
             claim or ("claim " + plan_id), "PASS")
    r1["plan_sha256"] = sha
    record = _plan_record(plan_id, state, r1)
    record["plan_sha256"] = sha
    record["anchor"]["plan_sha256"] = sha
    record["frozen_at"] = max(0, finalized_at - 100)
    record["finalized_at"] = finalized_at
    if state in ("approved", "changes_requested"):
        record["r1_submissions"] = []
    return record


def _receipt(plan_id: str, sha: str, **extra) -> dict:
    return {
        "schema": "plan-approval-receipt/1",
        "plan_id": plan_id,
        "plan_sha256": sha,
        "status": "approved",
        **extra,
    }


def _write_request_dir(root: Path, name: str, plans=None, receipt=None,
                       index: int = 0) -> Path:
    directory = root / "coordination" / "requests" / name
    directory.mkdir(parents=True, exist_ok=True)
    if plans is not None:
        _write_json(directory / "plan-review-ledger.json", {
            "schema": PLAN_LEDGER_SCHEMA,
            "plans": plans,
            "receipts": {},
        })
    if receipt is not None:
        _write_json(directory / "plan-approval-receipt.json", receipt)
    ns = 1_700_000_000_000_000_000 - index * 1_000_000_000
    os.utime(directory, ns=(ns, ns))
    return directory


def _setup_semantic_route_fixture(root: Path) -> tuple[str, str]:
    name = "semantic-route-20260101"
    base = root / "coordination" / "requests" / name
    base.mkdir(parents=True)
    plan_id = f"{name}-v1.0"
    plan_text = (
        "# 路由切片计划\n\n"
        "### WP-T3：服务端语义投影任务（10 文件）\n"
    )
    plan_path = base / "plan-frozen-v1.0.md"
    plan_path.write_text(plan_text, encoding="utf-8")
    plan_sha = hashlib.sha256(plan_path.read_bytes()).hexdigest()
    _write_json(base / "plan-review-ledger.json", {
        "schema": PLAN_LEDGER_SCHEMA,
        "plans": {plan_id: _sha_record(
            plan_id, plan_sha, state="approved", finalized_at=1000)},
        "receipts": {},
    })
    _write_json(
        base / "plan-approval-receipt.json", _receipt(plan_id, plan_sha))
    evidence = base / "evidence"
    evidence.mkdir()
    _write_json(evidence / "dsp-route-exec-dispatch.json", {
        "schema": "dispatch-receipt/1", "status": "dispatched",
        "dispatch_id": "dsp-route-exec",
    })
    (base / "wp-route-task.md").write_text(
        "# 路由任务：语义标题回填\n\n详情\n", encoding="utf-8")
    _write_json(base / "dispatch-manifest.json", {
        "schema": "dispatch-governance-manifest/1",
        "slice_id": "AC-ROUTE",
        "plan_file_path": "plan-frozen-v1.0.md",
        "plan_sha256": plan_sha,
        "commits": [{
            "receipt_path": "evidence/dsp-route-exec-dispatch.json",
            "task_file": f"coordination\\requests\\{name}\\wp-route-task.md",
        }],
    })
    now = int(time.time())
    record_dispatch_telemetry(
        root, pool="pool-a", model="model-a", role="EXEC-E2",
        ok=True, semantic_state="ok", dispatch_id="dsp-route-exec",
        now_ts=now, project_id="primary", slice_id="AC-ROUTE",
        wp_id="WP-T3", plan_id=plan_id, plan_anchor_digest=plan_sha,
        audit_verdict="BLOCK", source_kind="cli_dispatch")
    record_dispatch_telemetry(
        root, pool="pool-a", model="model-a", role="REVIEW-1",
        ok=True, semantic_state="ok", dispatch_id="dsp-route-review",
        now_ts=now + 1, project_id="primary",
        audit_verdict="CHANGES_REQUESTED", source_kind="cli_dispatch")
    return plan_id, plan_sha


def _git_run(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", *args], cwd=str(cwd), check=True,
            capture_output=True, text=True)
    except FileNotFoundError:
        raise unittest.SkipTest("git executable unavailable") from None


def _make_git_linked_worktree(base: Path) -> tuple[Path, Path]:
    main_repo = base / "main-repo"
    main_repo.mkdir(parents=True)
    _git_run(main_repo, "init", "-q")
    _git_run(main_repo, "config", "user.email", "test@example.com")
    _git_run(main_repo, "config", "user.name", "Test User")
    (main_repo / "README.md").write_text("init\n", encoding="utf-8")
    _git_run(main_repo, "add", "README.md")
    _git_run(main_repo, "commit", "-q", "-m", "init")
    worktree = base / "linked-wt"
    _git_run(
        main_repo, "worktree", "add", "-q", "--detach",
        str(worktree), "HEAD")
    return main_repo, worktree


def _registry_with_spans(span_count: int, label: str):
    registry = trace_registry.TraceLaneRegistry()

    def collector(_context):
        spans = [{
            "span_id": f"s-{index}", "track_id": "t",
            "source_kind": "mobile_turn",
            "source_record_id": f"r-{index}", "status": "ok",
            "ts_ms": index, "label": label,
        } for index in range(span_count)]
        return {"tracks": [{"track_id": "t", "label": "T"}],
                "spans": spans, "flows": []}

    registry.register("test.large", collector)
    return registry


def _review_overflow_registry():
    registry = trace_registry.TraceLaneRegistry()

    def collector(_context):
        common = {
            "source_kind": "cli_dispatch", "project_id": "primary",
            "slice_id": "slice-review", "wp_id": "WP-R", "track_id": "t",
            "status": "ok",
        }
        sources = [dict(
            common, span_id=f"exec-{i}", source_record_id=f"exec-{i}",
            ts_ms=1, raw_detail={"role": "EXEC-E1"}) for i in range(100)]
        reviews = [dict(
            common, span_id=f"review-{i}", source_record_id=f"review-{i}",
            ts_ms=2, raw_detail={"role": "REVIEW-1"}) for i in range(201)]
        return {"tracks": [{"track_id": "t", "label": "T"}],
                "spans": sources + reviews, "flows": []}

    registry.register("test.review", collector)
    return registry


class _CapturedWriter:
    def __init__(self):
        self.chunks = []
        self.stopped = False
        self.lock = threading.Lock()

    def write(self, data):
        with self.lock:
            self.chunks.append(bytes(data))
        return len(data)

    def flush(self):
        if self.stopped:
            raise OSError("stop")

    def text(self) -> str:
        with self.lock:
            return b"".join(self.chunks).decode("utf-8", errors="replace")


class SessionTraceRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.sandbox = Path(self.temp.name)
        self.root = self.sandbox / "primary"
        self.root.mkdir()
        (self.root / "coordination").mkdir()
        self.allowed_root = self.sandbox / "allowed-imports"
        self.allowed_root.mkdir()
        self.global_path = self.sandbox / "global-config.json"
        self.project_config = self.root / "coordination" / "project-config.json"
        self.registry = self.sandbox / "registry.json"
        self._prepare_config()
        self._prepare_other_project()
        self._prepare_gc_candidate()
        self._prepare_ledgers()
        self._start_server()
        self.tokens = {role: self._pair(role)["device_token"]
                       for role in ("viewer", "operator", "owner")}

    def tearDown(self):
        server, self.thread = self.server, self.thread
        if server is not None:
            server.shutdown()
            server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)

    def _prepare_config(self):
        global_doc = {
            "schema": "user-global-config/1",
            "pool_usage_weights": {"pool-secret": 1.0},
            "pool_gates": {"pool-secret": True},
            "runtime_gc_policy": {
                "enabled": True, "require_archive_verification": False,
                "backup_mode": "local_only_exception", "local_only_reason": "test local archive",
            },
            "allowed_import_roots": [str(self.allowed_root)],
            "allowed_remote_hosts": ["github.com"],
        }
        self.global_path.write_text(json.dumps(global_doc), encoding="utf-8")
        project_doc = {
            "schema": "project-coop-config/1",
            "project_id": "primary",
            "mode": "observe",
            "role_model_bindings": {"SCHEDULER": "profile:pool-secret:model-secret"},
            "enabled_plugins": ["project_spec.trellis"],
            "plugin_configs": {"project_spec.trellis": {"note": "SECRET_PLUGIN_CONFIG"}},
        }
        self.project_config.write_text(json.dumps(project_doc), encoding="utf-8")
        trellis = self.root / ".trellis"
        (trellis / "spec").mkdir(parents=True)
        (trellis / "spec" / "guide.md").write_text("# spec\n", encoding="utf-8")
        (trellis / "tasks" / "task-1").mkdir(parents=True)
        (trellis / "tasks" / "task-1" / "prd.md").write_text("# prd\n", encoding="utf-8")

    def _prepare_other_project(self):
        self.other_root = self.sandbox / "other"
        self.other_root.mkdir()
        (self.other_root / "coordination").mkdir()
        other_cfg = self.other_root / "coordination" / "project-config.json"
        other_cfg.write_text(json.dumps({
            "schema": "project-coop-config/1", "project_id": "other", "mode": "observe",
        }), encoding="utf-8")
        register_onboarded_project(
            "other", self.other_root, other_cfg, "observe", 0, registry_path=self.registry)

    def _prepare_gc_candidate(self):
        self.gc_target = self.root / "coordination" / ".runtime" / "req-gc"
        self.gc_target.mkdir(parents=True)
        (self.gc_target / "run.log").write_text("x" * 32, encoding="utf-8")
        request = self.root / "coordination" / "requests" / "req-gc"
        request.mkdir(parents=True)
        (request / "result.md").write_text(
            "状态: 已接收并快进合入 2026-01-01T00:00:00Z\n", encoding="utf-8")
        (self.root / "coordination" / ".runtime" / "gc-receipts").mkdir()
        (self.root / "coordination" / ".runtime" / "toolchains").mkdir()
        (self.root / "coordination" / ".runtime" / "toolchains" / "keep.txt").write_text(
            "keep", encoding="utf-8")

    def _prepare_ledgers(self):
        ledger_path = self.root / ".synodx" / "session-ledger.json"
        body = "SECRET_SESSION_BODY"
        ledger = {
            "schema": SESSION_LEDGER_SCHEMA,
            "sessions": {
                "s-active": {
                    "session_id": "s-active", "project_id": "primary",
                    "pool": "pool-secret", "model": "model-secret",
                    "permission_set": "readonly", "revision": "rev-1",
                    "registered_at": 100, "status": "running",
                    "owner_actor_id": "alice", "authorized_actors": ["bob"],
                },
                "s-other": {
                    "session_id": "s-other", "project_id": "other",
                    "pool": "pool-secret", "model": "model-secret",
                    "permission_set": "readonly", "revision": "rev-1",
                    "registered_at": 110, "status": "running",
                },
            },
            "links": [],
            "messages": [{
                "message_id": "msg-1", "from_session_id": "s-active",
                "to_session_id": "s-active", "project_id": "primary",
                "body": body, "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                "created_at": 100, "ttl_seconds": 3600, "hops": 1,
                "expires_at": 9999999999, "status": "queued",
            }],
            "intents": [],
            "policy": None,
        }
        save_session_ledger(ledger_path, ledger)
        create_task_turn(
            self.root, prompt="SECRET_TURN_PROMPT", mode="ask", turn_id="turn-1",
            extra_fields={"session_id": "s-active", "project_id": "primary"}, now_ts=10)
        record_dispatch_telemetry(
            self.root, pool="pool-secret", model="model-secret", role="executor",
            ok=True, dispatch_id="dispatch-1", now_ts=150, project_id="primary")
        lease = self.root / "coordination" / ".runtime" / "mobile_sync" / "turns" / "lease"
        lease.mkdir(parents=True)
        (lease / "state.json").write_text(json.dumps({
            "epoch": 1, "owner_pid": 424242, "claim_id": "SECRET_CLAIM_ID",
            "lease_expires_at": 9999999999, "released": False,
        }), encoding="utf-8")
        plan_ledger = {
            "schema": PLAN_LEDGER_SCHEMA,
            "plans": {
                "plan-blind": _plan_record(
                    "plan-blind", "r1_blind",
                    _r1("REVIEW-1", "family-a", "FINDING-BLIND",
                        "SECRET_UNSEALED_R1_CLAIM", "CHANGES_REQUESTED")),
                "plan-sealed": _plan_record(
                    "plan-sealed", "changes_requested",
                    _r1("REVIEW-1", "family-b", "FINDING-SEALED",
                        "SECRET_SEALED_CLAIM", "CHANGES_REQUESTED")),
            },
            "receipts": {},
        }
        save_plan_review_ledger(
            self.root / ".synodx" / "plan-cross-review-ledger.json", plan_ledger)

    def _start_server(self):
        self.server, _token = make_dashboard_server(
            self.root, port=0, global_config_path=self.global_path,
            project_config_path=self.project_config, session_token=SESSION_TOKEN,
            registry_path=self.registry,
            device_ledger_path=self.sandbox / "device-ledger.json",
            enable_device_pairing=True, secure_transport=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = "http://127.0.0.1:%s" % self.server.server_port

    def _request(self, path, body=None, token=None, *, bearer=False, raw=None, method=None):
        headers, data = {}, None
        if raw is not None:
            data, headers["Content-Type"] = raw, "application/json"
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            if bearer:
                headers["Authorization"] = "Bearer " + token
            else:
                headers["X-Synodx-Session-Token"] = token
        req = Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=20) as resp:
                return resp.status, resp.read().decode("utf-8")
        except HTTPError as error:
            return error.code, error.read().decode("utf-8")

    def _device(self, path, role, body=None, *, raw=None, method=None):
        return self._request(path, body, self.tokens[role], bearer=True, raw=raw, method=method)

    def _device_wire_bytes(self, path, role, *, timeout=60):
        req = Request(
            self.base_url + path,
            headers={"Authorization": "Bearer " + self.tokens[role]})
        try:
            with urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except HTTPError as error:
            return error.code, error.read()

    def _pair(self, role):
        status, raw = self._request(
            "/api/v1/pair/challenge", {"role": role, "ttl_sec": 60}, SESSION_TOKEN)
        self.assertEqual(status, 200, raw)
        challenge = json.loads(raw)
        body = {
            "challenge_id": challenge["challenge_id"],
            "one_time_code": challenge["one_time_code"],
            "device_label": role,
        }
        status, raw = self._request("/api/v1/pair/complete", body)
        self.assertEqual(status, 200, raw)
        return json.loads(raw)

    def test_get_endpoints_auth_matrix_and_opaque_not_found(self):
        endpoints = (
            "/api/v1/sessions",
            "/api/v1/sessions/s-active",
            "/api/v1/trace/timeline",
            "/api/v1/trace/export",
            "/api/v1/plan-reviews",
            "/api/v1/plan-reviews/plan-blind",
            "/api/v1/plugins",
            "/api/v1/scheduler/app",
        )
        for path in endpoints:
            with self.subTest(path=path):
                self.assertEqual(self._request(path)[0], 403)
                for role in ("viewer", "operator", "owner"):
                    self.assertEqual(self._device(path, role)[0], 200)
        status, raw = self._device("/api/v1/sessions/s-other", "owner")
        self.assertEqual((status, json.loads(raw)["error"]), (404, "session_not_found"))
        status, raw = self._device("/api/v1/sessions/missing-session", "owner")
        self.assertEqual((status, json.loads(raw)["error"]), (404, "session_not_found"))
        status, raw = self._device("/api/v1/plan-reviews/missing-plan", "owner")
        self.assertEqual((status, json.loads(raw)["error"]), (404, "plan_review_not_found"))

    def test_blind_r1_never_leaks_in_plan_reviews_or_trace(self):
        for role in ("viewer", "operator", "owner"):
            with self.subTest(role=role):
                for path in (
                    "/api/v1/plan-reviews",
                    "/api/v1/plan-reviews/plan-blind",
                    "/api/v1/trace/timeline?sources=plan_review",
                    "/api/v1/trace/export?sources=plan_review",
                ):
                    status, raw = self._device(path, role)
                    self.assertEqual(status, 200, raw)
                    self.assertNotIn("SECRET_UNSEALED_R1_CLAIM", raw)
                    self.assertNotIn("FINDING-BLIND", raw)
                status, raw = self._device("/api/v1/plan-reviews/plan-blind", role)
                projection = json.loads(raw)
                self.assertNotIn("r1_submissions", projection)
                if role != "viewer":
                    self.assertTrue(projection["blind_r1_redacted"])
                    self.assertEqual(projection["r1_reviews"], [])

    def test_viewer_redaction_across_trace_scheduler_sessions(self):
        status, raw = self._device("/api/v1/trace/timeline", "viewer")
        self.assertEqual(status, 200)
        for secret in ("pool-secret", "model-secret", "SECRET_TURN_PROMPT", "SECRET_CLAIM_ID"):
            self.assertNotIn(secret, raw)
        status, raw = self._device("/api/v1/trace/export", "viewer")
        self.assertEqual(status, 200)
        for secret in ("pool-secret", "model-secret", "SECRET_TURN_PROMPT", "SECRET_CLAIM_ID"):
            self.assertNotIn(secret, raw)
        status, raw = self._device("/api/v1/scheduler/app", "viewer")
        self.assertEqual(status, 200)
        app = json.loads(raw)
        self.assertTrue(app["viewer_redacted"])
        self.assertEqual(app["lease"], {"state": "disabled", "enabled": False})
        self.assertEqual(app["scheduler_role_binding"]["status_label"], "仅配置保存 · 运行时未接入")
        self.assertIsNone(app["scheduler_role_binding"]["bound_value"])
        self.assertNotIn("pool-secret", raw)
        self.assertNotIn("model-secret", raw)
        status, raw = self._device("/api/v1/sessions/s-active", "viewer")
        self.assertEqual(status, 200)
        for secret in ("pool-secret", "model-secret", "SECRET_SESSION_BODY",
                       "SECRET_TURN_PROMPT", "owner_pid", "SECRET_CLAIM_ID"):
            self.assertNotIn(secret, raw)
        status, raw = self._device("/api/v1/sessions/s-active", "owner")
        self.assertEqual(status, 200)
        self.assertIn("SECRET_SESSION_BODY", raw)
        self.assertIn("SECRET_CLAIM_ID", raw)

    def test_plugins_viewer_strips_paths_and_configs(self):
        status, raw = self._device("/api/v1/plugins", "viewer")
        self.assertEqual(status, 200)
        payload = json.loads(raw)
        row = next(item for item in payload["plugins"] if item["plugin_id"] == "project_spec.trellis")
        self.assertEqual(row["state"], "enabled")
        self.assertGreaterEqual(row["spec_count"], 1)
        self.assertGreaterEqual(row["task_count"], 1)
        self.assertNotIn("SECRET_PLUGIN_CONFIG", raw)
        self.assertNotIn(".trellis/", raw)
        self.assertNotIn("plugin_configs", payload)
        status, raw = self._device("/api/v1/plugins", "owner")
        self.assertEqual(status, 200)
        owner_payload = json.loads(raw)
        self.assertIn("plugin_configs", owner_payload)
        self.assertTrue(owner_payload["trellis_index"]["specs"])

    def _write_terminal_turn_fixture(self, turn_id: str, finished_at_sec: int) -> None:
        from synodx.orchestration.mobile.mobile_task_turn_store import resolve_turn_store_dir

        store_dir = resolve_turn_store_dir(self.root)
        store_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": "mobile-task-turn/1",
            "turn_id": turn_id,
            "project_id": "primary",
            "state": "completed",
            "status": "completed",
            "finished_at": finished_at_sec,
        }
        _write_json(store_dir / f"{turn_id}.json", payload)

    def _assert_viewer_no_sensitive_sentinels(self, raw: str) -> None:
        for sentinel in (
            "pool-secret",
            "model-secret",
            "SECRET_TURN_PROMPT",
            "SECRET_CLAIM_ID",
            "SECRET_SESSION_BODY",
            "SECRET_UNSEALED_R1_CLAIM",
            "SECRET_SEALED_CLAIM",
            "SECRET_PLUGIN_CONFIG",
        ):
            self.assertNotIn(sentinel, raw)

    def _assert_trace_tasks_contract(self, payload: dict) -> tuple[str, str]:
        self.assertEqual(payload.get("schema"), "synodx-trace-tasks/1")
        self.assertTrue(payload.get("visibility_epoch"))
        items = payload.get("items") or []
        self.assertTrue(items)
        first = items[0]
        task_key = first["task_key"]
        run_version = first["run_version"]
        self.assertTrue(task_key)
        self.assertTrue(run_version)
        self.assertEqual(first.get("status"), "succeeded")
        return task_key, run_version

    def test_trace_export_default_and_explicit_page_metadata(self):
        for index in range(3):
            record_dispatch_telemetry(
                self.root, pool="pool-test", model="model-test", role="executor",
                ok=True, dispatch_id=f"export-{index}", now_ts=100 + index,
                project_id="primary")
        status, raw = self._device("/api/v1/trace/export?project=primary", "owner")
        self.assertEqual(status, 200, raw)
        full = json.loads(raw)
        self.assertIs(full["truncated"], False)
        self.assertEqual(full["exported_span_count"], full["total_span_count"])
        self.assertGreaterEqual(full["total_span_count"], 3)
        self.assertTrue(full["projection_revision"])
        status, raw = self._device(
            "/api/v1/trace/export?project=primary&limit=1", "owner")
        self.assertEqual(status, 200, raw)
        page = json.loads(raw)
        self.assertIs(page["truncated"], True)
        self.assertEqual(page["exported_span_count"], 1)
        self.assertEqual(page["total_span_count"], full["total_span_count"])
        self.assertTrue(page["projection_revision"])

    def test_trace_export_rejects_real_span_and_plugin_flow_overflow(self):
        for span_count, flow_count in ((10001, 0), (202, 20100)):
            with self.subTest(spans=span_count, flows=flow_count):
                registry = trace_registry.TraceLaneRegistry()

                def collector(_context):
                    spans = [{"span_id": f"s-{i}", "track_id": "t",
                              "source_kind": "mobile_turn", "source_record_id": f"r-{i}",
                              "status": "ok", "ts_ms": i} for i in range(span_count)]
                    flows = [{"flow_id": f"f-{i}", "relation_type": "depends_on",
                              "from_endpoint_id": "s-0", "to_endpoint_id": f"s-{1+i % 201}",
                              "evidence_version": f"e-{i}"} for i in range(flow_count)]
                    return {"tracks": [{"track_id": "t", "label": "T"}],
                            "spans": spans, "flows": flows}

                registry.register("test.large", collector)
                with mock.patch.object(trace_registry, "default_trace_lane_registry",
                                       return_value=registry):
                    status, raw = self._device(
                        "/api/v1/trace/export?project=primary", "owner")
                self.assertEqual(status, 413, raw)
                self.assertEqual(json.loads(raw)["error"], "trace_scope_too_large")

    def test_trace_routes_pass_isolated_global_config_path(self):
        captured = []
        timeline = {
            "spans": [], "flows": [], "tracks": [], "markers": [],
            "diagnostics": {}, "pagination": {
                "limit": 50, "offset": 0, "total": 0, "next_cursor": None},
        }

        def fake_timeline(*_args, **kwargs):
            captured.append(("timeline", kwargs.get("global_config_path")))
            return dict(timeline)

        def fake_tasks(*_args, **kwargs):
            captured.append(("tasks", kwargs.get("global_config_path")))
            return {"schema": "synodx-trace-tasks/1", "items": [],
                    "pagination": {"limit": 0, "offset": 0, "total": 0}}

        def fake_export(*_args, **kwargs):
            captured.append(("export", kwargs.get("global_config_path")))
            return dict(timeline)

        host_cfg = self.sandbox / "host-home" / ".synodx" / "user-config.json"
        _write_json(host_cfg, {"schema": "user-global-config/1"})
        with mock.patch(
            "synodx.policy.config.layered_config_manager.default_global_config_path",
            return_value=host_cfg,
        ), mock.patch(
            "synodx.interfaces.dashboard.dashboard_session_routes.build_trace_timeline",
            side_effect=fake_timeline,
        ), mock.patch.object(
            trace_registry, "query_trace_tasks", side_effect=fake_tasks,
        ), mock.patch.object(
            trace_registry, "build_trace_timeline_export",
            side_effect=fake_export,
        ):
            statuses = [
                self._device("/api/v1/trace/timeline?project=primary", "owner")[0],
                self._device("/api/v1/trace/tasks?project=primary", "owner")[0],
                self._device("/api/v1/trace/export?project=primary", "owner")[0],
            ]
        self.assertEqual(statuses, [200, 200, 200])
        self.assertEqual(captured, [
            ("timeline", self.global_path),
            ("tasks", self.global_path),
            ("export", self.global_path),
        ])

    def test_trace_export_exact_10000_spans_returns_200_within_20mib(self):
        registry = _registry_with_spans(10000, "span")
        with mock.patch.object(
            trace_registry, "default_trace_lane_registry", return_value=registry
        ):
            status, wire = self._device_wire_bytes(
                "/api/v1/trace/export?project=primary", "owner")
        self.assertEqual(status, 200)
        self.assertLessEqual(len(wire), 20 * 1024 * 1024)
        payload = json.loads(wire.decode("utf-8"))
        self.assertEqual(payload["schema"], "chrome-trace-event/1")
        self.assertEqual(payload["exported_span_count"], 10000)

    def test_trace_export_default_wire_over_20mib_returns_413(self):
        registry = _registry_with_spans(10000, "x" * 920)
        with mock.patch.object(
            trace_registry, "default_trace_lane_registry", return_value=registry
        ):
            status, wire = self._device_wire_bytes(
                "/api/v1/trace/export?project=primary", "owner")
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(wire.decode("utf-8"))["error"],
                         "trace_scope_too_large")

    def test_trace_export_derived_review_overflow_returns_413(self):
        registry = _review_overflow_registry()
        with mock.patch.object(
            trace_registry, "default_trace_lane_registry", return_value=registry
        ):
            status, raw = self._device(
                "/api/v1/trace/export?project=primary", "owner")
        self.assertEqual(status, 413, raw)
        self.assertEqual(json.loads(raw)["error"], "trace_scope_too_large")

    def test_wp_d2_trace_task_contract_failures_and_viewer_guards(self):
        now_sec = int(time.time())
        self._write_terminal_turn_fixture("turn-wp-d2-1", now_sec - 10)
        self._write_terminal_turn_fixture("turn-wp-d2-2", now_sec)
        status, raw = self._device(
            "/api/v1/trace/tasks?project=primary&status=succeeded&limit=1", "owner"
        )
        self.assertEqual(status, 200, raw)
        task_key, run_version = self._assert_trace_tasks_contract(json.loads(raw))
        status, raw = self._device(
            f"/api/v1/trace/timeline?project=primary&scope=task&task_key={task_key}&run_version={run_version}",
            "owner",
        )
        self.assertEqual(status, 200, raw)
        timeline = json.loads(raw)
        self.assertEqual(timeline.get("schema"), "synodx-trace-task-timeline/1")
        self.assertTrue(timeline.get("visibility_epoch"))
        proj_rev = timeline.get("projection_revision", "")
        status, raw = self._device(
            f"/api/v1/trace/export?project=primary&scope=task&task_key={task_key}&run_version={run_version}&projection_revision={proj_rev}&limit=1",
            "owner",
        )
        self.assertEqual(status, 400, raw)
        self.assertEqual(json.loads(raw).get("error"), "invalid_trace_query")
        invalid_queries = (
            f"/api/v1/trace/timeline?scope=task&task_key={task_key}&run_version={run_version}&projection_revision={proj_rev}",
            f"/api/v1/trace/export?scope=task&task_key={task_key}&run_version={run_version}&projection_revision={proj_rev}",
            "/api/v1/trace/tasks?project_id=primary",
            "/api/v1/trace/tasks?project=primary&q=",
            "/api/v1/trace/tasks?project=primary&status=bogus",
        )
        for path in invalid_queries:
            status, raw = self._device(path, "owner")
            self.assertEqual(status, 400, (path, raw))
            self.assertEqual(json.loads(raw).get("error"), "invalid_trace_query")
        for path in (
            "/api/v1/trace/tasks?project=primary&cursor=",
            "/api/v1/trace/tasks?project=primary&cursor=a&cursor=b",
        ):
            status, raw = self._device(path, "owner")
            self.assertEqual(status, 400, (path, raw))
            self.assertEqual(json.loads(raw).get("error"), "invalid_trace_cursor")
        status, raw = self._device(
            f"/api/v1/trace/export?project=primary&scope=task&task_key={task_key}&run_version={run_version}&projection_revision={proj_rev}",
            "owner",
        )
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw).get("schema"), "chrome-trace-event/1")
        self._assert_viewer_trace_guards(task_key, run_version)
        self._assert_trace_selector_and_drift_failures(task_key, run_version)

    def _assert_viewer_trace_guards(self, task_key: str, run_version: str) -> None:
        status, raw = self._device(
            "/api/v1/trace/tasks?project=primary&status=succeeded&limit=1", "viewer"
        )
        self.assertEqual(status, 200, raw)
        self._assert_viewer_no_sensitive_sentinels(raw)
        viewer_tasks = json.loads(raw)
        self.assertEqual(viewer_tasks.get("schema"), "synodx-trace-tasks/1")
        v_item = (viewer_tasks.get("items") or [{}])[0]
        self.assertIsNone(v_item.get("terminal_source"))
        v_key = v_item.get("task_key", task_key)
        v_ver = v_item.get("run_version", run_version)
        status, raw = self._device(
            f"/api/v1/trace/timeline?project=primary&scope=task&task_key={v_key}&run_version={v_ver}&sources=cli_dispatch",
            "viewer",
        )
        self.assertEqual(status, 400, raw)
        self.assertEqual(json.loads(raw).get("error"), "invalid_trace_query")
        status, raw = self._device(
            f"/api/v1/trace/timeline?project=primary&scope=task&task_key={v_key}&run_version={v_ver}",
            "viewer",
        )
        self.assertEqual(status, 200, raw)
        self._assert_viewer_no_sensitive_sentinels(raw)
        status, raw = self._device(
            f"/api/v1/trace/export?project=primary&scope=task&task_key={v_key}&run_version={v_ver}&projection_revision=stale-rev",
            "viewer",
        )
        self.assertIn(status, (400, 409), raw)
        self._assert_viewer_no_sensitive_sentinels(raw)

    def _assert_trace_selector_and_drift_failures(self, task_key: str, run_version: str) -> None:
        bad_queries = (
            "/api/v1/trace/timeline?project=primary&scope=task",
            f"/api/v1/trace/timeline?project=primary&scope=task&task_key={task_key}&task_key={task_key}&run_version={run_version}",
            f"/api/v1/trace/timeline?project=primary&scope=task&task_key=&run_version={run_version}",
        )
        for path in bad_queries:
            status, raw = self._device(path, "owner")
            self.assertEqual(status, 400, (path, raw))
            self.assertEqual(json.loads(raw).get("error"), "invalid_trace_task_selector")
        status, raw = self._device(
            f"/api/v1/trace/timeline?project=other&scope=task&task_key={task_key}&run_version={run_version}",
            "owner",
        )
        self.assertEqual(status, 404, raw)
        self.assertEqual(json.loads(raw).get("error"), "trace_task_not_found")
        status, raw = self._device(
            f"/api/v1/trace/export?project=primary&scope=task&task_key={task_key}&run_version={run_version}&projection_revision=drifted-rev",
            "owner",
        )
        self.assertEqual(status, 409, raw)
        self.assertEqual(json.loads(raw).get("error"), "trace_projection_drift")
        status, raw = self._device("/api/v1/trace/timeline?limit=1", "owner")
        self.assertEqual(status, 200, raw)

    def test_trace_pagination_filter_and_invalid_limit(self):
        status, raw = self._device("/api/v1/trace/timeline?limit=1", "owner")
        self.assertEqual(status, 200)
        page = json.loads(raw)
        self.assertEqual(len(page["spans"]), 1)
        self.assertEqual(page["pagination"]["limit"], 1)
        status, raw = self._device(
            "/api/v1/trace/timeline?sources=session_ledger", "owner")
        self.assertEqual(status, 200)
        filtered = json.loads(raw)
        self.assertTrue(filtered["spans"])
        self.assertEqual({span["source_kind"] for span in filtered["spans"]}, {"session_ledger"})
        status, raw = self._device("/api/v1/trace/timeline?limit=bad", "owner")
        self.assertEqual((status, json.loads(raw)["error"]), (400, "invalid_limit"))

    def test_trace_session_ledger_status_truth_for_operator_and_viewer(self):
        sessions = {
            "s-active": {"status": "active"},
            "s-paused": {"status": "paused"},
            "s-failed": {"status": "failed"},
            "s-completed": {"status": "completed"},
            "s-unknown": {},
        }
        ledger = {
            "schema": SESSION_LEDGER_SCHEMA,
            "sessions": {
                session_id: {
                    "session_id": session_id, "project_id": "primary",
                    "pool": "pool-secret", "model": "model-secret",
                    "permission_set": "readonly", "revision": "rev-1",
                    "registered_at": 1_700_000_000 + index,
                    **extra,
                }
                for index, (session_id, extra) in enumerate(sessions.items())
            },
            "links": [], "messages": [], "intents": [], "policy": None,
        }
        save_session_ledger(
            self.root / ".synodx" / "session-ledger.json", ledger)
        expected = {
            "s-active": "running", "s-paused": "paused",
            "s-failed": "failed", "s-completed": "ok",
            "s-unknown": "unknown",
        }
        for role in ("operator", "viewer"):
            with self.subTest(role=role):
                status, raw = self._device(
                    "/api/v1/trace/timeline?sources=session_ledger", role)
                self.assertEqual(status, 200, raw)
                payload = json.loads(raw)
                spans = {
                    span["source_record_id"]: span
                    for span in payload["spans"]
                    if span["source_kind"] == "session_ledger"
                }
                self.assertEqual(
                    {sid: span["status"] for sid, span in spans.items()},
                    expected)
                if role == "viewer":
                    for span in spans.values():
                        self.assertNotIn("raw_detail", span)

    def test_gc_plan_and_apply_authorization_digest_and_receipt(self):
        self.assertEqual(self._device("/api/v1/gc/plan", "viewer", {})[0], 403)
        status, raw = self._device("/api/v1/gc/plan", "operator", {})
        self.assertEqual(status, 200, raw)
        plan = json.loads(raw)
        self.assertTrue(self.gc_target.exists())
        self.assertTrue(plan["plan_digest"])
        self.assertEqual(len(plan["gc_candidates"]), 1)
        self.assertEqual(plan["reclaimable_bytes"], 32)
        status, raw = self._device("/api/v1/gc/plan", "operator", {})
        self.assertEqual(json.loads(raw)["plan_digest"], plan["plan_digest"])
        digest = plan["plan_digest"]
        self.assertEqual(self._device("/api/v1/gc/apply", "viewer", {"plan_digest": digest})[0], 403)
        self.assertEqual(self._device("/api/v1/gc/apply", "operator", {"plan_digest": digest})[0], 403)
        status, raw = self._device("/api/v1/gc/apply", "owner", {})
        self.assertEqual((status, json.loads(raw)["error"]), (400, "plan_digest_required"))
        status, raw = self._device("/api/v1/gc/apply", "owner", {"plan_digest": "0" * 64})
        self.assertEqual((status, json.loads(raw)["error"]), (409, "gc_plan_digest_mismatch"))
        self.assertTrue(self.gc_target.exists())
        status, raw = self._device("/api/v1/gc/apply", "owner", {"plan_digest": digest})
        self.assertEqual(status, 200, raw)
        receipt = json.loads(raw)
        self.assertEqual(receipt["receipt"]["schema"], "runtime-gc-receipt/1")
        self.assertEqual(receipt["deleted_count"], 1)
        self.assertFalse(self.gc_target.exists())
        self.assertTrue((self.root / "coordination" / ".runtime" / "toolchains" / "keep.txt").is_file())

    def test_gc_apply_rejects_disabled_policy(self):
        doc = json.loads(self.global_path.read_text(encoding="utf-8"))
        doc["runtime_gc_policy"] = {"enabled": False}
        self.global_path.write_text(json.dumps(doc), encoding="utf-8")
        status, raw = self._device("/api/v1/gc/plan", "owner", {})
        self.assertEqual(status, 200, raw)
        digest = json.loads(raw)["plan_digest"]
        status, raw = self._device("/api/v1/gc/apply", "owner", {"plan_digest": digest})
        self.assertEqual((status, json.loads(raw)["error"]), (409, "gc_policy_disabled"))
        self.assertTrue(self.gc_target.exists())

    def test_projects_onboard_owner_only_and_observe_initial_mode(self):
        repo = self.sandbox / "external-repo"
        repo.mkdir()
        (repo / "README.md").write_text("# external\n", encoding="utf-8")
        for role in ("viewer", "operator"):
            status, _raw = self._device(
                "/api/v1/projects/onboard", role,
                {"target_root": str(repo), "mode": "observe"})
            self.assertEqual(status, 403)
        status, raw = self._device(
            "/api/v1/projects/onboard", "owner", {"target_root": str(repo), "mode": "active"})
        self.assertEqual((status, json.loads(raw)["error"]), (403, "initial_onboard_must_be_observe"))
        status, raw = self._device(
            "/api/v1/projects/onboard", "owner", {"target_root": str(repo), "mode": "observe"})
        self.assertEqual(status, 200, raw)
        payload = json.loads(raw)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["onboard"]["mode"], "observe")
        self.assertIn(repo.name, [item["project_id"] for item in payload["projects"]])

    def test_projects_inspect_uses_global_allowlist_only(self):
        inside = self.allowed_root / "repo-inside"
        inside.mkdir()
        (inside / "README.md").write_text("# inside\n", encoding="utf-8")
        outside = self.sandbox / "repo-outside"
        outside.mkdir()
        for role in ("viewer", "operator"):
            status, _raw = self._device(
                "/api/v1/projects/inspect", role, {"target_root": str(inside)})
            self.assertEqual(status, 403)
        status, raw = self._device(
            "/api/v1/projects/inspect", "owner", {"target_root": str(outside)})
        self.assertEqual((status, json.loads(raw)["error"]), (403, "import_root_not_allowed"))
        status, raw = self._device(
            "/api/v1/projects/inspect", "owner", {"target_root": str(inside)})
        self.assertEqual(status, 200, raw)
        payload = json.loads(raw)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["inspection"]["allowed_root_scope"], "allowed_import_root")
        self.assertFalse(payload["inspection"]["ownership_conflict"])
        self.assertIn("zero_intrusion_eligible", payload["inspection"])

    def test_projects_import_remote_auth_blocks_and_observe_receipt(self):
        clones = self.allowed_root / "clones"
        clones.mkdir()
        outside_parent = self.sandbox / "outside-clones"
        outside_parent.mkdir()
        for role in ("viewer", "operator"):
            status, _raw = self._device("/api/v1/projects/import-remote", role, {
                "repo_url": "https://github.com/org/repo.git",
                "dest_parent": str(clones),
            })
            self.assertEqual(status, 403)
        blocked = (
            ("https://evil.example/org/repo.git", clones, "remote_host_not_allowed"),
            ("file:///etc/passwd", clones, "remote_scheme_not_allowed"),
            ("https://github.com/org/repo.git", outside_parent, "import_root_not_allowed"),
        )
        for url, parent, code in blocked:
            status, raw = self._device("/api/v1/projects/import-remote", "owner", {
                "repo_url": url, "dest_parent": str(parent),
            })
            self.assertEqual((status, json.loads(raw)["error"]), (403, code))
            self.assertNotIn("evil.example", raw)
        existing = clones / "repo"
        existing.mkdir()
        status, raw = self._device("/api/v1/projects/import-remote", "owner", {
            "repo_url": "https://github.com/org/repo.git", "dest_parent": str(clones),
        })
        self.assertEqual((status, json.loads(raw)["error"]), (409, "import_dest_already_exists"))
        fake = {
            "project_id": "repo", "mode": "observe", "mount_mode": "observe",
            "target_root": str(existing), "onboarding_status": "created",
        }
        with mock.patch.object(control_routes, "import_remote_project", return_value=fake) as imported:
            status, raw = self._device("/api/v1/projects/import-remote", "owner", {
                "repo_url": "https://github.com/org/repo.git", "dest_parent": str(clones),
                "dest_name": "repo-copy",
            })
        self.assertEqual(status, 200, raw)
        payload = json.loads(raw)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["mount_mode"], "observe")
        self.assertEqual(payload["import"]["project_id"], "repo")
        self.assertIn("projects", payload)
        kwargs = imported.call_args.kwargs
        self.assertEqual(kwargs["allowed_import_roots"], [str(self.allowed_root)])
        self.assertEqual(kwargs["allowed_remote_hosts"], ["github.com"])
        self.assertEqual(kwargs["registry_path"], self.registry)

    def test_global_security_allowlist_patch_requires_owner(self):
        cases = (
            ("allowed_import_roots", [str(self.allowed_root)]),
            ("allowed_remote_hosts", ["github.com", "example.org"]),
        )
        for field, value in cases:
            with self.subTest(field=field):
                view = load_effective_config(
                    self.root, global_config_path=self.global_path,
                    project_config_path=self.project_config)
                body = {
                    "target_scope": "global", "patch": {field: value},
                    "expected_sha256": view["global_sha256"],
                }
                status, raw = self._device("/api/v1/config/apply", "operator", body)
                self.assertEqual((status, json.loads(raw)["error"]), (403, "owner_required"))
                status, raw = self._device("/api/v1/config/apply", "owner", body)
                self.assertEqual(status, 200, raw)
                self.assertTrue(json.loads(raw)["applied"])

    def test_loopback_unpaired_posts_require_session_token(self):
        server, _token = make_dashboard_server(
            self.root, port=0, global_config_path=self.global_path,
            project_config_path=self.project_config, session_token=SESSION_TOKEN,
            registry_path=self.registry,
            device_ledger_path=self.sandbox / "inactive-device-ledger.json",
            enable_device_pairing=False)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.addCleanup(stop)
        base = "http://127.0.0.1:%s" % server.server_port

        def post(path, body=None, session=None):
            headers = {"Content-Type": "application/json"} if body is not None else {}
            if session:
                headers["X-Synodx-Session-Token"] = session
            data = None if body is None else json.dumps(body).encode("utf-8")
            req = Request(base + path, data=data, headers=headers, method="POST")
            try:
                with urlopen(req, timeout=20) as resp:
                    return resp.status, resp.read().decode("utf-8")
            except HTTPError as error:
                return error.code, error.read().decode("utf-8")

        for path in ("/api/v1/gc/plan", "/api/v1/gc/apply", "/api/v1/plugins/toggle"):
            with self.subTest(path=path):
                status, raw = post(path, {})
                self.assertEqual((status, json.loads(raw)["error"]), (403, "forbidden_csrf_token"))
        status, raw = post("/api/v1/gc/plan", {}, SESSION_TOKEN)
        self.assertEqual(status, 200, raw)

    def test_plugins_toggle_owner_cas_and_role_projection(self):
        view = load_effective_config(
            self.root, global_config_path=self.global_path,
            project_config_path=self.project_config)
        project_sha = view["project_sha256"]
        for role, is_viewer in (("viewer", True), ("operator", False), ("owner", False)):
            with self.subTest(role=role):
                status, raw = self._device("/api/v1/plugins", role)
                self.assertEqual(status, 200, raw)
                payload = json.loads(raw)
                self.assertEqual(payload["role"], role)
                self.assertEqual(payload["viewer"], is_viewer)
                self.assertEqual(payload["redacted"], is_viewer)
                if is_viewer:
                    self.assertNotIn("project_sha256", payload)
                else:
                    self.assertEqual(payload["project_sha256"], project_sha)
                    trellis = next(row for row in payload["plugins"]
                                   if row["plugin_id"] == "project_spec.trellis")
                    self.assertEqual(trellis["version"], project_sha)
                    self.assertEqual(trellis["etag"], project_sha)
                    self.assertTrue(trellis["indexed_files"])
        base = {"plugin_id": "project_spec.trellis", "enabled": False,
                "expected_sha256": project_sha}
        for role in ("viewer", "operator"):
            self.assertEqual(self._device("/api/v1/plugins/toggle", role, base)[0], 403)
        no_sha = {"plugin_id": "project_spec.trellis", "enabled": False}
        status, raw = self._device("/api/v1/plugins/toggle", "owner", no_sha)
        self.assertEqual((status, json.loads(raw)["error"]), (400, "expected_sha256_required"))
        stale = {**base, "expected_sha256": "0" * 64}
        status, raw = self._device("/api/v1/plugins/toggle", "owner", stale)
        self.assertEqual((status, json.loads(raw)["error"]), (409, "config_cas_conflict"))
        raw_body = b'{"pad":"' + b"x" * (MAX_JSON_BODY_BYTES + 64) + b'"}'
        status, raw = self._device("/api/v1/plugins/toggle", "owner", raw=raw_body)
        self.assertEqual((status, json.loads(raw)["error"]), (413, "payload_too_large"))
        status, raw = self._device("/api/v1/plugins/toggle", "owner", base)
        self.assertEqual(status, 200, raw)
        enabled = {**base, "enabled": True, "expected_sha256": json.loads(raw)["applied_sha256"]}
        status, raw = self._device("/api/v1/plugins/toggle", "owner", enabled)
        self.assertEqual(status, 200, raw)
        payload = json.loads(raw)
        self.assertIn("project_spec.trellis", payload["enabled_plugins"])
        disabled = {**enabled, "enabled": False, "expected_sha256": payload["applied_sha256"]}
        status, raw = self._device("/api/v1/plugins/toggle", "owner", disabled)
        self.assertEqual(status, 200, raw)
        final = json.loads(raw)
        self.assertNotIn("project_spec.trellis", final["enabled_plugins"])

    def test_oversized_post_bodies_return_413_payload_too_large(self):
        raw_body = b'{"pad":"' + b"x" * (MAX_JSON_BODY_BYTES + 64) + b'"}'
        paths = (
            "/api/v1/projects/onboard",
            "/api/v1/projects/inspect",
            "/api/v1/projects/import-remote",
            "/api/v1/gc/plan",
            "/api/v1/gc/apply",
        )
        for path in paths:
            with self.subTest(path=path):
                status, raw = self._device(path, "owner", raw=raw_body)
                self.assertEqual(status, 413, raw)
                self.assertEqual(json.loads(raw)["error"], "payload_too_large")

    def _raw_post(self, path, content_length, body, *, token=SESSION_TOKEN):
        """Send a hand-built POST so Content-Length can disagree with the body."""
        host, port = '127.0.0.1', self.server.server_port
        conn = socket.create_connection((host, port), timeout=10)
        try:
            head = (
                f"POST {path} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {content_length}\r\n"
                f"X-Synodx-Session-Token: {token}\r\n"
                "Connection: close\r\n\r\n"
            ).encode('ascii')
            conn.sendall(head + body)
            conn.shutdown(socket.SHUT_WR)
            chunks = []
            while True:
                block = conn.recv(65536)
                if not block:
                    break
                chunks.append(block)
            return b''.join(chunks).decode('utf-8', errors='replace')
        finally:
            conn.close()

    def test_413_stress_twenty_consecutive_oversized_posts(self):
        raw_body = b'{"pad":"' + b"x" * (MAX_JSON_BODY_BYTES + 1024) + b'"}'
        for index in range(20):
            with self.subTest(index=index):
                status, raw = self._device('/api/v1/gc/plan', 'owner', raw=raw_body)
                self.assertEqual((status, json.loads(raw)['error']),
                                 (413, 'payload_too_large'))

    def test_413_truncated_oversized_request(self):
        declared = MAX_JSON_BODY_BYTES + 1024
        response = self._raw_post('/api/v1/gc/plan', declared, b'{}')
        self.assertIn('413', response.splitlines()[0])
        self.assertIn('"error": "payload_too_large"', response)

    def test_413_truncated_oversized_request_open_write_half_returns_fast(self):
        declared = MAX_JSON_BODY_BYTES + 1024
        host, port = '127.0.0.1', self.server.server_port
        conn = socket.create_connection((host, port), timeout=10)
        self.addCleanup(conn.close)
        head = (
            "POST /api/v1/plugins/toggle HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {declared}\r\n"
            f"Authorization: Bearer {self.tokens['owner']}\r\n"
            "Connection: close\r\n\r\n"
        ).encode('ascii')
        conn.sendall(head + b'{"pad":"' + b'x' * 16)
        started = time.monotonic()
        conn.settimeout(5)
        buffer = b''
        while b'\r\n\r\n' not in buffer:
            block = conn.recv(4096)
            if not block:
                break
            buffer += block
        response_head, _sep, body = buffer.partition(b'\r\n\r\n')
        content_length = 0
        for line in response_head.split(b'\r\n')[1:]:
            if line.lower().startswith(b'content-length:'):
                content_length = int(line.split(b':', 1)[1].strip())
        while len(body) < content_length:
            block = conn.recv(4096)
            if not block:
                break
            body += block
        elapsed = time.monotonic() - started
        self.assertIn(b'413', response_head.splitlines()[0])
        self.assertIn(b'"error": "payload_too_large"', body)
        self.assertLess(elapsed, 0.4)

    def test_413_body_larger_than_drain_cap(self):
        raw_body = b'{"pad":"' + b"x" * (MAX_JSON_BODY_BYTES + 65536 + 1024) + b'"}'
        status, raw = self._device('/api/v1/gc/plan', 'owner', raw=raw_body)
        self.assertEqual((status, json.loads(raw)['error']),
                         (413, 'payload_too_large'))

    def test_normal_post_succeeds_after_413(self):
        raw_body = b'{"pad":"' + b"x" * (MAX_JSON_BODY_BYTES + 1024) + b'"}'
        status, raw = self._device('/api/v1/gc/plan', 'owner', raw=raw_body)
        self.assertEqual(status, 413, raw)
        status, raw = self._device('/api/v1/gc/plan', 'owner', {})
        self.assertEqual(status, 200, raw)


class TraceAnalyticsClosureRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.sandbox = Path(self.temp.name)
        self.root = self.sandbox / "primary"
        self.root.mkdir()
        (self.root / "coordination").mkdir()
        self.global_path = self.sandbox / "global-config.json"
        self.project_config = self.root / "coordination" / "project-config.json"
        self.registry = self.sandbox / "registry.json"
        self.global_path.write_text(json.dumps({
            "schema": "user-global-config/1",
            "pool_gates": {"pool-secret": True},
            "pool_usage_weights": {"pool-secret": 1.0},
        }), encoding="utf-8")
        self.project_config.write_text(json.dumps({
            "schema": "project-coop-config/1",
            "project_id": "primary",
            "mode": "observe",
        }), encoding="utf-8")
        self.server, _token = make_dashboard_server(
            self.root, port=0, global_config_path=self.global_path,
            project_config_path=self.project_config, session_token=SESSION_TOKEN,
            registry_path=self.registry,
            device_ledger_path=self.sandbox / "device-ledger.json",
            enable_device_pairing=True, secure_transport=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = "http://127.0.0.1:%s" % self.server.server_port
        self.tokens = {role: self._pair(role)["device_token"]
                       for role in ("viewer", "owner")}

    def tearDown(self):
        server, thread = self.server, self.thread
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)

    def _request(self, path, body=None, token=None, *, bearer=False):
        headers, data = {}, None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            if bearer:
                headers["Authorization"] = "Bearer " + token
            else:
                headers["X-Synodx-Session-Token"] = token
        req = Request(self.base_url + path, data=data, headers=headers)
        try:
            with urlopen(req, timeout=20) as resp:
                return resp.status, resp.read().decode("utf-8")
        except HTTPError as error:
            return error.code, error.read().decode("utf-8")

    def _device(self, path, role, body=None):
        return self._request(path, body, self.tokens[role], bearer=True)

    def _pair(self, role):
        status, raw = self._request(
            "/api/v1/pair/challenge", {"role": role, "ttl_sec": 60},
            SESSION_TOKEN)
        self.assertEqual(status, 200, raw)
        challenge = json.loads(raw)
        status, raw = self._request("/api/v1/pair/complete", {
            "challenge_id": challenge["challenge_id"],
            "one_time_code": challenge["one_time_code"],
            "device_label": role,
        })
        self.assertEqual(status, 200, raw)
        return json.loads(raw)

    def _wait_for(self, condition, timeout=2.5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = condition()
            if value:
                return value
            time.sleep(0.02)
        return condition()

    def test_plan_reviews_aggregation_pagination_and_role_isolation(self):
        for index in range(33):
            plan_id = f"plan-{index:02d}"
            sha = f"{index + 1:064x}"[-64:]
            state = "r1_blind" if index == 0 else "approved"
            claim = "SECRET_REQ_BLIND_CLAIM" if index == 0 else None
            record = _sha_record(plan_id, sha, state, 1000 + index, claim)
            receipt = _receipt(plan_id, sha) if state == "approved" else None
            _write_request_dir(
                self.root, f"req-{index:02d}", {plan_id: record}, receipt, index)
        status, raw = self._device(
            "/api/v1/plan-reviews?offset=0&limit=10", "owner")
        self.assertEqual(status, 200, raw)
        page = json.loads(raw)
        self.assertEqual(page["schema"], "plan-cross-review-projection/1")
        self.assertEqual(page["plan_count"], 33)
        self.assertEqual(len(page["plans"]), 10)
        self.assertEqual(page["plans"][0]["plan_id"], "plan-32")
        self.assertTrue(page["complete_scan"])
        pagination = page["pagination"]
        self.assertEqual(pagination["total_plans"], 33)
        self.assertEqual(pagination["scanned_dirs"], 33)
        self.assertEqual(pagination["total_request_dirs"], 33)
        self.assertTrue(pagination["has_more"])
        self.assertEqual(pagination["next_offset"], 10)
        status, raw = self._device(
            "/api/v1/plan-reviews?offset=30&limit=10", "owner")
        self.assertEqual(status, 200, raw)
        tail = json.loads(raw)
        self.assertEqual([item["plan_id"] for item in tail["plans"]],
                         ["plan-02", "plan-01", "plan-00"])
        self.assertFalse(tail["pagination"]["has_more"])
        self.assertIsNone(tail["pagination"]["next_offset"])
        for query in ("offset=-1", "offset=abc", "limit=0", "limit=129", "limit=x"):
            status, raw = self._device("/api/v1/plan-reviews?" + query, "owner")
            self.assertEqual(
                (status, json.loads(raw)["error"]),
                (400, "invalid_pagination"), (query, raw))
        for role in ("owner", "viewer"):
            status, raw = self._device("/api/v1/plan-reviews?limit=40", role)
            self.assertEqual(status, 200, raw)
            self.assertNotIn("SECRET_REQ_BLIND_CLAIM", raw)
            self.assertNotIn("FINDING-plan-00", raw)
            payload = json.loads(raw)
            blind = next(item for item in payload["plans"]
                         if item["plan_id"] == "plan-00")
            self.assertTrue(blind["conflicting"] is False)
            if role == "viewer":
                self.assertTrue(blind["has_approval_receipt"] is False)
                self.assertEqual(payload["conflicting_plan_ids"], [])
                self.assertNotIn("r1_submissions", blind)
                self.assertNotIn("plan-review-ledger.json", raw)
            else:
                self.assertTrue(blind["blind_r1_redacted"])
                self.assertEqual(blind["r1_reviews"], [])
                approved = next(item for item in payload["plans"]
                                if item["plan_id"] == "plan-32")
                self.assertTrue(approved["has_approval_receipt"])
                self.assertIn("approval_receipt", approved)

    def test_plan_review_conflict_detail_and_exact_sha(self):
        sha_a, sha_b = "a" * 64, "b" * 64
        record_a = _sha_record("plan-conflict", sha_a, finalized_at=1000)
        record_a["source_path"] = "SECRET_PLAN_SOURCE_PATH"
        record_b = _sha_record("plan-conflict", sha_b, finalized_at=2000)
        _write_request_dir(
            self.root, "req-a", {"plan-conflict": record_a},
            _receipt("plan-conflict", sha_a, note="SECRET_RECEIPT_NOTE"), 0)
        _write_request_dir(
            self.root, "req-b", {"plan-conflict": record_b},
            _receipt("plan-conflict", sha_b), 1)
        status, raw = self._device("/api/v1/plan-reviews", "owner")
        self.assertEqual(status, 200, raw)
        listing = json.loads(raw)
        self.assertEqual(listing["conflicting_plan_ids"], ["plan-conflict"])
        self.assertEqual(listing["conflicting_plan_count"], 1)
        self.assertTrue(all(item["conflicting"] for item in listing["plans"]))
        status, raw = self._device("/api/v1/plan-reviews", "viewer")
        self.assertEqual(status, 200, raw)
        viewer_list = json.loads(raw)
        self.assertEqual(viewer_list["conflicting_plan_ids"], [])
        self.assertEqual(viewer_list["conflicting_plan_count"], 1)
        for role in ("owner", "viewer"):
            status, raw = self._device(
                "/api/v1/plan-reviews/plan-conflict", role)
            self.assertEqual(status, 200, raw)
            body = json.loads(raw)
            self.assertEqual(body["schema"], "plan-cross-review-detail/1")
            self.assertIsNone(body["plan"])
            self.assertTrue(body["complete_scan"])
            self.assertTrue(body["ambiguous_plan_id"])
            self.assertEqual(body["conflicting_version_count"], 2)
            self.assertIn("plan_id_version_conflict",
                          body["diagnostics"]["warnings"])
            if role == "viewer":
                self.assertEqual(body["conflicting_plan_sha256s"], [])
                self.assertNotIn(sha_a, raw)
                self.assertNotIn("SECRET_RECEIPT_NOTE", raw)
                self.assertNotIn("SECRET_PLAN_SOURCE_PATH", raw)
            else:
                self.assertEqual(body["conflicting_plan_sha256s"],
                                 sorted([sha_a, sha_b]))
            status, raw = self._device(
                f"/api/v1/plan-reviews/plan-conflict?plan_sha256={sha_a}", role)
            self.assertEqual(status, 200, raw)
            exact = json.loads(raw)
            self.assertEqual(exact["plan_sha256"], sha_a)
            self.assertTrue(exact["complete_scan"])
            self.assertTrue(exact["has_approval_receipt"])
            if role == "viewer":
                self.assertNotIn("approval_receipt", exact)
                self.assertNotIn("SECRET_RECEIPT_NOTE", raw)
                self.assertNotIn("SECRET_PLAN_SOURCE_PATH", raw)
            else:
                self.assertEqual(
                    exact["source_path"], "SECRET_PLAN_SOURCE_PATH")
                self.assertIn("approval_receipt", exact)
            status, raw = self._device(
                "/api/v1/plan-reviews/plan-conflict?plan_sha256=" + "f" * 64,
                role)
            self.assertEqual(status, 404, raw)
            missing = json.loads(raw)
            self.assertEqual(missing["error"], "plan_not_found")
            self.assertEqual(missing["code"], "plan_not_found")
            self.assertFalse(missing["scan_incomplete"])
            self.assertTrue(missing["complete_scan"])

    def test_truncated_scan_fail_closed_owner_and_viewer(self):
        sha_a, sha_b = "a" * 64, "b" * 64
        _write_request_dir(
            self.root, "req-0",
            {"plan-trunc": _sha_record("plan-trunc", sha_a, finalized_at=3000)},
            _receipt("plan-trunc", sha_a), 0)
        _write_request_dir(self.root, "req-1", None, None, 1)
        _write_request_dir(
            self.root, "req-2",
            {"plan-trunc": _sha_record("plan-trunc", sha_b, finalized_at=2000)},
            _receipt("plan-trunc", sha_b), 2)
        options = self.server.coop_state["snapshot_options"]
        options["plan_review_max_total_dirs"] = 2
        for role in ("owner", "viewer"):
            status, raw = self._device("/api/v1/plan-reviews/plan-trunc", role)
            self.assertEqual(status, 200, raw)
            body = json.loads(raw)
            self.assertIsNone(body["plan"])
            self.assertFalse(body["complete_scan"])
            self.assertTrue(body["unverified_plan_id_uniqueness"])
            self.assertFalse(body["ambiguous_plan_id"])
            self.assertEqual(body["matched_version_count"], 1)
            self.assertIn("plan_ledger_scan_truncated",
                          body["diagnostics"]["warnings"])
            self.assertIn("unverified_plan_id_uniqueness",
                          body["diagnostics"]["warnings"])
            if role == "viewer":
                self.assertEqual(body["matched_plan_sha256s"], [])
                self.assertNotIn(sha_a, raw)
            else:
                self.assertEqual(body["matched_plan_sha256s"], [sha_a])
            status, raw = self._device(
                f"/api/v1/plan-reviews/plan-trunc?plan_sha256={sha_a}", role)
            self.assertEqual(status, 200, raw)
            exact = json.loads(raw)
            self.assertEqual(exact["plan_sha256"], sha_a)
            self.assertFalse(exact["complete_scan"])
            status, raw = self._device(
                f"/api/v1/plan-reviews/plan-trunc?plan_sha256={sha_b}", role)
            self.assertEqual(status, 404, raw)
            missing = json.loads(raw)
            self.assertEqual(missing["error"],
                             "plan_not_found_in_scanned_window")
            self.assertEqual(missing["code"],
                             "plan_not_found_in_scanned_window")
            self.assertTrue(missing["scan_incomplete"])
            self.assertFalse(missing["complete_scan"])
            status, raw = self._device(
                f"/api/v1/plan-reviews/plan-trunc?plan_sha256={'c' * 64}", role)
            self.assertEqual(status, 404, raw)
            self.assertEqual(
                json.loads(raw)["error"], "plan_not_found_in_scanned_window")
        options["plan_review_max_total_dirs"] = 512
        for role in ("owner", "viewer"):
            status, raw = self._device(
                f"/api/v1/plan-reviews/plan-trunc?plan_sha256={'c' * 64}", role)
            self.assertEqual(status, 404, raw)
            complete = json.loads(raw)
            self.assertEqual(complete["error"], "plan_not_found")
            self.assertFalse(complete["scan_incomplete"])
            self.assertTrue(complete["complete_scan"])

    def test_trace_order_validation_and_viewer_four_entry_sentinel(self):
        record_dispatch_telemetry(
            self.root, pool="pool-secret", model="model-secret", role="executor",
            ok=True, dispatch_id="dispatch-old", now_ts=100, project_id="primary")
        record_dispatch_telemetry(
            self.root, pool="pool-secret", model="model-secret", role="executor",
            ok=True, dispatch_id="dispatch-new", now_ts=200, project_id="primary")
        _write_request_dir(self.root, "req-blind", {
            "plan-secret-blind": _sha_record(
                "plan-secret-blind", PLAN_SHA, "r1_blind", 2000,
                "SECRET_UNSEALED_CLAIM")}, None, 0)
        status, raw = self._device("/api/v1/trace/timeline?order=latest", "owner")
        self.assertEqual(status, 200, raw)
        latest_ids = [span["source_record_id"]
                      for span in json.loads(raw)["spans"]
                      if span["source_kind"] == "cli_dispatch"]
        self.assertLess(latest_ids.index("dispatch-new"),
                        latest_ids.index("dispatch-old"))
        status, raw = self._device("/api/v1/trace/timeline?order=asc", "owner")
        self.assertEqual(status, 200, raw)
        asc_ids = [span["source_record_id"]
                   for span in json.loads(raw)["spans"]
                   if span["source_kind"] == "cli_dispatch"]
        self.assertLess(asc_ids.index("dispatch-old"),
                        asc_ids.index("dispatch-new"))
        status, raw = self._device("/api/v1/trace/export?order=latest", "owner")
        self.assertEqual(status, 200, raw)
        events = json.loads(raw)["traceEvents"]
        export_ids = [event.get("args", {}).get("source_record_id")
                      for event in events
                      if event.get("ph") in ("X", "i")
                      and "source_record_id" in event.get("args", {})]
        self.assertLess(export_ids.index("dispatch-new"),
                        export_ids.index("dispatch-old"))
        for path in ("/api/v1/trace/timeline?order=bad",
                     "/api/v1/trace/export?order=sideways"):
            status, raw = self._device(path, "owner")
            self.assertEqual((status, json.loads(raw)["error"]),
                             (400, "invalid_trace_order"), path)
        viewer_paths = (
            "/api/v1/sessions",
            "/api/v1/trace/timeline?order=latest",
            "/api/v1/trace/export?order=latest",
            "/api/v1/plan-reviews",
            "/api/v1/plan-reviews/plan-secret-blind",
        )
        for path in viewer_paths:
            status, raw = self._device(path, "viewer")
            self.assertEqual(status, 200, (path, raw))
            for sentinel in ("pool-secret", "model-secret",
                             "SECRET_UNSEALED_CLAIM", "FINDING-plan-secret-blind"):
                self.assertNotIn(sentinel, raw, (path, sentinel))

    def test_analytics_watched_exec_and_redaction_whitelist(self):
        now = int(time.time())
        record_dispatch_telemetry(
            self.root, pool="pool-cli", model="model-cli", role="executor",
            ok=True, dispatch_id="cli-1", now_ts=now, project_id="primary",
            credit_multiplier=0.0,
            cost_estimate={"usage_source": "runtime_reported",
                           "cost_source": "pricing_table", "cost_usd": 1.25,
                           "input_tokens": 10},
            token_usage={"usage_source": "runtime_reported", "input_tokens": 11,
                         "output_tokens": 7, "total_tokens": 18})
        record_dispatch_telemetry(
            self.root, pool="watched-pool-secret", model="watched-model-secret",
            role="executor", ok=True, dispatch_id="watch-1", now_ts=now,
            project_id="primary", source_kind="watched_exec",
            turn_id="watched-task-1", duration_ms=42,
            cost_estimate={"usage_source": "runtime_reported",
                           "cost_source": "pricing_table", "cost_usd": 999.99,
                           "input_tokens": 9999},
            token_usage={"usage_source": "runtime_reported",
                         "input_tokens": 9999, "output_tokens": 9999,
                         "total_tokens": 19998})
        records = snapshot_service._load_filtered_telemetry(
            self.root, 30, None, None, "all")
        self.assertEqual(len(records), 1)
        self.assertNotEqual(records[0].get("source_kind"), "watched_exec")
        obs = snapshot_service.build_cost_quota_observability(
            self.root, window_days=30, source_kind="all")
        self.assertEqual(obs["cost_summary"]["total_count"], 1)
        self.assertEqual(obs["token_summary"]["total_count"], 1)
        status, raw = self._device(
            "/api/v1/control-center/analytics?source_kind=watched_exec", "owner")
        self.assertEqual(status, 200, raw)
        watched = json.loads(raw)
        self.assertEqual(watched["source_kind"], "watched_exec")
        self.assertEqual(watched["project_id"], "primary")
        status, raw = self._device(
            "/api/v1/control-center/analytics?source_kind=all", "owner")
        self.assertEqual(status, 200, raw)
        combined = json.loads(raw)
        self.assertEqual(combined["project_id"], "primary")
        self.assertEqual(combined["overall"]["attempts"], 1)
        self.assertEqual(combined["cost_summary"]["total_count"], 1)
        self.assertEqual(combined["token_summary"]["total_count"], 1)
        self.assertNotIn("999.99", raw)
        status, raw = self._device(
            "/api/v1/control-center/analytics?source_kind=all", "viewer")
        self.assertEqual(status, 200, raw)
        viewer_payload = json.loads(raw)
        self.assertEqual(viewer_payload["by_pool"], [])
        self.assertEqual(viewer_payload["by_model"], [])
        self.assertEqual(set(viewer_payload["task_summary"]), {
            "completed_tasks", "succeeded_tasks", "failed_tasks",
            "in_progress_tasks", "cancelled_tasks", "task_success_rate",
            "p50_task_duration_ms", "audit_calls", "audit_succeeded",
            "audit_failed", "free_share_known_count", "free_share_total_known",
            "known_free_call_share"})
        self.assertEqual(set(viewer_payload["watched_exec_runs"]), {
            "total", "succeeded", "failed", "timed_out", "cancelled",
            "p50_duration_ms"})
        redacted = redact_analytics_for_viewer({
            "task_summary": {"completed_tasks": 2, "task_success_rate": None,
                             "secret": "SECRET_STAT", "watched_exec_runs": {}},
            "watched_exec_runs": {"total": 3, "succeeded": 2, "failed": 0,
                                  "timed_out": 1, "cancelled": 0,
                                  "p50_duration_ms": None,
                                  "secret": "SECRET_RUN"},
            "by_pool": [{"pool": "secret"}],
            "by_model": [{"model": "secret"}],
            "active_cooldowns": [{"pool": "secret"}],
        })
        self.assertIs(redacted["viewer"], True)
        self.assertIs(redacted["redacted"], True)
        self.assertEqual(redacted["by_pool"], [])
        self.assertEqual(redacted["by_model"], [])
        self.assertEqual(redacted["active_cooldowns"], [])
        self.assertEqual(redacted["task_summary"]["completed_tasks"], 2)
        self.assertIsNone(redacted["task_summary"]["task_success_rate"])
        self.assertNotIn("secret", redacted["task_summary"])
        self.assertEqual(redacted["watched_exec_runs"]["total"], 3)
        self.assertIsNone(redacted["watched_exec_runs"]["p50_duration_ms"])
        self.assertNotIn("secret", redacted["watched_exec_runs"])

    def test_sse_pump_cursor_pushes_telemetry_updated_for_all_sources(self):
        runtime = self.root / ".synodx"
        record_dispatch_telemetry(
            self.root, pool="pool-a", model="model-a", role="executor",
            ok=True, dispatch_id="sse-base", project_id="primary")
        save_plan_review_ledger(runtime / "plan-cross-review-ledger.json", {
            "schema": PLAN_LEDGER_SCHEMA,
            "plans": {"plan-main": _sha_record(
                "plan-main", "1" * 64, finalized_at=1000)},
            "receipts": {},
        })
        request_dir = _write_request_dir(
            self.root, "req-sse",
            {"plan-req": _sha_record("plan-req", "2" * 64, finalized_at=1000)},
            _receipt("plan-req", "2" * 64), 0)
        writer = _CapturedWriter()
        state = {
            "root": self.root,
            "cursor_buffer": EventCursorBuffer(),
            "snapshot_options": {"telemetry_poll_sec": 0.1},
        }
        handler = SimpleNamespace(
            server=SimpleNamespace(coop_state=state), wfile=writer)
        pump = threading.Thread(
            target=snapshot_service._pump_cursor, args=(handler, 0),
            kwargs={"viewer": True, "root": self.root,
                    "project_id": "primary"}, daemon=True)
        pump.start()
        try:
            self.assertTrue(self._wait_for(
                lambda: ": heartbeat" in writer.text(), 3.0))
            mutations = (
                ("dispatch-telemetry", lambda: record_dispatch_telemetry(
                    self.root, pool="pool-a", model="model-a", role="executor",
                    ok=True, dispatch_id="sse-next", project_id="primary")),
                ("primary-ledger", lambda: save_plan_review_ledger(
                    runtime / "plan-cross-review-ledger.json", {
                        "schema": PLAN_LEDGER_SCHEMA,
                        "plans": {
                            "plan-main": _sha_record(
                                "plan-main", "1" * 64, finalized_at=1000),
                            "plan-main-2": _sha_record(
                                "plan-main-2", "3" * 64, finalized_at=1500),
                        },
                        "receipts": {},
                    })),
                ("request-ledger", lambda: _write_json(
                    request_dir / "plan-review-ledger.json", {
                        "schema": PLAN_LEDGER_SCHEMA,
                        "plans": {"plan-req": _sha_record(
                            "plan-req", "2" * 64, state="changes_requested",
                            finalized_at=1200)},
                        "receipts": {},
                    })),
                ("request-receipt", lambda: _write_json(
                    request_dir / "plan-approval-receipt.json",
                    _receipt("plan-req", "2" * 64, note="sse-updated"))),
            )
            for label, mutate in mutations:
                before = writer.text().count('"event_type":"telemetry_updated"')
                started = time.monotonic()
                mutate()
                seen = self._wait_for(
                    lambda: writer.text().count(
                        '"event_type":"telemetry_updated"') > before, 2.0)
                elapsed = time.monotonic() - started
                self.assertTrue(seen, label)
                self.assertLessEqual(elapsed, 2.0, label)
                frames = [frame for frame in writer.text().split("\n\n")
                          if "telemetry_updated" in frame]
                frame = frames[-1]
                self.assertIn("event: delta", frame)
                data_line = next(line for line in frame.splitlines()
                                 if line.startswith("data: "))
                payload = json.loads(data_line[5:])
                self.assertEqual(payload["event_type"], "telemetry_updated")
                self.assertEqual(payload["project_id"], "primary")
                self.assertEqual(len(payload["revision"]), 16)
                self.assertNotIn("SECRET", frame)
        finally:
            writer.stopped = True
            self._wait_for(lambda: not pump.is_alive(), 2.0)
            pump.join(timeout=2)

    def test_corrupt_and_unreadable_ledgers_detail_fail_closed(self):
        sha = "a" * 64
        plan_id = "plan-good"
        _write_request_dir(
            self.root, "req-good",
            {plan_id: _sha_record(plan_id, sha, finalized_at=1000)},
            _receipt(plan_id, sha), 0)
        record_dispatch_telemetry(
            self.root, pool="pool-secret", model="model-secret",
            role="executor", ok=True, dispatch_id="exec-plain",
            now_ts=2000, project_id="primary", plan_id=plan_id)
        bad_dir = self.root / "coordination" / "requests" / "req-bad"
        bad_dir.mkdir(parents=True)
        ledger_path = bad_dir / "plan-review-ledger.json"
        for anomaly in ("corrupt", "unreadable"):
            with self.subTest(anomaly=anomaly):
                if anomaly == "corrupt":
                    ledger_path.write_text("{broken", encoding="utf-8")
                else:
                    ledger_path.mkdir()
                status, raw = self._device(
                    "/api/v1/plan-reviews/plan-good", "owner")
                self.assertEqual(status, 200, raw)
                body = json.loads(raw)
                self.assertIsNone(body["plan"])
                self.assertFalse(body["complete_scan"])
                self.assertTrue(body["unverified_plan_id_uniqueness"])
                self.assertIn(
                    "plan_ledger_scan_incomplete",
                    body["diagnostics"]["warnings"])
                status, raw = self._device(
                    "/api/v1/trace/timeline?limit=200", "owner")
                self.assertEqual(status, 200, raw)
                timeline = json.loads(raw)
                exec_span_ids = {
                    span["span_id"] for span in timeline["spans"]
                    if span.get("source_record_id") == "exec-plain"
                }
                triggers = [
                    flow for flow in timeline["flows"]
                    if flow["relation_type"] == "triggers"
                ]
                self.assertFalse(any(
                    flow["to_endpoint_id"] in exec_span_ids
                    for flow in triggers))
                if ledger_path.is_dir():
                    ledger_path.rmdir()
                else:
                    ledger_path.unlink()

    def test_null_json_request_and_primary_ledgers_detail_fail_closed(self):
        sha = "a" * 64
        plan_id = "plan-good"
        _write_request_dir(
            self.root, "req-good",
            {plan_id: _sha_record(plan_id, sha, finalized_at=1000)},
            _receipt(plan_id, sha), 0)
        record_dispatch_telemetry(
            self.root, pool="pool-secret", model="model-secret",
            role="executor", ok=True, dispatch_id="exec-plain",
            now_ts=2000, project_id="primary", plan_id=plan_id)
        primary_path = (
            self.root / ".synodx" / "plan-cross-review-ledger.json")
        bad_dir = self.root / "coordination" / "requests" / "req-null"
        for target in ("request", "primary"):
            with self.subTest(target=target):
                if target == "request":
                    bad_dir.mkdir(parents=True, exist_ok=True)
                    (bad_dir / "plan-review-ledger.json").write_text(
                        "null", encoding="utf-8")
                else:
                    primary_path.write_text("null", encoding="utf-8")
                status, raw = self._device(
                    "/api/v1/plan-reviews/plan-good", "owner")
                self.assertEqual(status, 200, raw)
                body = json.loads(raw)
                self.assertIsNone(body["plan"])
                self.assertIs(body["complete_scan"], False)
                self.assertGreaterEqual(body["diagnostics"]["corrupt"], 1)
                self.assertIn(
                    "plan_ledger_scan_incomplete",
                    body["diagnostics"]["warnings"])
                status, raw = self._device(
                    "/api/v1/trace/timeline?limit=200", "owner")
                self.assertEqual(status, 200, raw)
                timeline = json.loads(raw)
                triggers = [
                    flow for flow in timeline["flows"]
                    if flow["relation_type"] == "triggers"
                ]
                self.assertEqual(triggers, [])
                if target == "request":
                    (bad_dir / "plan-review-ledger.json").unlink()
                    bad_dir.rmdir()
                else:
                    save_plan_review_ledger(primary_path, {
                        "schema": PLAN_LEDGER_SCHEMA,
                        "plans": {},
                        "receipts": {},
                    })

    def test_fingerprint_covers_all_request_dirs_beyond_512(self):
        requests_dir = self.root / "coordination" / "requests"
        for index in range(513):
            (requests_dir / f"r{index:04d}").mkdir(
                parents=True, exist_ok=True)
        latest = requests_dir / "r0512"
        ledger_path = latest / "plan-review-ledger.json"
        _write_json(ledger_path, {
            "schema": PLAN_LEDGER_SCHEMA,
            "plans": {"plan-latest": _sha_record(
                "plan-latest", "4" * 64, state="r1_blind",
                finalized_at=1000)},
            "receipts": {},
        })
        before = snapshot_service._telemetry_and_plan_fingerprint(self.root)
        _write_json(ledger_path, {
            "schema": PLAN_LEDGER_SCHEMA,
            "plans": {"plan-latest": _sha_record(
                "plan-latest", "4" * 64, state="approved",
                finalized_at=1200)},
            "receipts": {},
            "note": "changed-after-fingerprint",
        })
        after = snapshot_service._telemetry_and_plan_fingerprint(self.root)
        self.assertNotEqual(before, after)

    def test_analytics_observability_same_project_only(self):
        now = int(time.time())
        for dispatch_id, project_id in (
                ("project-a-1", "primary"),
                ("project-b-1", "intruder-project")):
            record_dispatch_telemetry(
                self.root, pool="pool-secret", model="model-secret",
                role="executor", ok=True, dispatch_id=dispatch_id,
                now_ts=now, project_id=project_id)
        status, raw = self._device(
            "/api/v1/control-center/analytics?source_kind=all", "owner")
        self.assertEqual(status, 200, raw)
        payload = json.loads(raw)
        self.assertEqual(payload["project_id"], "primary")
        self.assertEqual(payload["overall"]["attempts"], 1)
        self.assertEqual(payload["token_summary"]["total_count"], 1)
        self.assertEqual(payload["cost_summary"]["total_count"], 1)

    def test_semantic_projection_and_viewer_zero_plan_leak_over_routes(self):
        plan_id, plan_sha = _setup_semantic_route_fixture(self.root)
        status, raw = self._device(
            "/api/v1/trace/timeline?limit=200", "owner")
        self.assertEqual(status, 200, raw)
        timeline = json.loads(raw)
        spans = {span["source_record_id"]: span for span in timeline["spans"]}
        exec_span = spans["dsp-route-exec"]
        self.assertEqual(exec_span["task_title"], "路由任务：语义标题回填")
        self.assertEqual(exec_span["wp_title"], "服务端语义投影任务")
        self.assertEqual(exec_span["slice_title"], "路由切片计划")
        self.assertEqual(exec_span["display_title"], "路由任务：语义标题回填")
        self.assertEqual(exec_span["label"], "EXEC-E2 model-a")
        self.assertEqual(exec_span["role_label"], "开发实现")
        self.assertEqual(exec_span["status"], "ok")
        self.assertEqual(exec_span["audit_verdict"], "BLOCK")
        review_span = spans["dsp-route-review"]
        self.assertEqual(review_span["status"], "ok")
        self.assertEqual(
            review_span["audit_verdict"], "CHANGES_REQUESTED")
        self.assertEqual(review_span["role_label"], "代码评审")
        tracks = {track["track_id"]: track for track in timeline["tracks"]}
        self.assertEqual(
            tracks["cli_dispatch:exec"]["display_label"], "开发实现")
        status, viewer_raw = self._device(
            "/api/v1/trace/timeline?limit=200", "viewer")
        self.assertEqual(status, 200, viewer_raw)
        viewer_payload = json.loads(viewer_raw)
        self.assertNotIn(plan_id, viewer_raw)
        self.assertNotIn("路由任务：语义标题回填", viewer_raw)
        self.assertNotIn("服务端语义投影任务", viewer_raw)
        self.assertNotIn("BLOCK", viewer_raw)
        self.assertEqual(
            redact_trace_timeline_for_viewer(viewer_payload), viewer_payload)
        status, viewer_export_raw = self._device(
            "/api/v1/trace/export?limit=200", "viewer")
        self.assertEqual(status, 200, viewer_export_raw)
        self.assertNotIn(plan_id, viewer_export_raw)
        self.assertNotIn("路由任务：语义标题回填", viewer_export_raw)
        for forbidden in ("audit_verdict", "role_label", "task_summary"):
            self.assertNotIn(forbidden, viewer_export_raw)
        status, owner_export_raw = self._device(
            "/api/v1/trace/export?limit=200", "owner")
        self.assertEqual(status, 200, owner_export_raw)
        exported = json.loads(owner_export_raw)
        events = exported["traceEvents"]
        dispatch_events = [
            event for event in events
            if event.get("args", {}).get("source_record_id")
            == "dsp-route-exec"
        ]
        self.assertTrue(dispatch_events)
        dispatch_event = dispatch_events[0]
        self.assertEqual(dispatch_event["name"], "路由任务：语义标题回填")
        self.assertEqual(dispatch_event["args"]["label"], "EXEC-E2 model-a")
        self.assertEqual(
            dispatch_event["args"]["audit_verdict"], "BLOCK")
        plan_events = [
            event for event in events
            if event.get("args", {}).get("source_kind") == "plan_review"
            and event.get("args", {}).get("source_record_id") == plan_id
        ]
        self.assertTrue(plan_events)
        plan_event = plan_events[0]
        self.assertIn(f"Plan {plan_id}", plan_event["args"]["label"])
        self.assertEqual(
            plan_event["name"],
            plan_event["args"].get("display_title")
            or plan_event["args"]["label"])

    def test_route_blind_r1_semantic_fields_never_leak_owner_or_viewer(self):
        plan_id = "plan-blind-route"
        record = _sha_record(
            plan_id, "6" * 64, state="r1_blind", finalized_at=1000)
        record["r1_submissions"] = [{
            "seat": "REVIEW-A", "origin_family": "fam-a",
            "verdict": "CHANGES_REQUESTED",
            "summary": "SECRET_ROUTE_R1_SUMMARY",
            "task_title": "SECRET_ROUTE_R1_TITLE",
            "findings": [{
                "finding_id": "SECRET-ROUTE-FINDING",
                "severity": "Blocker", "claim": "secret route claim",
            }],
        }]
        _write_request_dir(
            self.root, "req-blind-route", {plan_id: record}, None, 0)
        record_dispatch_telemetry(
            self.root, pool="pool-a", model="model-a", role="EXEC-E2",
            ok=True, dispatch_id="dsp-blind-route", now_ts=int(time.time()),
            project_id="primary", plan_id=plan_id, plan_anchor_digest="6" * 64)
        for role in ("owner", "viewer"):
            status, raw = self._device(
                "/api/v1/trace/timeline?limit=200", role)
            self.assertEqual(status, 200, raw)
            for forbidden in (
                    "SECRET_ROUTE_R1_SUMMARY", "SECRET_ROUTE_R1_TITLE",
                    "SECRET-ROUTE-FINDING", "REVIEW-A", ":r1:"):
                self.assertNotIn(forbidden, raw)
            status, export_raw = self._device(
                "/api/v1/trace/export?limit=200", role)
            self.assertEqual(status, 200, export_raw)
            for forbidden in (
                    "SECRET_ROUTE_R1_SUMMARY", "SECRET_ROUTE_R1_TITLE",
                    "SECRET-ROUTE-FINDING", "REVIEW-A", ":r1:"):
                self.assertNotIn(forbidden, export_raw)
            if role == "viewer":
                payload = json.loads(raw)
                plan_spans = [
                    span for span in payload["spans"]
                    if span.get("source_kind") == "plan_review"
                ]
                self.assertTrue(plan_spans)
                for span in plan_spans:
                    self.assertRegex(
                        span["source_record_id"],
                        r"^plan-rec-v:[0-9a-f]{12}$")
                    self.assertNotIn("audit_verdict", span)
                self.assertEqual(
                    redact_trace_timeline_for_viewer(payload), payload)


    def _write_trace_cost_leak_fixture(self) -> None:
        req = self.root / "coordination" / "requests" / "req-cost-leak"
        _write_json(req / "exec.json", {"dispatch_id": "d-leak-exec"})
        policy_digest = "e" * 64
        _write_json(req / "review.json", {
            "schema": "wp-audit-receipt/1",
            "slice_id": "slice-leak", "wp_id": "WP-LEAK",
            "effective_policy_digest": policy_digest,
            "code_anchor_commit": "c" * 40, "verdict": "PASS",
            "dispatch_id": "d-leak-review",
            "seat": {"role": "REVIEW-1", "pool": "pool-leak-sentinel",
                     "model": "model-leak-sentinel"},
        })
        _write_json(req / "dispatch-manifest.json", {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "primary", "slice_id": "slice-leak",
            "run_id": "run-leak", "title": "敏感标题泄漏",
            "effective_policy_digest": policy_digest,
            "commits": [{
                "wp_id": "WP-LEAK", "commit": "c" * 40,
                "receipt_path": "exec.json",
            }],
            "work_packages": {"WP-LEAK": {"audit_seats": [{
                "role": "REVIEW-1", "blind": False,
                "audit_receipt_path": "review.json"}]}},
        })
        now = int(time.time())
        record_dispatch_telemetry(
            self.root, pool="pool-leak-sentinel",
            model="model-leak-sentinel", role="EXEC-E2", ok=True,
            semantic_state="ok", dispatch_id="d-leak-exec", now_ts=now,
            project_id="primary", slice_id="slice-leak", wp_id="WP-LEAK",
            task_title="敏感任务标题泄漏", wp_title="敏感任务包标题",
            token_usage={
                "usage_source": "runtime_reported",
                "input_tokens": 123456, "output_tokens": 234567,
                "total_tokens": 358023,
            },
            cost_estimate={
                "schema": "cost-estimate/1",
                "usage_source": "runtime_reported",
                "cost_source": "pricing_table", "cost_usd": 7.654321,
            },
            credit_multiplier=0.5, duration_ms=123)
        record_dispatch_telemetry(
            self.root, pool="pool-leak-sentinel",
            model="model-leak-sentinel", role="REVIEW-1", ok=True,
            semantic_state="ok", dispatch_id="d-leak-review",
            now_ts=now + 1, project_id="primary",
            slice_id="slice-leak", wp_id="WP-LEAK",
            task_title="敏感任务标题泄漏", wp_title="敏感任务包标题",
            token_usage={
                "usage_source": "runtime_reported",
                "input_tokens": 111, "output_tokens": 222,
                "total_tokens": 333,
            },
            cost_estimate={
                "schema": "cost-estimate/1",
                "usage_source": "unknown",
                "cost_source": "free_tier_policy", "cost_usd": 0.0,
            },
            credit_multiplier=0.0, duration_ms=45)

    def _assert_no_forbidden_keys(self, value, forbidden: set[str]) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                self.assertNotIn(key, forbidden)
                self._assert_no_forbidden_keys(item, forbidden)
        elif isinstance(value, list):
            for item in value:
                self._assert_no_forbidden_keys(item, forbidden)

    def _assert_viewer_trace_zero_leak(self) -> None:
        forbidden = {
            "usage_summary", "observed_started_at_ms",
            "observed_finished_at_ms", "observed_duration_ms",
            "display_title", "pool", "model", "configured_model",
            "selected_model", "observed_model_id", "cost_estimate",
            "cost_source", "cost_usd", "token_usage", "total_tokens",
            "slice_task_summary", "cost_breakdown",
        }
        sentinels = (
            "pool-leak-sentinel", "model-leak-sentinel",
            "敏感任务标题泄漏", "敏感任务包标题", "敏感标题泄漏",
            "7.654321", "358023",
        )
        status, tasks_raw = self._device(
            "/api/v1/trace/tasks?project=primary&status=all&limit=20",
            "viewer")
        self.assertEqual(status, 200, tasks_raw)
        tasks = json.loads(tasks_raw)
        self._assert_no_forbidden_keys(tasks, forbidden)
        for sentinel in sentinels:
            self.assertNotIn(sentinel, tasks_raw)
        item = next(
            row for row in tasks["items"]
            if row.get("task_key")
        )
        v_key, v_ver = item["task_key"], item["run_version"]
        status, timeline_raw = self._device(
            f"/api/v1/trace/timeline?project=primary&scope=task"
            f"&task_key={v_key}&run_version={v_ver}", "viewer")
        self.assertEqual(status, 200, timeline_raw)
        timeline = json.loads(timeline_raw)
        self._assert_no_forbidden_keys(timeline, forbidden)
        for sentinel in sentinels:
            self.assertNotIn(sentinel, timeline_raw)
        revision = timeline["projection_revision"]
        status, export_raw = self._device(
            f"/api/v1/trace/export?project=primary&scope=task"
            f"&task_key={v_key}&run_version={v_ver}"
            f"&projection_revision={revision}", "viewer")
        self.assertEqual(status, 200, export_raw)
        self._assert_no_forbidden_keys(json.loads(export_raw), forbidden)
        for sentinel in sentinels:
            self.assertNotIn(sentinel, export_raw)
        status, full_timeline_raw = self._device(
            "/api/v1/trace/timeline?limit=200", "viewer")
        self.assertEqual(status, 200, full_timeline_raw)
        full_timeline = json.loads(full_timeline_raw)
        self._assert_no_forbidden_keys(
            full_timeline, {
                "usage_summary", "observed_started_at_ms",
                "observed_finished_at_ms", "observed_duration_ms",
                "display_title", "pool", "model", "configured_model",
                "selected_model", "observed_model_id", "cost_usd",
                "total_tokens", "slice_task_summary", "cost_breakdown",
            })
        for span in full_timeline.get("spans") or []:
            usage = span.get("token_usage") or {}
            self.assertNotIn("total_tokens", usage)
            cost = span.get("cost_estimate") or {}
            self.assertNotIn("cost_usd", cost)
        self.assertNotIn("total_tokens", full_timeline_raw)
        for sentinel in (
            "pool-leak-sentinel", "model-leak-sentinel",
            "敏感任务标题泄漏", "敏感任务包标题", "7.654321",
        ):
            self.assertNotIn(sentinel, full_timeline_raw)
        status, full_export_raw = self._device(
            "/api/v1/trace/export?limit=200", "viewer")
        self.assertEqual(status, 200, full_export_raw)
        self._assert_no_forbidden_keys(json.loads(full_export_raw), forbidden)
        for sentinel in sentinels:
            self.assertNotIn(sentinel, full_export_raw)

    def test_viewer_trace_cost_and_semantic_zero_leak_all_exits(self):
        self._write_trace_cost_leak_fixture()
        status, owner_raw = self._device(
            "/api/v1/trace/tasks?project=primary&status=all&limit=20",
            "owner")
        self.assertEqual(status, 200, owner_raw)
        owner_tasks = json.loads(owner_raw)
        item = next(
            row for row in owner_tasks["items"]
            if row.get("task_key") == "req-cost-leak:slice-leak")
        self.assertEqual(item["run_version"], "run-leak")
        status, owner_timeline_raw = self._device(
            "/api/v1/trace/timeline?project=primary&scope=task"
            f"&task_key={item['task_key']}&run_version={item['run_version']}",
            "owner")
        self.assertEqual(status, 200, owner_timeline_raw)
        owner_timeline = json.loads(owner_timeline_raw)
        self.assertIn("usage_summary", owner_timeline["task"])
        self.assertTrue(any(
            span.get("display_title") for span in owner_timeline["spans"]))
        self._assert_viewer_trace_zero_leak()

    def _patched_snapshot_builder(self, sentinel):
        original = snapshot_service.build_dashboard_snapshot

        def injected(*args, **kwargs):
            built = original(*args, **kwargs)
            built["cost_breakdown"] = {
                "priced_count": 987654,
                "sentinel": sentinel + "-breakdown",
            }
            built["slice_task_summary"] = {
                "unit": "slice_task",
                "sentinel": sentinel + "-slice",
            }
            dev = built.get("dev_execution_telemetry")
            dev = dict(dev) if isinstance(dev, dict) else {}
            dev["cost_breakdown"] = {
                "sentinel": sentinel + "-nested-breakdown"}
            dev["slice_task_summary"] = {
                "sentinel": sentinel + "-nested-slice"}
            built["dev_execution_telemetry"] = dev
            return built

        return mock.patch.object(
            dashboard_server, "build_dashboard_snapshot", side_effect=injected)

    def test_viewer_snapshot_and_sse_strip_cost_breakdown_and_slice_summary(self):
        snapshot = {
            "schema": "dashboard-snapshot/1",
            "cost_breakdown": {"priced_count": 1},
            "slice_task_summary": {"unit": "task_slice"},
            "dev_execution_telemetry": {
                "cost_breakdown": {"priced_count": 2},
                "slice_task_summary": {"unit": "task_slice"},
                "nested": {
                    "cost_breakdown": {"priced_count": 3},
                    "slice_task_summary": {"unit": "task_slice"},
                },
            },
        }
        redacted_snapshot = redact_snapshot_for_viewer(snapshot)
        snapshot_dump = json.dumps(redacted_snapshot, ensure_ascii=False)
        self.assertNotIn("cost_breakdown", snapshot_dump)
        self.assertNotIn("slice_task_summary", snapshot_dump)
        envelope = {
            "event": "snapshot",
            "payload": {
                "cost_breakdown": {"priced_count": 1},
                "slice_task_summary": {"unit": "task_slice"},
                "nested": {
                    "cost_breakdown": {"priced_count": 2},
                    "slice_task_summary": {"unit": "task_slice"},
                },
                "safe": "ok",
            },
        }
        redacted_sse = redact_sse_envelope_for_viewer(envelope)
        sse_dump = json.dumps(redacted_sse, ensure_ascii=False)
        self.assertNotIn("cost_breakdown", sse_dump)
        self.assertNotIn("slice_task_summary", sse_dump)
        sentinel = "SECRET_SNAPSHOT_INJECT"
        forbidden = (
            "cost_breakdown", "slice_task_summary",
            sentinel + "-breakdown", sentinel + "-slice",
            sentinel + "-nested-breakdown", sentinel + "-nested-slice",
            "987654",
        )
        with self._patched_snapshot_builder(sentinel):
            status, owner_snapshot = self._device("/api/v1/snapshot", "owner")
            self.assertEqual(status, 200, owner_snapshot)
            self.assertIn(sentinel + "-breakdown", owner_snapshot)
            self.assertIn(sentinel + "-slice", owner_snapshot)
            status, viewer_snapshot = self._device("/api/v1/snapshot", "viewer")
            self.assertEqual(status, 200, viewer_snapshot)
            for token in forbidden:
                self.assertNotIn(token, viewer_snapshot)
            status, owner_legacy = self._device(
                "/api/v1/events?once=1", "owner")
            self.assertEqual(status, 200, owner_legacy)
            self.assertIn(sentinel + "-nested-breakdown", owner_legacy)
            status, viewer_legacy = self._device(
                "/api/v1/events?once=1", "viewer")
            self.assertEqual(status, 200, viewer_legacy)
            for token in forbidden:
                self.assertNotIn(token, viewer_legacy)
            buffer = self.server.coop_state["cursor_buffer"]
            before = buffer.latest_cursor()
            buffer.append_event("snapshot", {
                "cost_breakdown": {
                    "sentinel": sentinel + "-delta-breakdown"},
                "slice_task_summary": {
                    "sentinel": sentinel + "-delta-slice"},
                "nested": {
                    "cost_breakdown": {
                        "sentinel": sentinel + "-delta-nested-breakdown"},
                    "slice_task_summary": {
                        "sentinel": sentinel + "-delta-nested-slice"},
                },
                "safe": "visible",
            })
            delta_path = (
                f"/api/v1/events?since_cursor={quote(before, safe='')}"
                "&once=1")
            status, owner_delta = self._device(delta_path, "owner")
            self.assertEqual(status, 200, owner_delta)
            self.assertIn(sentinel + "-delta-breakdown", owner_delta)
            status, viewer_delta = self._device(delta_path, "viewer")
            self.assertEqual(status, 200, viewer_delta)
            self.assertIn("visible", viewer_delta)
            for token in forbidden + (
                    sentinel + "-delta-breakdown",
                    sentinel + "-delta-slice",
                    sentinel + "-delta-nested-breakdown",
                    sentinel + "-delta-nested-slice"):
                self.assertNotIn(token, viewer_delta)


class LinkedWorktreeTraceRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.sandbox = Path(self.temp.name)
        self.main_repo, self.worktree = _make_git_linked_worktree(self.sandbox)
        self.global_path = self.sandbox / "global-config.json"
        self.global_path.write_text(json.dumps({
            "schema": "user-global-config/1",
            "pool_gates": {"pool-a": True},
            "pool_usage_weights": {"pool-a": 1.0},
        }), encoding="utf-8")
        coordination = self.worktree / "coordination"
        coordination.mkdir(parents=True, exist_ok=True)
        self.project_config = coordination / "project-config.json"
        self.project_config.write_text(json.dumps({
            "schema": "project-coop-config/1",
            "project_id": self.main_repo.name,
            "mode": "observe",
        }), encoding="utf-8")
        self.registry = self.sandbox / "registry.json"
        self.server, _token = make_dashboard_server(
            self.worktree, port=0, global_config_path=self.global_path,
            project_config_path=self.project_config,
            session_token=SESSION_TOKEN, registry_path=self.registry,
            device_ledger_path=self.sandbox / "device-ledger.json",
            enable_device_pairing=True, secure_transport=True)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = "http://127.0.0.1:%s" % self.server.server_port
        self.owner_token = self._pair("owner")["device_token"]

    def tearDown(self):
        server, thread = self.server, self.thread
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)

    def _http(self, path, body=None, token=None, *, bearer=False):
        headers, data = {}, None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            if bearer:
                headers["Authorization"] = "Bearer " + token
            else:
                headers["X-Synodx-Session-Token"] = token
        request = Request(self.base_url + path, data=data, headers=headers)
        try:
            with urlopen(request, timeout=20) as resp:
                return resp.status, resp.read().decode("utf-8")
        except HTTPError as error:
            return error.code, error.read().decode("utf-8")

    def _pair(self, role):
        status, raw = self._http(
            "/api/v1/pair/challenge",
            {"role": role, "ttl_sec": 60}, SESSION_TOKEN)
        self.assertEqual(status, 200, raw)
        challenge = json.loads(raw)
        status, raw = self._http("/api/v1/pair/complete", {
            "challenge_id": challenge["challenge_id"],
            "one_time_code": challenge["one_time_code"],
            "device_label": role,
        })
        self.assertEqual(status, 200, raw)
        return json.loads(raw)

    def _wait_for(self, condition, timeout=2.5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.02)
        return bool(condition())

    def test_linked_worktree_sse_fingerprint_detects_runtime_telemetry(self):
        self.assertTrue((self.worktree / ".git").is_file())
        canonical = resolve_telemetry_project_id(self.worktree)
        self.assertTrue(canonical)
        self.assertNotEqual(canonical, self.worktree.name)
        before = snapshot_service._telemetry_and_plan_fingerprint(self.worktree)
        writer = _CapturedWriter()
        state = {
            "root": self.worktree,
            "cursor_buffer": EventCursorBuffer(),
            "snapshot_options": {"telemetry_poll_sec": 0.1},
        }
        handler = SimpleNamespace(
            server=SimpleNamespace(coop_state=state), wfile=writer)
        pump = threading.Thread(
            target=snapshot_service._pump_cursor, args=(handler, 0),
            kwargs={"viewer": True, "root": self.worktree,
                    "project_id": canonical}, daemon=True)
        pump.start()
        try:
            self.assertTrue(self._wait_for(
                lambda: ": heartbeat" in writer.text(), 3.0))
            record_dispatch_telemetry(
                self.worktree, pool="pool-a", model="model-a",
                role="executor", ok=True, dispatch_id="wt-sse",
                project_id=canonical)
            after = snapshot_service._telemetry_and_plan_fingerprint(
                self.worktree)
            self.assertNotEqual(before, after)
            self.assertTrue(self._wait_for(
                lambda: '"event_type":"telemetry_updated"' in writer.text(),
                2.0))
            frames = [
                frame for frame in writer.text().split("\n\n")
                if "telemetry_updated" in frame
            ]
            self.assertTrue(frames)
            self.assertIn("event: delta", frames[-1])
        finally:
            writer.stopped = True
            self._wait_for(lambda: not pump.is_alive(), 2.0)
            pump.join(timeout=2)

    def test_linked_worktree_fallback_ledger_adjacent_receipt_fingerprint(self):
        fallback_dir = self.worktree / ".synodx"
        fallback_dir.mkdir(parents=True, exist_ok=True)
        ledger_path = fallback_dir / "plan-cross-review-ledger.json"
        sha = "9" * 64
        plan_id = "plan-fallback"
        save_plan_review_ledger(ledger_path, {
            "schema": PLAN_LEDGER_SCHEMA,
            "plans": {plan_id: _sha_record(
                plan_id, sha, finalized_at=1000)},
            "receipts": {},
        })
        self.assertEqual(
            snapshot_service._plan_ledger_path(self.worktree), ledger_path)
        receipt_path = fallback_dir / "plan-approval-receipt.json"
        _write_json(receipt_path, _receipt(plan_id, sha))
        before = snapshot_service._telemetry_and_plan_fingerprint(
            self.worktree)
        _write_json(
            receipt_path,
            _receipt(plan_id, sha, note="adjacent-receipt-changed"))
        after = snapshot_service._telemetry_and_plan_fingerprint(
            self.worktree)
        self.assertNotEqual(before, after)

    def test_linked_worktree_plan_trigger_aligns_canonical_telemetry(self):
        canonical = resolve_telemetry_project_id(self.worktree)
        self.assertTrue(canonical)
        self.assertNotEqual(canonical, self.worktree.name)
        sha = "e" * 64
        plan_id = "plan-wt-trigger"
        _write_request_dir(
            self.worktree, "req-wt-plan",
            {plan_id: _sha_record(plan_id, sha, finalized_at=1000)},
            _receipt(plan_id, sha), 0)
        now = int(time.time())
        for dispatch_id, project_id in (
                ("wt-exec-main", canonical),
                ("wt-exec-third", "other-project")):
            record_dispatch_telemetry(
                self.worktree, pool="pool-a", model="model-a",
                role="executor", ok=True, dispatch_id=dispatch_id,
                now_ts=now, project_id=project_id,
                plan_id=plan_id, plan_anchor_digest=sha)
        status, raw = self._http(
            "/api/v1/trace/timeline?limit=200",
            token=self.owner_token, bearer=True)
        self.assertEqual(status, 200, raw)
        timeline = json.loads(raw)
        triggers = [
            flow for flow in timeline["flows"]
            if flow["relation_type"] == "triggers"
        ]
        self.assertEqual(len(triggers), 1)
        self.assertEqual(
            triggers[0]["to_endpoint_id"], "dispatch:wt-exec-main:1")
        self.assertFalse(any(
            "wt-exec-third" in flow["to_endpoint_id"]
            for flow in triggers))

    def test_linked_worktree_timeline_export_and_analytics_alignment(self):
        canonical = resolve_telemetry_project_id(self.worktree)
        now = int(time.time())
        for dispatch_id, project_id in (
                ("wt-main", canonical),
                ("wt-third", "intruder-third-project")):
            record_dispatch_telemetry(
                self.worktree, pool="pool-a", model="model-a",
                role="executor", ok=True, dispatch_id=dispatch_id,
                now_ts=now, project_id=project_id)
        status, raw = self._http(
            "/api/v1/trace/timeline?limit=200",
            token=self.owner_token, bearer=True)
        self.assertEqual(status, 200, raw)
        timeline = json.loads(raw)
        self.assertEqual(timeline["project_id"], self.worktree.name)
        dispatch_ids = [
            span["source_record_id"] for span in timeline["spans"]
            if span.get("source_kind") == "cli_dispatch"
        ]
        self.assertEqual(dispatch_ids, ["wt-main"])
        status, raw = self._http(
            "/api/v1/trace/export?limit=200",
            token=self.owner_token, bearer=True)
        self.assertEqual(status, 200, raw)
        exported_raw = raw
        self.assertIn("wt-main", exported_raw)
        self.assertNotIn("wt-third", exported_raw)
        status, raw = self._http(
            "/api/v1/control-center/analytics?source_kind=all",
            token=self.owner_token, bearer=True)
        self.assertEqual(status, 200, raw)
        analytics = json.loads(raw)
        self.assertEqual(analytics["project_id"], canonical)
        self.assertEqual(analytics["overall"]["attempts"], 1)
        self.assertEqual(
            analytics["overall"]["attempts"], len(dispatch_ids))


if __name__ == "__main__":
    unittest.main()
