"""U20 backend policy, quota, and governance gate adversarial regressions."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.governance.dispatch_governance_gate import _extract_write_set, _run_git as real_run_git, check_slice_hygiene, verify_dispatch_governance
from synodx.orchestration.mobile.mobile_task_executor import select_turn_executor
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError
from synodx.orchestration.projects.project_capability_matrix import sync_project_capability_matrix
from synodx.telemetry.watchdog.scheduler_executor_inspector import inspect_project_executors
from synodx.storage.ledgers.store_project_capability_matrix import ProjectCapabilityMatrixCorruptError, load_project_capability_matrix, load_project_known_quota, mark_project_model_quota, resolve_project_matrix_path
from tests.test_s6_dispatch_gate_and_carry import _seat_audit
from tests.test_u16_backend_and_gate import executor, write_json
from tests.test_u17_backend_and_gate import add_commit, codes, create_catalog, make_receipt
from tests.test_u18_backend_and_gate import make_repo

EXEC_ARGV = [sys.executable, "-c", "pass"]


def sync(root, config=None, *, allow_live_probe=False, **kwargs):
    return sync_project_capability_matrix(
        root, effective_config=config, use_global_fallbacks=False,
        allow_live_probe=allow_live_probe, **kwargs)


def setup_quota_project(root):
    spec = {"pool": "P", "source": {"kind": "command", "argv": ["probe-P"]},
            "parse": {"kind": "json_list", "list_key": "models", "id_key": "id"}}
    write_json(root / ".synodx" / "model-probes.json",
               {"schema": "model-probes/1", "probes": [spec]})
    write_json(root / ".synodx" / "turn-executors.json", [executor("P", "M1")])


def seed_row(root, variant):
    create_catalog(root, [("P", "M1")])
    if variant == "slotted":
        spec = {"pool": "P", "modes": ["ask", "work"],
                "argv_template": [*EXEC_ARGV, "{model}"]}
    else:
        spec = executor(" P " if variant == "padded" else "P", "M1")
        spec.update(modes=["ask", "work"], argv_template=list(EXEC_ARGV))
        spec.pop("skip_which_check", None)
    write_json(root / ".synodx" / "turn-executors.json", [spec])
    return spec


class U20BackendAndGateTests(unittest.TestCase):
    def assert_model(self, model, quota, dispatchable, reason):
        self.assertIs(model["quota_exhausted"], quota)
        self.assertIs(model["dispatchable"], dispatchable)
        self.assertEqual(model["block_reason"], reason)

    def exercise_parity_row(self, root, config, dispatchable, available, reason, variant):
        spec = seed_row(root, variant)
        matrix = sync(root, config)
        model = matrix["models"]["P:M1"]
        self.assertIs(model["dispatchable"], dispatchable)
        if reason:
            self.assertEqual(model["block_reason"], reason)
        inspection = inspect_project_executors(root, config)
        self.assertEqual(inspection["available_pools"], available)
        if variant == "slotted":
            self.assertEqual(inspection["blocked_pools"], ["P"])
        if dispatchable:
            chosen = select_turn_executor(root, effective_config=config,
                                          require_bound_model=True)
            self.assertEqual((chosen["pool"], chosen["resolved_model"]), ("P", "M1"))
            return
        selector_cases = [(config, None)]
        if variant == "padded":
            selector_cases.append((config, [spec]))
        for select_config, rows in selector_cases:
            with self.subTest(variant=variant, in_memory=rows is not None):
                with self.assertRaises(TaskTurnError):
                    select_turn_executor(root, effective_config=select_config,
                                         executors=rows, require_bound_model=True)

    def test_r20_m02_seven_row_policy_and_slotted_model_parity_across_matrix_inspector_and_selector(self):
        cases = [
            ("valid", "default", {}, True, ["P"], None),
            ("exclude_models", "default", {"exclude_models": ["M1"]}, False, [], None),
            ("pool_exclude_models", "default", {"pool_exclude_models": {"P": ["M1"]}}, False, [], None),
            ("exclude_model_prefixes", "default", {"exclude_model_prefixes": ["M"]}, False, [], None),
            ("pool_usage_weights", "default", {"pool_usage_weights": {"P": 0}}, False, [], None),
            ("padded_pool", "padded", {"pool_exclude_models": {"P": ["M1"]}}, False, [], None),
            ("slotted_model_only", "slotted", {}, False, [], "executor_model_mismatch"),
        ]
        for name, variant, config, dispatchable, available, reason in cases:
            with self.subTest(row=name), tempfile.TemporaryDirectory() as tmp:
                self.exercise_parity_row(Path(tmp), config, dispatchable,
                                         available, reason, variant)

    def exercise_quota_disappearance_late_recovery(self, root):
        setup_quota_project(root)
        sync(root, {}, allow_live_probe=True, force_probe=True, now_ts=100)
        mark_project_model_quota(root, "P", "M1", quota_exhausted=True, now_ts=400)
        disabled = {"enforce_pool_gates": True, "pool_gates": {"P": False}}
        matrix = sync(root, disabled, allow_live_probe=True, now_ts=410)
        self.assertNotIn("P:M1", matrix["models"])
        self.assertIn("P:M1", matrix["historical_quotas"])
        mark_project_model_quota(root, "P", "M1", quota_exhausted=False,
                                 source="live_probe", now_ts=300)
        self.assertIs(load_project_known_quota(root)[("P", "M1")]["quota_exhausted"], True)
        enabled = {"enforce_pool_gates": True, "pool_gates": {"P": True}}
        matrix = sync(root, enabled, allow_live_probe=True, force_probe=True, now_ts=350)
        self.assert_model(matrix["models"]["P:M1"], True, False, "quota_exhausted")

    def exercise_quota_monotonic_history(self, root):
        setup_quota_project(root)
        sync(root, {}, allow_live_probe=True, force_probe=True, now_ts=100)
        mark_project_model_quota(root, "P", "M1", quota_exhausted=True, now_ts=400)
        mark_project_model_quota(root, "P", "M1", quota_exhausted=True, now_ts=300)
        matrix = load_project_capability_matrix(root)
        self.assertEqual(matrix["models"]["P:M1"]["quota_updated_at"], 400)
        matrix = sync(root, {}, allow_live_probe=True, force_probe=True, now_ts=350)
        self.assert_model(matrix["models"]["P:M1"], True, False, "quota_exhausted")
        matrix = sync(root, {}, allow_live_probe=True, force_probe=True, now_ts=450)
        self.assert_model(matrix["models"]["P:M1"], False, True, None)
        self.assertNotIn("P:M1", matrix["historical_quotas"])

    def exercise_corrupt_historical_quotas(self, root):
        setup_quota_project(root)
        sync(root, {})
        path = resolve_project_matrix_path(root)
        document = json.loads(path.read_text(encoding="utf-8"))
        document["historical_quotas"] = {"P:M1": None}
        write_json(path, document)
        for call in (lambda: load_project_capability_matrix(root),
                     lambda: load_project_known_quota(root),
                     lambda: sync(root, {})):
            with self.assertRaises(ProjectCapabilityMatrixCorruptError):
                call()

    def test_r20_m03_monotonic_quota_history_and_corrupt_historical_quotas_rejection(self):
        exercises = (self.exercise_quota_disappearance_late_recovery,
                     self.exercise_quota_monotonic_history,
                     self.exercise_corrupt_historical_quotas)
        probe = mock.patch("synodx.runtime.discovery.runtime_model_probe._run_argv",
                           return_value=('{"models": [{"id": "M1"}]}', None))
        with probe:
            for exercise in exercises:
                with self.subTest(scenario=exercise.__name__), tempfile.TemporaryDirectory() as tmp:
                    exercise(Path(tmp))

    def exercise_write_set_parsing(self):
        brief = ("## Allowed Write Set\n1. `synodx/a.py`\n"
                 "   - `tests/b.py` is a reference only, do not edit.")
        self.assertEqual(_extract_write_set(brief), {"synodx/a.py"})
        self.assertEqual(_extract_write_set("## Allowed Write Set\nDo not edit `tests/b.py`."), set())
        self.assertEqual(_extract_write_set("## Allowed Write Set\nRefer to `tests/b.py`."), set())

    def build_gate_fixture(self, base, scope="tests/test_a.py"):
        repo, evidence, base_commit = make_repo(base)
        make_receipt(evidence, "receipt-a", "task-a.md", scope)
        entry = add_commit(repo, "tests/test_a.py", 1, "receipt-a", "task-a.md", "WP-A")
        write_json(evidence / "dispatch-manifest.json", {
            "schema": "dispatch-governance-manifest/1", "commits": [entry],
            "final_audit_seats": _seat_audit()})
        return repo, evidence, base_commit

    def exercise_unverifiable_write_set_gate(self, base):
        repo, evidence, base_commit = make_repo(base)
        scope = "## Allowed Write Set\nDo not edit `tests/test_b.py`."
        make_receipt(evidence, "receipt-b", "task-b.md", scope)
        entry = add_commit(repo, "tests/test_b.py", 1, "receipt-b", "task-b.md", "WP-B")
        write_json(evidence / "dispatch-manifest.json", {
            "schema": "dispatch-governance-manifest/1", "commits": [entry],
            "final_audit_seats": _seat_audit()})
        result = verify_dispatch_governance(repo, base_commit=base_commit,
                                            request_dir=evidence)
        self.assertIs(result["ok"], False, result)
        self.assertTrue({"task_write_set_unverifiable",
                         "commit_file_not_in_task_scope"} <= codes(result), result)

    def exercise_git_failures(self, base):
        repo, evidence, base_commit = self.build_gate_fixture(base)
        cases = (("diff-tree", "git_commit_read_failed"),
                 ("cat-file", "git_blob_read_failed"),
                 ("rev-parse", "git_revision_range_failed"))
        for verb, expected in cases:
            def patched(repo_root, args, verb=verb):
                return None if args and args[0] == verb else real_run_git(repo_root, args)
            with self.subTest(verb=verb), mock.patch(
                    "synodx.interfaces.governance.dispatch_governance_gate._run_git", side_effect=patched):
                result = verify_dispatch_governance(repo, base_commit=base_commit,
                                                    request_dir=evidence)
                self.assertIs(result["ok"], False, result)
                self.assertIn(expected, codes(result), result)

    def exercise_encoding_hygiene(self, base):
        (base / "corrupt.py").write_bytes(('MSG = "' + "?" * 5 + '"\n').encode("utf-8"))
        result = check_slice_hygiene(base, ["corrupt.py"])
        self.assertIs(result["ok"], False, result)
        self.assertIn("encoding_corruption_suspected",
                      {item["code"] for item in result["violations"]}, result)

    def test_r20_g01_g02_and_encoding_hygiene_counterexamples(self):
        self.exercise_write_set_parsing()
        with tempfile.TemporaryDirectory() as tmp:
            self.exercise_unverifiable_write_set_gate(Path(tmp))
        with tempfile.TemporaryDirectory() as tmp:
            self.exercise_git_failures(Path(tmp))
        with tempfile.TemporaryDirectory() as tmp:
            self.exercise_encoding_hygiene(Path(tmp))


if __name__ == "__main__":
    unittest.main()
