"""U18 backend concurrency and dispatch-gate adversarial regressions."""
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.policy.config.layered_config_manager import load_effective_config
from synodx.orchestration.mobile.mobile_task_executor import load_turn_executors, select_turn_executor
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError
from synodx.orchestration.projects.project_capability_matrix import sync_project_capability_matrix
from synodx.telemetry.watchdog.scheduler_executor_inspector import inspect_project_executors
from synodx.storage.ledgers.store_project_capability_matrix import ProjectCapabilityMatrixError, load_project_capability_matrix, load_project_known_quota, mark_project_model_quota, save_synced_project_matrix
from tests.test_s6_dispatch_gate_and_carry import _commit, _git
from tests.test_u16_backend_and_gate import executor, request, write_json
from tests.test_u17_backend_and_gate import add_commit, check_manifest, codes, create_catalog, make_receipt


def sync(root, **kwargs):
    return sync_project_capability_matrix(root, effective_config={},
                                          use_global_fallbacks=False, **kwargs)


def setup_probe(root):
    source = root / "probe.json"
    write_json(source, {"models": [{"id": "M1"}]})
    spec = {"pool": "P", "source": {"kind": "json_file", "path": str(source)},
            "parse": {"kind": "json_list", "list_key": "models", "id_key": "id"}}
    write_json(root / ".synodx" / "model-probes.json", {"schema": "model-probes/1", "probes": [spec]})
    write_json(root / ".synodx" / "turn-executors.json", [executor("P", "M1")])


def make_repo(base):
    repo, evidence = base / "repo", base / "request"
    repo.mkdir()
    evidence.mkdir()
    _git(repo, "init", "-q")
    (repo / "base.txt").write_text("base", encoding="utf-8")
    revision = _commit(repo, "base")
    return repo, evidence, revision


