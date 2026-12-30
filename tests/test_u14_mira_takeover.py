"""U14 Mira 接管：矩阵同步、全局执行器回退与 S6 遗留边界回归。"""
from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from synodx.runtime.evidence.capability_evidence_catalog_cache import save_catalog_cache
from synodx.orchestration.sessions.cross_session_messenger import register_session_thread, submit_start_session_intent
from synodx.interfaces.dashboard.dashboard_fanout_intent_routes import _bounded_body
from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.interfaces.dashboard.dashboard_snapshot_service import apply_dashboard_config, build_dashboard_snapshot
from synodx.orchestration.mobile.mobile_task_turn_approval import ApprovalError
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn, update_task_turn
from synodx.orchestration.projects.onboarded_project_registry import register_onboarded_project
from synodx.orchestration.projects.project_capability_matrix import sync_project_capability_matrix
from synodx.orchestration.sessions.session_intent_consumer import consume_pending_session_intents
from synodx.storage.ledgers.store_project_capability_matrix import load_project_capability_matrix, record_project_pool_dispatch

EXECUTOR = {"pool": "pool-a", "modes": ["ask", "work"], "model_id": "model-a",
            "resolved_model": "model-a", "argv_template": ["python", "-c", "pass"], "skip_which_check": True,
            "declared_readonly": True, "stdin_mode": "prompt", "output_mode": "text", "timeout_sec": 60,
            "idle_timeout_sec": 30, "liveness_mode": "wall_only", "graceful_stop_sec": 3, "cwd_override": None}


def _write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _git(root, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "u14", "GIT_AUTHOR_EMAIL": "u@e", "GIT_COMMITTER_NAME": "u14", "GIT_COMMITTER_EMAIL": "u@e"}
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, env=env)


def _request(base, path, body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = Request(base + path, data=data, headers={"X-Synodx-Session-Token": "u14-session"})
    try:
        with urlopen(request, timeout=20) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read())


def _stream_handler(payload, headers=None):
    handler = mock.Mock(headers=headers or {}, rfile=io.BytesIO(payload), _post_body_read=False)
    handler._body = lambda: json.loads(payload)
    return handler


def _probe_matrix(case, calls):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "project"
        (root / ".git").mkdir(parents=True)
        runtime = root / ".git" / "synodx"
        spec = {"pool": "pool-p", "source": {"kind": "command", "argv": ["probe-p-stub"]}, "parse": {"kind": "lines_regex", "pattern": r"model:\s+(\S+)"}}
        _write_json(runtime / "model-probes.json", {"schema": "model-probes/1", "probes": [spec]})
        model = "stale-p" if case == "expired" else "model-p"
        if case in ("hit", "expired"):
            saved = time.time() - (9999 if case == "expired" else 0)
            save_catalog_cache(root, specs=[spec], now=saved, results={"pool-p": {"status": "ok", "models": [{"model_id": model}]}})
        if case == "miss":
            _write_json(runtime / "discovered-models.json", {"models": [{"pool": "pool-p", "model_id": model}]})
        paths = {"global_config_path": Path(tmp) / "global.json", "project_config_path": Path(tmp) / "project.json"}
        patch = {"pool_gates": {"pool-p": False}} if case == "disabled" else {"pool_usage_weights": {"pool-p": 2.0}}
        with mock.patch("synodx.runtime.discovery.runtime_model_probe._run_argv",
                        side_effect=lambda *args: calls.append(args) or ("", None)):
            apply_dashboard_config(root, patch, expected_sha256=None, **paths)
            if case == "disabled":
                sync_project_capability_matrix(root, force_probe=True, **paths)
        return load_project_capability_matrix(root)


