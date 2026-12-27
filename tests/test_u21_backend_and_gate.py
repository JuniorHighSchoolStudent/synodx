"""U21 backend policy, quota watermark, and governance gate adversarial regressions."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.runtime.discovery import runtime_model_probe
from synodx.interfaces.governance.dispatch_governance_gate import verify_dispatch_governance
from synodx.orchestration.mobile.mobile_task_executor import select_turn_executor
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError
from synodx.orchestration.projects.project_capability_matrix import sync_project_capability_matrix
from synodx.telemetry.watchdog.scheduler_executor_inspector import inspect_project_executors
from synodx.storage.ledgers.store_project_capability_matrix import ProjectCapabilityMatrixCorruptError, load_project_capability_matrix, load_project_known_quota, mark_project_model_quota, resolve_project_matrix_path
from tests.test_s6_dispatch_gate_and_carry import _seat_audit
from tests.test_u16_backend_and_gate import executor, write_json
from tests.test_u17_backend_and_gate import add_commit, codes, make_receipt
from tests.test_u18_backend_and_gate import make_repo

EXEC_ARGV = [sys.executable, "-c", "pass"]
PROBE_SPEC = {"pool": "P", "source": {"kind": "command", "argv": ["probe-P"]},
              "parse": {"kind": "json_list", "list_key": "models", "id_key": "id"}}
PROBE_OUTPUT = ('{"models": [{"id": "M1"}]}', None)


def sync(root, config=None, *, live=False, force=False, now_ts=None):
    return sync_project_capability_matrix(
        root, effective_config=config, use_global_fallbacks=False,
        allow_live_probe=live, force_probe=force, now_ts=now_ts)


def setup_probe_project(root):
    write_json(root / ".synodx" / "model-probes.json",
               {"schema": "model-probes/1", "probes": [PROBE_SPEC]})
    write_json(root / ".synodx" / "turn-executors.json", [executor("P", "M1")])


def setup_catalog_project(root, **meta):
    write_json(root / ".synodx" / "discovered-models.json",
               {"models": [{"pool": "P", "model_id": "M1", **meta}]})
    write_json(root / ".synodx" / "turn-executors.json", [executor("P", "M1")])


class U21BackendAndGateTests(unittest.TestCase):
    def setUp(self):
        runtime_model_probe._CACHE.clear()

    def tearDown(self):
        runtime_model_probe._CACHE.clear()

    def assert_blocked(self, root, config, reason):
        matrix = sync(root, config)
        row = matrix["models"]["P:M1"]
        self.assertIs(row["dispatchable"], False)
        self.assertEqual(row["block_reason"], reason)
        inspection = inspect_project_executors(root, config)
        self.assertEqual(inspection["available_pools"], [])
        self.assertEqual(inspection["blocked_pools"], ["P"])
        with self.assertRaises(TaskTurnError):
            select_turn_executor(root, mode="work", effective_config=config,
                                 require_bound_model=True)

    def exercise_r21_m01_family_and_source_parity(self, root):
        setup_catalog_project(root, origin_family="F", model_source="custom")
        cases = (({"exclude_families": ["F"]}, "excluded_by_family_filter"),
                 ({"include_families": ["G"]}, "excluded_by_family_filter"),
                 ({"allowed_model_sources": ["official"]}, "excluded_by_model_source"))
        for config, reason in cases:
            with self.subTest(config=config):
                self.assert_blocked(root, config, reason)

    def test_r21_m01_and_padded_config_pool_keys_parity_across_matrix_inspector_and_selector(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            setup_catalog_project(root)
            config = {"pool_gates": {" P ": True}, "pool_usage_weights": {" P ": 2.0},
                      "pool_preferred_models": {" P ": ["M1"]},
                      "pool_concurrency_limits": {" P ": 3}}
            matrix = sync(root, config)
            self.assertEqual(list(matrix["pools"].keys()), ["P"])
            pool = matrix["pools"]["P"]
            self.assertEqual(pool["usage_weight"], 2.0)
            self.assertEqual(pool["preferred_models"], ["M1"])
            self.assertEqual(pool["concurrency_limit"], 3)
            self.assertIs(matrix["models"]["P:M1"]["dispatchable"], True)
            self.assertEqual(inspect_project_executors(root, config)["available_pools"], ["P"])
            chosen = select_turn_executor(root, mode="work", effective_config=config,
                                          require_bound_model=True)
            self.assertEqual((chosen["pool"], chosen["resolved_model"]), ("P", "M1"))
            for blocked, reason in (({"pool_exclude_models": {" P ": ["M1"]}},
                                     "excluded_by_pool_model_denylist"),
                                    ({"pool_usage_weights": {" P ": 0}},
                                     "excluded_by_zero_pool_weight")):
                with self.subTest(config=blocked):
                    self.assert_blocked(root, blocked, reason)
            self.exercise_r21_m01_family_and_source_parity(root)

    def test_r21_m02_live_probe_with_failed_cache_persistence_degrades_matrix_in_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            setup_probe_project(root)
            spec = executor("P", "M1")
            spec.pop("model_id")
            spec.pop("resolved_model")
            spec.update(argv_template=[*EXEC_ARGV, "{model}"], modes=["ask", "work"])
            write_json(root / ".synodx" / "turn-executors.json", [spec])
            with mock.patch("synodx.runtime.discovery.runtime_model_probe._run_argv",
                            return_value=PROBE_OUTPUT), mock.patch(
                    "synodx.runtime.discovery.runtime_model_probe.save_catalog_cache",
                    return_value=False):
                matrix = sync(root, {}, live=True, force=True, now_ts=100)
                row = matrix["models"]["P:M1"]
                self.assertIs(row["dispatchable"], False)
                self.assertEqual(row["block_reason"], "executor_model_mismatch")
                self.assertEqual(inspect_project_executors(root, {})["available_pools"], [])
                with self.assertRaises(TaskTurnError):
                    select_turn_executor(root, mode="work", effective_config={},
                                         require_bound_model=True)

    def exercise_r21_m03_corrupt_quotas(self, root):
        setup_probe_project(root)
        sync(root, {})
        path = resolve_project_matrix_path(root)
        base_row = {"pool": "P", "model_id": "M1", "quota_exhausted": True,
                    "quota_source": "runtime_failure", "quota_updated_at": 400,
                    "quota_verified_at": None}
        variants = ({**base_row, "quota_source": None},
                    {**base_row, "quota_source": ""},
                    {**base_row, "model_id": "M2"},
                    {**base_row, "quota_verified_at": "bad"})
        for row in variants:
            document = json.loads(path.read_text(encoding="utf-8"))
            document["historical_quotas"] = {"P:M1": row}
            write_json(path, document)
            calls = (lambda: load_project_capability_matrix(root),
                     lambda: load_project_known_quota(root),
                     lambda: sync(root, {}))
            for call in calls:
                with self.subTest(row=row, call=call), self.assertRaises(
                        ProjectCapabilityMatrixCorruptError):
                    call()

    def exercise_r21_m04_late_probe_and_exhaustion_watermark(self, root):
        setup_probe_project(root)
        with mock.patch("synodx.runtime.discovery.runtime_model_probe._run_argv", return_value=PROBE_OUTPUT):
            sync(root, {}, live=True, force=True, now_ts=100)
            mark_project_model_quota(root, "P", "M1", quota_exhausted=True, now_ts=400)
            recovered = sync(root, {}, live=True, force=True, now_ts=500)
            model = recovered["models"]["P:M1"]
            self.assertEqual(model["quota_verified_at"], 500)
            self.assertIs(model["quota_exhausted"], False)
            late_probe = sync(root, {}, live=True, force=True, now_ts=300)
            self.assertEqual(late_probe["models"]["P:M1"]["quota_verified_at"], 500)
            mark_project_model_quota(root, "P", "M1", quota_exhausted=True, now_ts=400)
            known = load_project_known_quota(root)[("P", "M1")]
            self.assertIs(known["quota_exhausted"], False)

    def exercise_r21_m04_disappeared_recovered_model_ignores_stale_exhaustion(self, root):
        setup_probe_project(root)
        disabled = {"enforce_pool_gates": True, "pool_gates": {"P": False}}
        enabled = {"enforce_pool_gates": True, "pool_gates": {"P": True}}
        with mock.patch("synodx.runtime.discovery.runtime_model_probe._run_argv", return_value=PROBE_OUTPUT):
            sync(root, {}, live=True, force=True, now_ts=100)
            mark_project_model_quota(root, "P", "M1", quota_exhausted=True, now_ts=400)
            recovered = sync(root, {}, live=True, force=True, now_ts=450)
            self.assertIs(recovered["models"]["P:M1"]["quota_exhausted"], False)
            hidden = sync(root, disabled, live=True, now_ts=460)
            self.assertNotIn("P:M1", hidden["models"])
            mark_project_model_quota(root, "P", "M1", quota_exhausted=True, now_ts=300)
            self.assertIs(load_project_known_quota(root)[("P", "M1")]["quota_exhausted"], False)
            shown = sync(root, enabled, live=True, force=True, now_ts=470)
            self.assertIs(shown["models"]["P:M1"]["dispatchable"], True)

    def test_r21_m03_and_m04_corrupt_quota_fields_and_bidirectional_recovery_watermarks(self):
        exercises = (self.exercise_r21_m03_corrupt_quotas,
                     self.exercise_r21_m04_late_probe_and_exhaustion_watermark,
                     self.exercise_r21_m04_disappeared_recovered_model_ignores_stale_exhaustion)
        for exercise in exercises:
            with self.subTest(scenario=exercise.__name__), tempfile.TemporaryDirectory() as tmp:
                exercise(Path(tmp))

    def exercise_g01_unverifiable_task_briefs(self, base):
        briefs = ("Review only.\n",
                  "## 参考资料\n- `tests/test_a.py`\n",
                  "## Allowed Write Set\n- `tests/test_a.py`（只读，不可修改）\n")
        for index, scope in enumerate(briefs):
            with self.subTest(index=index):
                fixture = base / str(index)
                fixture.mkdir()
                repo, evidence, base_commit = make_repo(fixture)
                make_receipt(evidence, "receipt-b", "task-b.md", scope)
                entry = add_commit(repo, "tests/test_a.py", 1, "receipt-b", "task-b.md", "WP-B")
                write_json(evidence / "dispatch-manifest.json", {
                    "schema": "dispatch-governance-manifest/1", "commits": [entry],
                    "final_audit_seats": _seat_audit()})
                result = verify_dispatch_governance(repo, base_commit=base_commit,
                                                    request_dir=evidence)
                self.assertIs(result["ok"], False, result)
                self.assertTrue({"task_write_set_unverifiable",
                                 "commit_file_not_in_task_scope"} <= codes(result), result)

    def exercise_g02_unicode_path_gate(self, base):
        repo, evidence, base_commit = make_repo(base)
        scope = "## Allowed Write Set\n- `tests/中文模块.py`\n"
        make_receipt(evidence, "receipt-b", "task-b.md", scope)
        entry = add_commit(repo, "tests/中文模块.py", 1, "receipt-b", "task-b.md", "WP-B")
        manifest_path = evidence / "dispatch-manifest.json"
        write_json(manifest_path, {
            "schema": "dispatch-governance-manifest/1", "commits": [],
            "final_audit_seats": _seat_audit()})
        empty = verify_dispatch_governance(repo, base_commit=base_commit, request_dir=evidence)
        self.assertIs(empty["ok"], False, empty)
        self.assertIn("undispatched_py_commit", codes(empty), empty)
        write_json(manifest_path, {
            "schema": "dispatch-governance-manifest/1", "commits": [entry],
            "final_audit_seats": _seat_audit()})
        full = verify_dispatch_governance(repo, base_commit=base_commit, request_dir=evidence)
        self.assertIs(full["ok"], True, full)
        self.assertEqual(full["checked_commits"], 1)

    def exercise_g03_audit_family_integrity(self, base):
        repo, evidence, base_commit = make_repo(base)
        make_receipt(evidence, "receipt-b", "task-b.md", "tests/test_a.py")
        entry = add_commit(repo, "tests/test_a.py", 1, "receipt-b", "task-b.md", "WP-B")
        for mode in ("missing", "blank"):
            seats = _seat_audit()
            if mode == "missing":
                del seats[0]["family"]
            else:
                seats[0]["family"] = "   "
            write_json(evidence / "dispatch-manifest.json", {
                "schema": "dispatch-governance-manifest/1", "commits": [entry],
                "final_audit_seats": seats})
            result = verify_dispatch_governance(repo, base_commit=base_commit,
                                                request_dir=evidence)
            self.assertIs(result["ok"], False, result)
            self.assertIn("audit_family_not_distinct", codes(result), result)

    def test_r21_g01_g02_g03_governance_write_set_unicode_paths_and_audit_family_integrity(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.exercise_g01_unverifiable_task_briefs(Path(tmp))
        with tempfile.TemporaryDirectory() as tmp:
            self.exercise_g02_unicode_path_gate(Path(tmp))
        with tempfile.TemporaryDirectory() as tmp:
            self.exercise_g03_audit_family_integrity(Path(tmp))


if __name__ == "__main__":
    unittest.main()