class U18BackendAndGateTests(unittest.TestCase):
    def assert_model(self, model, quota, dispatchable, reason):
        self.assertIs(model["quota_exhausted"], quota)
        self.assertIs(model["dispatchable"], dispatchable)
        self.assertEqual(model["block_reason"], reason)

    def scan_and_apply(self, root, base):
        started, finish, result = threading.Event(), threading.Event(), []
        def scanner(_root, config):
            self.assertNotEqual(config.get("pool_gates", {}).get("P"), False)
            started.set()
            if not finish.wait(15):
                raise TimeoutError("scan was not released")
            return {"pools": [], "models": []}
        server, _ = make_dashboard_server(root, port=0, session_token="r16",
            global_config_path=base / "global.json", project_config_path=base / "project.json",
            registry_path=base / "registry.json")
        server.coop_state["discovery_scanner"] = scanner
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        url = "http://127.0.0.1:" + str(server.server_port)
        scan = threading.Thread(target=lambda: result.append(request(url, "/api/v1/discover/scan", {})))
        scan.start()
        try:
            self.assertTrue(started.wait(10), "scanner did not start")
            before = self.apply_gate(url, root)
            finish.set()
            scan.join(15)
            self.assertFalse(scan.is_alive())
            self.assertEqual(result[0][0], 200)
            self.assertEqual(result[0][1]["matrix_sync"]["status"], "stale_scan_superseded")
            after = load_project_capability_matrix(root)
            self.assertIs(after["pools"]["P"]["enabled"], False)
            self.assertEqual(after["config_digest"], before["config_digest"])
        finally:
            finish.set()
            scan.join(15)
            server.coop_state["task_bridge"].stop(timeout_sec=3)
            server.shutdown()
            server.server_close()
            worker.join(5)

    def apply_gate(self, url, root):
        body = {"target_scope": "project", "patch": {"pool_gates": {"P": False}}}
        status, preview = request(url, "/api/v1/config/preview", body)
        self.assertEqual(status, 200)
        body["expected_sha256"] = preview["base_sha256"]
        status, _ = request(url, "/api/v1/config/apply", body)
        self.assertEqual(status, 200)
        before = load_project_capability_matrix(root)
        self.assertIs(before["pools"]["P"]["enabled"], False)
        config = load_effective_config(root, global_config_path=root.parent / "global.json",
                                       project_config_path=root.parent / "project.json")
        self.assertEqual(before["config_digest"], config["effective_digest"])
        return before

    def test_r18_m01_interleaved_stale_scan_cannot_overwrite_newer_config_capability_matrix(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "project"
            root.mkdir()
            create_catalog(root, [("P", "M")])
            self.scan_and_apply(root, base)
            with self.assertRaises(ProjectCapabilityMatrixError) as caught:
                save_synced_project_matrix(root, project_id="p", config_digest="old",
                    pools={}, models={}, live_digest_fn=lambda: "new")
            self.assertEqual(caught.exception.code, "stale_config_digest")

    def test_r18_m02_mark_quota_updates_dispatchable_and_stale_probe_cache_cannot_clear_runtime_quota(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            setup_probe(root)
            matrix = sync(root, force_probe=True, allow_live_probe=True, now_ts=100)
            self.assert_model(matrix["models"]["P:M1"], False, True, None)
            mark_project_model_quota(root, "P", "M1", quota_exhausted=True, now_ts=4000000000)
            self.assert_model(load_project_capability_matrix(root)["models"]["P:M1"],
                              True, False, "quota_exhausted")
            self.assertIs(load_project_known_quota(root)[("P", "M1")]["quota_exhausted"], True)
            matrix = sync(root, allow_live_probe=False, now_ts=4000000010)
            self.assert_model(matrix["models"]["P:M1"], True, False, "quota_exhausted")
            self.assertIs(load_project_known_quota(root)[("P", "M1")]["quota_exhausted"], True)
            matrix = sync(root, allow_live_probe=True, force_probe=False, now_ts=4000000020)
            self.assert_model(matrix["models"]["P:M1"], True, False, "quota_exhausted")
            with mock.patch("synodx.runtime.discovery.runtime_model_probe.datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime.fromtimestamp(4000000030, timezone.utc)
                matrix = sync(root, allow_live_probe=True, force_probe=True, now_ts=4000000030)
            self.assert_model(matrix["models"]["P:M1"], False, True, None)

    def assert_invalid_executor(self, root, spec):
        write_json(root / ".synodx" / "turn-executors.json", [spec])
        with self.assertRaisesRegex(TaskTurnError, "invalid_executor_spec"):
            load_turn_executors(root)
        inspection = inspect_project_executors(root, {})
        self.assertIs(inspection["configured"], False)
        self.assertEqual((inspection["executor_count"], inspection["ready_count"]), (0, 0))
        self.assertEqual(inspection["available_pools"], [])
        matrix = sync(root, allow_live_probe=False)
        self.assertIs(matrix["pools"]["P"]["executor_configured"], False)
        self.assertIs(matrix["models"]["P:M"]["dispatchable"], False)
        self.assertEqual(matrix["models"]["P:M"]["block_reason"], "invalid_executor_spec")

    def test_r18_m03_executor_spec_validation_and_configured_ready_dispatchable_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            create_catalog(root, [("P", "M")])
            valid = {"pool": "P", "model_id": "M", "modes": ["ask"], "argv_template": ["x"]}
            for patch in ({"modes": "ask"}, {"modes": []}, {"argv_template": [""]},
                          {"argv_template": ["   "]}):
                with self.subTest(patch=patch):
                    self.assert_invalid_executor(root, {**valid, **patch})
            write_json(root / ".synodx" / "turn-executors.json",
                       [{**valid, "argv_template": ["nonexistent-cli-u18-xyz"]}])
            inspection = inspect_project_executors(root, {})
            self.assertIs(inspection["configured"], True)
            self.assertEqual((inspection["executor_count"], inspection["ready_count"]), (1, 0))
            self.assertEqual(inspection["available_pools"], [])
            self.assertEqual(inspection["unready_pools"], ["P"])
            matrix = sync(root, allow_live_probe=False)
            self.assertIs(matrix["pools"]["P"]["executor_configured"], True)
            self.assertIs(matrix["pools"]["P"]["executor_ready"], False)
            self.assertIs(matrix["models"]["P:M"]["dispatchable"], False)
            self.assertEqual(matrix["models"]["P:M"]["block_reason"], "executor_not_ready")
            with self.assertRaisesRegex(TaskTurnError, "no_eligible_executor"):
                select_turn_executor(root, mode="ask", effective_config={})

    def assert_gate(self, repo, evidence, base, entries, expected):
        result = check_manifest(repo, evidence, base, entries)
        self.assertIs(result["ok"], False, result)
        self.assertIn(expected, codes(result), result)

    def test_r18_g01_gate_blocks_omitted_task_file_swap_omitted_work_package_dup_dot_slash_and_non_writeset_mention(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, evidence, base = make_repo(Path(tmp))
            make_receipt(evidence, "receipt-a", "task-a.md", "tests/test_a.py")
            make_receipt(evidence, "receipt-b", "task-b.md", "tests/test_b.py")
            first = add_commit(repo, "tests/test_a.py", 1, "receipt-a", "task-a.md", "WP-A")
            second = add_commit(repo, "tests/test_b.py", 2, "receipt-b", "task-b.md", "WP-B")
            self.assertTrue(check_manifest(repo, evidence, base, [first, second])["ok"])
            swapped = []
            for entry, name in ((first, "b"), (second, "a")):
                changed = {**entry, "receipt_path": "receipt-" + name + ".json",
                           "output_path": "receipt-" + name + ".txt"}
                changed.pop("task_file")
                swapped.append(changed)
            with self.subTest(case="omitted task file"):
                self.assert_gate(repo, evidence, base, swapped, "commit_file_not_in_task_scope")
            reused = {**second, "receipt_path": "receipt-a.json", "output_path": "receipt-a.txt",
                      "task_file": "task-a.md"}
            reused.pop("work_package")
            with self.subTest(case="omitted work package"):
                self.assert_gate(repo, evidence, base, [first, reused], "duplicate_execution_receipt")
            with self.subTest(case="dot slash"):
                reused["receipt_path"] = "./receipt-a.json"
                self.assert_gate(repo, evidence, base, [first, reused], "duplicate_execution_receipt")
            scope = ("- **Allowed Write Set**:\n  - `tests/test_allowed.py`\n\n"
                     "Do NOT modify `tests/test_forbidden.py`.")
            make_receipt(evidence, "receipt-c", "task-c.md", scope)
            third = add_commit(repo, "tests/test_forbidden.py", 3, "receipt-c", "task-c.md", "WP-C")
            with self.subTest(case="outside write set"):
                self.assert_gate(repo, evidence, base, [first, second, third],
                                 "commit_file_not_in_task_scope")