class MatrixApplyTests(unittest.TestCase):
    def test_apply_refreshes_pool_policy_and_retains_dispatch_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            (root / ".git").mkdir(parents=True)
            record_project_pool_dispatch(root, exec_pools=("pool-a",), now_ts=10)
            paths = {"global_config_path": Path(tmp) / "global.json", "project_config_path": Path(tmp) / "project.json"}
            patch = {"pool_gates": {"pool-a": {"enabled": False, "reason": "budget"}}, "pool_usage_weights": {"pool-a": 2.5}}
            applied = apply_dashboard_config(root, patch, expected_sha256=None, **paths)
            document = load_project_capability_matrix(root)
            row = document["pools"]["pool-a"]
            self.assertEqual(document["config_digest"], applied["effective_config"]["effective_digest"])
            self.assertEqual((row["enabled"], row["usage_weight"], row["dispatches"]["total"]), (False, 2.5, 1))

    def test_probe_cache_states_and_disabled_pool_never_spawn_commands(self):
        expected = {"hit": (False, "cached_probe", "cached_probe"), "miss": (None, None, "unknown_pending_refresh"),
                    "expired": (None, None, "unknown_pending_refresh")}
        for case in ("hit", "miss", "expired", "disabled"):
            with self.subTest(case=case):
                calls = []
                document = _probe_matrix(case, calls)
                self.assertEqual(calls, [])
                self.assertIs(document["pools"]["pool-p"]["enabled"], case != "disabled")
                if case != "disabled":
                    model = "stale-p" if case == "expired" else "model-p"
                    row = document["models"]["pool-p:" + model]
                    actual = (row["quota_exhausted"], row["quota_source"], row["probe_status"])
                    self.assertEqual(actual, expected[case])


class GlobalExecutorFallbackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.primary, self.sub = base / "primary", base / "sub"
        self.primary.mkdir()
        self.sub.mkdir()
        self.registry = base / "registry.json"
        self.global_config = base / "global.json"
        from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config
        bind_testcase_owner_key(self, base)
        _write_json(base / "turn-executors.json", [EXECUTOR])
        (self.sub / "README.md").write_text("# sub\n", encoding="utf-8")
        for args in (("init", "-q"), ("add", "."), ("commit", "-qm", "init")):
            _git(self.sub, *args)
        self.sub_config = self.sub / ".git" / "synodx" / "project-config.json"
        write_active_test_config(self.sub, {"schema": "project-coop-config/1", "enforce_pool_gates": False, "default_pool_enabled": True},
                                 config_path=self.sub_config, project_id="sub")
        register_onboarded_project("primary", self.primary, self.primary / "missing.json", "active", 0, registry_path=self.registry)
        register_onboarded_project("sub", self.sub, self.sub_config, "active", 0, registry_path=self.registry)
        self.server, _token = make_dashboard_server(
            self.primary, port=0, session_token="u14-session", global_config_path=self.global_config,
            registry_path=self.registry)
        self.addCleanup(self._stop_server)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%s" % self.server.server_port

    def _stop_server(self):
        self.server.coop_state["task_bridge"].stop(timeout_sec=3)
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def test_subproject_routing_and_approval_dispatch_use_global_executor(self):
        status, routing = _request(self.base, "/api/v1/scheduler/routing?project=sub")
        self.assertEqual(status, 200)
        inspection = routing["executor_inspection"]
        self.assertTrue(inspection["configured"])
        self.assertGreaterEqual(inspection["ready_count"], 1)
        row = next(item for item in routing["projects"] if item["project_id"] == "sub")
        body = {"project_id": "sub", "prompt": "work", "route": "approval_gated", "mode": "work",
                "idempotency_key": "u14-global", "expected_revision": row["live_revision"]}
        status, dispatched = _request(self.base, "/api/v1/scheduler/dispatch", body)
        self.assertEqual(status, 200)
        self.assertEqual((dispatched["turn"]["status"], dispatched["turn"]["approved_pool"]), ("awaiting_approval", "pool-a"))

    def test_only_global_pool_retains_history_and_snapshot_safety_fallback(self):
        record_project_pool_dispatch(self.sub, exec_pools=("pool-a",), now_ts=10)
        body = {"project_id": "sub", "target_scope": "project", "patch": {"pool_usage_weights": {"pool-a": 3.0}}}
        status, preview = _request(self.base, "/api/v1/config/preview", body)
        self.assertEqual(status, 200)
        body["expected_sha256"] = preview["base_sha256"]
        status, applied = _request(self.base, "/api/v1/config/apply", body)
        self.assertEqual((status, applied["matrix_sync"]["status"]), (200, "synced"))
        row = load_project_capability_matrix(self.sub)["pools"]["pool-a"]
        self.assertEqual((row["executor_configured"], row["dispatches"]["exec"]), (True, 1))
        sync_project_capability_matrix(self.sub, effective_config={"project_id": "sub"}, use_global_fallbacks=False, allow_live_probe=False)
        self.assertNotIn("pool-a", load_project_capability_matrix(self.sub)["pools"])
        sync_project_capability_matrix(self.sub, global_config_path=self.global_config, project_config_path=self.sub_config)
        row = load_project_capability_matrix(self.sub)["pools"]["pool-a"]
        self.assertEqual(row["dispatches"]["exec"], 1)
        _write_json(self.sub_config, {"schema": "project-coop-config/1", "mode": "observe"})
        turn = create_task_turn(self.sub, prompt="readonly", now_ts=20, extra_fields={"session_id": "s-readonly"})
        update_task_turn(self.sub, turn["turn_id"], now_ts=21, patch={"status": "failed", "error_code": "executor_readonly_not_declared"})
        snapshot = build_dashboard_snapshot(
            self.sub, global_config_path=self.global_config, project_config_path=self.sub_config, primary_root=self.primary)
        self.assertNotIn("executor_readonly_not_declared", snapshot["scheduler_safety"]["blocked_errors"])


