"""R19 backend concurrency, quota, executor and dispatch-gate regressions."""
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from synodx.interfaces.dashboard.dashboard_control_center_routes import _sync_scan_matrix
from synodx.interfaces.dashboard.dashboard_snapshot_service import apply_dashboard_config, preview_dashboard_config
from synodx.interfaces.cli.dispatch_command import _sync_cli_matrix
from synodx.interfaces.governance.dispatch_governance_gate import _extract_write_set, verify_dispatch_governance
from synodx.orchestration.mobile.mobile_task_executor import select_turn_executor
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError
from synodx.orchestration.projects.project_capability_matrix import sync_project_capability_matrix
from synodx.telemetry.watchdog.scheduler_executor_inspector import inspect_project_executors
from synodx.storage.ledgers.store_project_capability_matrix import ProjectCapabilityMatrixError, load_project_capability_matrix, load_project_known_quota, mark_project_model_quota
from tests.test_u16_backend_and_gate import executor, write_json
from tests.test_u17_backend_and_gate import add_commit, check_manifest, codes, create_catalog, make_receipt
from tests.test_u18_backend_and_gate import make_repo, setup_probe


def sync(root, config=None, **kwargs):
    return sync_project_capability_matrix(root, effective_config=config,
                                          use_global_fallbacks=False, **kwargs)


def capture(call, errors):
    try:
        call()
    except Exception as exc:
        errors.append(exc)


def race_matrix_sync(root):
    started, release = threading.Barrier(3), threading.Event()
    errors = ([], [])
    patch = {"pool_gates": {"P": False}}
    expected = preview_dashboard_config(root, patch)["base_sha256"]

    def blocked_probe(*args, **kwargs):
        started.wait(10)
        if not release.wait(10):
            raise TimeoutError("matrix sync was not released")
        return {}

    with mock.patch("synodx.orchestration.projects.project_capability_matrix.probe_all_pools", side_effect=blocked_probe):
        calls = (lambda: sync(root), lambda: _sync_cli_matrix(root))
        threads = [threading.Thread(target=capture, args=(call, bucket))
                   for call, bucket in zip(calls, errors)]
        for thread in threads:
            thread.start()
        try:
            started.wait(10)
            applied = apply_dashboard_config(root, patch, expected_sha256=expected)
        finally:
            release.set()
            for thread in threads:
                thread.join(15)
        if any(thread.is_alive() for thread in threads):
            raise TimeoutError("matrix sync thread did not finish")
    return errors, applied


def write_executor(root, argv):
    spec = executor("P", "M1")
    spec.pop("skip_which_check")
    spec.update(argv_template=argv, modes=["ask", "work"])
    write_json(root / ".synodx" / "turn-executors.json", [spec])