class IntentConfigTests(unittest.TestCase):
    def test_missing_effective_config_reaches_custom_selector_as_dict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            root.mkdir()
            ledger = Path(tmp) / "sessions.json"
            revision = "r" * 40
            register_session_thread(ledger, session_id="s-a", project_id="p1", pool="pool-a", model="model-a",
                                    context_fingerprint="a" * 64, skill_bindings_digest="b" * 64,
                                    permission_set="full_write", revision=revision, now_ts=1)
            submit_start_session_intent(ledger, requester_session_id="s-a", project_id="p1", target_role="worker",
                                        permission_set="workspace_write", prompt_summary="work", revision=revision, now_ts=100)
            seen = []
            def selector(_root, *, mode, effective_config):
                seen.append((mode, effective_config))
                return dict(EXECUTOR)

            hub = mock.Mock()
            hub.matches_project_identity.return_value = True
            result = consume_pending_session_intents(
                ledger, project_resolver=lambda _pid: {"project_root": root, "effective_config": None},
                live_revision_fn=lambda _root: revision, hub=hub, now_ts=105, executor_selector=selector)
            self.assertEqual(seen, [("work", {})])
            self.assertIsInstance(seen[0][1], dict)
            self.assertEqual(result["enqueued"][0]["initial_status"], "awaiting_approval")


class MissingLengthBodyTests(unittest.TestCase):
    def _open_pipe(self, payload, headers, max_bytes=64):
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb") as writer:
            handler = _stream_handler(b"", headers)
            handler.rfile = reader
            outcome = {}
            def invoke():
                try:
                    outcome["result"] = _bounded_body(handler, max_bytes=max_bytes)
                except Exception as error:
                    outcome["error"] = error

            thread = threading.Thread(target=invoke, daemon=True)
            thread.start()
            writer.write(payload)
            writer.flush()
            thread.join(timeout=2.0)
            self.assertFalse(thread.is_alive())
            return outcome

    def test_content_length_is_bounded_and_valid_object_is_parsed(self):
        handler = _stream_handler(b'{"key":"oversized"}', {"Content-Length": "100"})
        with self.assertRaises(ApprovalError) as caught:
            _bounded_body(handler, max_bytes=8)
        self.assertEqual((caught.exception.code, caught.exception.status_code), ("payload_too_large", 413))
        payload = b'{"ok":true}'
        handler = _stream_handler(payload, {"Content-Length": str(len(payload))})
        self.assertEqual(_bounded_body(handler, max_bytes=32), {"ok": True})

    def test_open_pipe_missing_length_and_oversized_chunk_fail_immediately(self):
        cases = [({}, b"", 64, "length_required", 411),
                 ({"Transfer-Encoding": "chunked"}, b"9\r\n", 8, "payload_too_large", 413)]
        for headers, payload, limit, code, status in cases:
            with self.subTest(code=code):
                error = self._open_pipe(payload, headers, limit)["error"]
                self.assertIsInstance(error, ApprovalError)
                self.assertEqual((error.code, error.status_code), (code, status))

    def test_open_pipe_chunked_json_and_conflicting_headers(self):
        payload = b'6\r\n{"ok":\r\n5\r\ntrue}\r\n0\r\n\r\n'
        outcome = self._open_pipe(payload, {"Transfer-Encoding": "chunked"})
        self.assertEqual(outcome, {"result": {"ok": True}})
        handler = _stream_handler(b"", {"Content-Length": "0", "Transfer-Encoding": "chunked"})
        with self.assertRaisesRegex(ValueError, "^conflicting_body_length_headers$"):
            _bounded_body(handler)


if __name__ == "__main__":
    unittest.main()