class R19BackendAndGateTests(unittest.TestCase):
    def assert_model(self, model, quota, dispatchable, reason):
        self.assertIs(model["quota_exhausted"], quota)
        self.assertIs(model["dispatchable"], dispatchable)
        self.assertEqual(model["block_reason"], reason)

    def assert_stale_scan_resync_failure(self, root):
        result = {}
        latest = {"effective_digest": "latest"}
        with mock.patch("synodx.interfaces.dashboard.dashboard_control_center_routes.sync_project_capability_matrix",
                        side_effect=RuntimeError("resync failed")):
            _sync_scan_matrix(root, {"root": root}, {}, {"effective_digest": "scan"}, result,
                              latest_view=latest)
        self.assertEqual(result["matrix_sync"]["status"], "stale_scan_superseded")
        self.assertEqual(result["matrix_sync"]["resync_status"], "failed")

    def test_r19_m01_cli_dispatch_sync_matrix_interleaved_with_dashboard_apply_never_overwrites_newer_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            root.mkdir()
            create_catalog(root, [("P", "M1")])
            write_executor(root, [sys.executable, "-c", "pass"])
            global_path = Path(tmp) / "global.json"
            with mock.patch("synodx.policy.config.layered_config_manager.default_global_config_path",
                            return_value=global_path), mock.patch(
                                "synodx.orchestration.projects.project_capability_matrix.default_global_config_path",
                                return_value=global_path):
                apply_dashboard_config(root, {"pool_gates": {"P": True}})
                digest_1 = load_project_capability_matrix(root)["config_digest"]
                (direct_errors, cli_errors), applied = race_matrix_sync(root)
            self.assertEqual(len(direct_errors), 1)
            self.assertIsInstance(direct_errors[0], ProjectCapabilityMatrixError)
            self.assertEqual(direct_errors[0].code, "stale_config_digest")
            self.assertEqual(cli_errors, [])
            digest_2 = applied["effective_config"]["effective_digest"]
            self.assertNotEqual(digest_1, digest_2)
            matrix = load_project_capability_matrix(root)
            self.assertEqual(matrix["config_digest"], digest_2)
            self.assertIs(matrix["pools"]["P"]["enabled"], False)
            self.assert_stale_scan_resync_failure(root)

    def test_r19_m02_temporary_model_disappearance_and_stale_probe_cache_preserve_runtime_quota_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            setup_probe(root)
            spec = {"pool": "P", "source": {"kind": "command", "argv": ["probe-P"]},
                    "parse": {"kind": "json_list", "list_key": "models", "id_key": "id"}}
            write_json(root / ".synodx" / "model-probes.json",
                       {"schema": "model-probes/1", "probes": [spec]})
            output = ('{"models": [{"id": "M1"}]}', None)
            with mock.patch("synodx.runtime.discovery.runtime_model_probe._run_argv", return_value=output):
                with mock.patch("synodx.runtime.discovery.runtime_model_probe.datetime", wraps=datetime) as clock:
                    clock.now.return_value = datetime.fromtimestamp(100, timezone.utc)
                    sync(root, {}, force_probe=True, allow_live_probe=True, now_ts=100)
                mark_project_model_quota(root, "P", "M1", quota_exhausted=True,
                                         source="runtime_failure", now_ts=200)
                disabled = {"enforce_pool_gates": True, "pool_gates": {"P": False}}
                matrix = sync(root, disabled, allow_live_probe=True, now_ts=210)
                self.assertNotIn("P:M1", matrix["models"])
                self.assertIn("P:M1", matrix["historical_quotas"])
                self.assertIs(load_project_known_quota(root)[("P", "M1")]["quota_exhausted"], True)
                enabled = {"enforce_pool_gates": True, "pool_gates": {"P": True}}
                for live in (True, False):
                    with self.subTest(allow_live_probe=live):
                        matrix = sync(root, enabled, allow_live_probe=live, force_probe=False, now_ts=220)
                        self.assert_model(matrix["models"]["P:M1"], True, False, "quota_exhausted")
                        self.assertIs(load_project_known_quota(root)[("P", "M1")]["quota_exhausted"], True)
                with mock.patch("synodx.runtime.discovery.runtime_model_probe.datetime", wraps=datetime) as clock:
                    clock.now.return_value = datetime.fromtimestamp(250, timezone.utc)
                    matrix = sync(root, enabled, allow_live_probe=True, force_probe=True, now_ts=250)
            self.assert_model(matrix["models"]["P:M1"], False, True, None)
            self.assertNotIn("P:M1", matrix["historical_quotas"])

    def test_r19_m03_whitespace_padded_command_and_pool_excluded_models_align_across_inspector_matrix_and_selector(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            create_catalog(root, [("P", "M1")])
            write_executor(root, [f" {sys.executable} ", "-c", "pass"])
            inspection = inspect_project_executors(root, {})
            self.assertIs(inspection["configured"], True)
            self.assertEqual(inspection["ready_count"], 0)
            self.assertEqual(inspection["available_pools"], [])
            self.assertEqual(inspection["unready_pools"], ["P"])
            matrix = sync(root, {}, allow_live_probe=False)
            self.assert_model(matrix["models"]["P:M1"], None, False, "executor_not_ready")
            with self.assertRaisesRegex(TaskTurnError, "no_eligible_executor"):
                select_turn_executor(root, effective_config={})
            write_executor(root, [sys.executable, "-c", "pass", "{model}"])
            cases = (({"pool_exclude_models": {"P": ["M1"]}}, "excluded_by_pool_model_denylist"),
                     ({"exclude_models": ["M1"]}, "excluded_by_model_filter"))
            for config, reason in cases:
                with self.subTest(reason=reason):
                    matrix = sync(root, config, allow_live_probe=False)
                    self.assertEqual(matrix["models"]["P:M1"]["block_reason"], reason)
                    self.assertIs(matrix["models"]["P:M1"]["dispatchable"], False)
                    with self.assertRaisesRegex(TaskTurnError, "no_eligible_executor"):
                        select_turn_executor(root, effective_config=config)

    def test_r19_g01_write_set_ignores_explanatory_subbullets_blocks_cloned_receipt_bytes_and_emits_resolved_head(self):
        brief = ("## 独占写集\n1. `synodx/interfaces/dashboard/dashboard_scheduler_routes.py`：\n"
                 "   - 以兼容 `tests/test_unified_scheduler_hub_r3.py` 测试桩。")
        self.assertEqual(_extract_write_set(brief), {"synodx/interfaces/dashboard/dashboard_scheduler_routes.py"})
        with tempfile.TemporaryDirectory() as tmp:
            repo, evidence, base = make_repo(Path(tmp))
            make_receipt(evidence, "receipt-a", "task-a.md", "tests/test_a.py")
            first = add_commit(repo, "tests/test_a.py", 1, "receipt-a", "task-a.md", "WP-A")
            copied = (evidence / "receipt-a.json").read_bytes()
            (evidence / "receipt-copy.json").write_bytes(copied)
            second = add_commit(repo, "tests/test_a.py", 2, "receipt-copy", "task-a.md", "WP-B")
            second["output_path"] = "receipt-a.txt"
            result = check_manifest(repo, evidence, base, [first, second])
            self.assertIn("duplicate_execution_receipt", codes(result), result)
            make_receipt(evidence, "receipt-prose", "task-prose.md",
                         "Do NOT touch tests/test_b.py\n")
            third = add_commit(repo, "tests/test_b.py", 3, "receipt-prose", "task-prose.md", "WP-C")
            result = check_manifest(repo, evidence, base, [first, second, third])
            self.assertIn("commit_file_not_in_task_scope", codes(result), result)
            resolved = verify_dispatch_governance(repo, base_commit=base, request_dir=evidence,
                                                  head_commit="HEAD")
            self.assertRegex(resolved["resolved_head_commit"], r"^[0-9a-f]{40}$")


if __name__ == "__main__":
    unittest.main()
